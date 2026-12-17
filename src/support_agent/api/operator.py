"""Operator HITL approval, dashboard, ticket center, orders ledger, policy, and audit sync APIs."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from pydantic import BaseModel, Field
from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from support_agent.agent.graph import (
    ApprovalConflictError,
    ApprovalNotFoundError,
    SelfApprovalForbiddenError,
    SupportOrchestrator,
)
from support_agent.agent.sessions import sync_ticket_event_to_chat
from support_agent.audit.logger import write_audit_log
from support_agent.auth.context import OperatorAuthContext
from support_agent.auth.dependencies import get_operator_auth_context, require_operator_roles
from support_agent.config import get_settings
from support_agent.db.session import get_db
from support_agent.models.enums import (
    ActorType,
    ApprovalStatus,
    DecisionResult,
    MessageSenderType,
    RiskLevel,
    TicketStatus,
)
from support_agent.models.tables import (
    Account,
    ApprovalRequest,
    AuditLog,
    Order,
    RefundLedger,
    TenantRiskPolicy,
    Ticket,
    TicketMessage,
)
from support_agent.risk.engine import RiskRuleEngine
from support_agent.state_machine.engine import TicketStateMachine
from support_agent.state_machine.timeouts import process_ticket_timeouts

router = APIRouter(prefix="/api/v1/operator", tags=["operator"])
system_router = APIRouter(prefix="/api/v1/system", tags=["system"])


class ApprovalDecisionRequest(BaseModel):
    decision: Literal["APPROVED", "REJECTED"]
    reason: str = Field(..., min_length=1)


class OperatorCloseTicketRequest(BaseModel):
    target_status: Literal["RESOLVED", "CLOSED", "CANCELLED"]
    resolution_note: str = Field(..., min_length=1)


class UpdatePolicyRequest(BaseModel):
    l1_refund_amount_limit: Decimal = Field(..., ge=Decimal("0"))
    l1_refund_count_30d_limit: int = Field(..., ge=0)
    waiting_user_timeout_hours: int = Field(..., ge=1)
    approval_timeout_hours: int = Field(..., ge=1)
    resolved_auto_close_hours: int = Field(..., ge=1)
    max_stalled_turns: int = Field(..., ge=1)


def _get_orchestrator(request: Request) -> SupportOrchestrator:
    orch = getattr(request.app.state, "orchestrator", None)
    if not isinstance(orch, SupportOrchestrator):
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="SupportOrchestrator is not initialized",
        )
    return orch


@router.get("/dashboard/overview")
def get_dashboard_overview(
    db: Session = Depends(get_db),
    op_ctx: OperatorAuthContext = Depends(get_operator_auth_context),
) -> dict[str, Any]:
    tickets = list(
        db.scalars(select(Ticket).where(Ticket.tenant_id == op_ctx.tenant_id)).all()
    )
    orders = list(
        db.scalars(select(Order).where(Order.tenant_id == op_ctx.tenant_id)).all()
    )
    approvals = list(
        db.scalars(
            select(ApprovalRequest).where(ApprovalRequest.tenant_id == op_ctx.tenant_id)
        ).all()
    )
    policy = RiskRuleEngine().get_policy(db, op_ctx.tenant_id)
    now = datetime.now(UTC)

    dist: dict[str, int] = {s.value: 0 for s in TicketStatus}
    timeout_warnings = 0
    for t in tickets:
        dist[t.status] = dist.get(t.status, 0) + 1
        entered = t.state_entered_at
        if entered.tzinfo is None:
            entered = entered.replace(tzinfo=UTC)
        age = now - entered
        is_approval_warn = t.status == TicketStatus.PENDING_APPROVAL.value and age >= timedelta(
            hours=max(1, policy.approval_timeout_hours - 6)
        )
        is_waiting_warn = t.status == TicketStatus.WAITING_USER.value and age >= timedelta(
            hours=max(1, policy.waiting_user_timeout_hours - 12)
        )
        if is_approval_warn or is_waiting_warn:
            timeout_warnings += 1

    approval_ticket_ids = {a.ticket_id for a in approvals}
    closed_or_resolved = [
        t for t in tickets if t.status in {TicketStatus.RESOLVED.value, TicketStatus.CLOSED.value}
    ]
    l1_auto_closed = [t for t in closed_or_resolved if t.ticket_id not in approval_ticket_ids]
    l1_rate = (
        round((len(l1_auto_closed) / len(tickets)) * 100.0, 1) if tickets else 0.0
    )

    total_paid = sum((o.paid_amount for o in orders), Decimal("0.00"))
    total_refunded = sum((o.refunded_amount for o in orders), Decimal("0.00"))
    total_pending = sum((o.pending_refund_amount for o in orders), Decimal("0.00"))

    return {
        "tenant_id": op_ctx.tenant_id,
        "dev_mode": get_settings().enable_dev_seed,
        "kpis": {
            "total_tickets": len(tickets),
            "pending_approvals": dist[TicketStatus.PENDING_APPROVAL.value],
            "escalated_tickets": dist[TicketStatus.ESCALATED.value],
            "l1_auto_resolution_rate": l1_rate,
            "timeout_warning_count": timeout_warnings,
        },
        "status_distribution": dist,
        "funds": {
            "total_paid": str(total_paid.quantize(Decimal("0.01"))),
            "total_refunded": str(total_refunded.quantize(Decimal("0.01"))),
            "total_pending_refund": str(total_pending.quantize(Decimal("0.01"))),
            "total_refundable_balance": str(
                (total_paid - total_refunded - total_pending).quantize(Decimal("0.01"))
            ),
        },
    }


@router.get("/approvals")
def list_pending_approvals(
    approval_status: str = Query(default=ApprovalStatus.PENDING.value, alias="status"),
    db: Session = Depends(get_db),
    op_ctx: OperatorAuthContext = Depends(get_operator_auth_context),
) -> dict[str, Any]:
    stmt = select(ApprovalRequest).where(ApprovalRequest.tenant_id == op_ctx.tenant_id)
    if approval_status != "ALL":
        stmt = stmt.where(ApprovalRequest.status == approval_status)
    rows = list(db.scalars(stmt.order_by(ApprovalRequest.created_at.desc())).all())
    return {
        "items": [
            {
                "approval_id": str(r.approval_id),
                "ticket_id": r.ticket_id,
                "order_id": r.order_id,
                "action_type": r.action_type,
                "action_payload_snapshot": r.action_payload_snapshot,
                "order_state_snapshot": r.order_state_snapshot,
                "risk_reasons": r.risk_reasons,
                "status": r.status,
                "approver_id": r.approver_id,
                "decision_reason": r.decision_reason,
                "decided_at": r.decided_at.isoformat() if r.decided_at else None,
                "expires_at": r.expires_at.isoformat(),
                "created_at": r.created_at.isoformat(),
            }
            for r in rows
        ]
    }


@router.post("/approvals/{approval_id}/decision")
def submit_approval_decision(
    approval_id: str,
    body: ApprovalDecisionRequest,
    request: Request,
    db: Session = Depends(get_db),
    op_ctx: OperatorAuthContext = Depends(require_operator_roles("APPROVER", "SUPERVISOR")),
) -> dict[str, Any]:
    orch = _get_orchestrator(request)
    try:
        return orch.decide_approval(
            db,
            op_ctx,
            approval_id=approval_id,
            decision=body.decision,
            reason=body.reason,
        )
    except ApprovalNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except SelfApprovalForbiddenError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc
    except ApprovalConflictError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc


@router.get("/tickets")
def list_all_tickets(
    ticket_status: str | None = Query(default=None, alias="status"),
    action_type: str | None = None,
    q: str | None = None,
    db: Session = Depends(get_db),
    op_ctx: OperatorAuthContext = Depends(get_operator_auth_context),
) -> dict[str, Any]:
    stmt = select(Ticket).where(Ticket.tenant_id == op_ctx.tenant_id)
    if ticket_status and ticket_status != "ALL":
        stmt = stmt.where(Ticket.status == ticket_status)
    if action_type and action_type != "ALL":
        stmt = stmt.where(Ticket.action_type == action_type)
    if q:
        like = f"%{q.strip()}%"
        stmt = stmt.where(
            or_(
                Ticket.ticket_id.ilike(like),
                Ticket.order_id.ilike(like),
                Ticket.owner_user_id.ilike(like),
                Ticket.summary.ilike(like),
            )
        )
    rows = list(db.scalars(stmt.order_by(Ticket.updated_at.desc()).limit(200)).all())
    return {
        "items": [
            {
                "ticket_id": t.ticket_id,
                "order_id": t.order_id,
                "owner_user_id": t.owner_user_id,
                "parent_ticket_id": t.parent_ticket_id,
                "action_type": t.action_type,
                "status": t.status,
                "summary": t.summary,
                "handoff_summary": t.handoff_summary,
                "state_entered_at": t.state_entered_at.isoformat(),
                "created_at": t.created_at.isoformat(),
                "updated_at": t.updated_at.isoformat(),
            }
            for t in rows
        ]
    }


@router.get("/tickets/escalated")
def list_escalated_tickets(
    db: Session = Depends(get_db),
    op_ctx: OperatorAuthContext = Depends(get_operator_auth_context),
) -> dict[str, Any]:
    rows = list(
        db.scalars(
            select(Ticket)
            .where(
                Ticket.tenant_id == op_ctx.tenant_id,
                Ticket.status == TicketStatus.ESCALATED.value,
            )
            .order_by(Ticket.state_entered_at.asc())
        ).all()
    )
    return {
        "items": [
            {
                "ticket_id": t.ticket_id,
                "order_id": t.order_id,
                "owner_user_id": t.owner_user_id,
                "action_type": t.action_type,
                "status": t.status,
                "summary": t.summary,
                "handoff_summary": t.handoff_summary,
                "state_entered_at": t.state_entered_at.isoformat(),
            }
            for t in rows
        ]
    }


@router.get("/tickets/{ticket_id}")
def get_operator_ticket_detail(
    ticket_id: str,
    db: Session = Depends(get_db),
    op_ctx: OperatorAuthContext = Depends(get_operator_auth_context),
) -> dict[str, Any]:
    ticket = db.scalar(
        select(Ticket).where(
            Ticket.ticket_id == ticket_id,
            Ticket.tenant_id == op_ctx.tenant_id,
        )
    )
    if ticket is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Ticket not found")

    messages = list(
        db.scalars(
            select(TicketMessage)
            .where(
                TicketMessage.tenant_id == op_ctx.tenant_id,
                TicketMessage.ticket_id == ticket.ticket_id,
            )
            .order_by(TicketMessage.created_at.asc())
        ).all()
    )
    approvals = list(
        db.scalars(
            select(ApprovalRequest)
            .where(
                ApprovalRequest.tenant_id == op_ctx.tenant_id,
                ApprovalRequest.ticket_id == ticket.ticket_id,
            )
            .order_by(ApprovalRequest.created_at.asc())
        ).all()
    )
    return {
        "ticket": {
            "ticket_id": ticket.ticket_id,
            "order_id": ticket.order_id,
            "owner_user_id": ticket.owner_user_id,
            "parent_ticket_id": ticket.parent_ticket_id,
            "action_type": ticket.action_type,
            "status": ticket.status,
            "summary": ticket.summary,
            "handoff_summary": ticket.handoff_summary,
            "state_entered_at": ticket.state_entered_at.isoformat(),
            "created_at": ticket.created_at.isoformat(),
            "updated_at": ticket.updated_at.isoformat(),
        },
        "messages": [
            {
                "message_id": str(m.message_id),
                "sender_type": m.sender_type,
                "sender_id": m.sender_id,
                "content": m.content,
                "created_at": m.created_at.isoformat(),
            }
            for m in messages
        ],
        "approvals": [
            {
                "approval_id": str(a.approval_id),
                "action_type": a.action_type,
                "status": a.status,
                "risk_reasons": a.risk_reasons,
                "action_payload_snapshot": a.action_payload_snapshot,
                "approver_id": a.approver_id,
                "decision_reason": a.decision_reason,
                "created_at": a.created_at.isoformat(),
            }
            for a in approvals
        ],
    }


@router.post("/tickets/{ticket_id}/close")
def close_escalated_ticket(
    ticket_id: str,
    body: OperatorCloseTicketRequest,
    db: Session = Depends(get_db),
    op_ctx: OperatorAuthContext = Depends(require_operator_roles("HUMAN_AGENT", "SUPERVISOR")),
) -> dict[str, Any]:
    ticket = db.scalar(
        select(Ticket)
        .where(
            Ticket.ticket_id == ticket_id,
            Ticket.tenant_id == op_ctx.tenant_id,
        )
        .with_for_update()
    )
    if ticket is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Ticket not found")
    if ticket.status != TicketStatus.ESCALATED.value:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                "Only ESCALATED tickets can be closed by human agent "
                f"(current: {ticket.status})"
            ),
        )

    target = TicketStatus(body.target_status)
    TicketStateMachine().transition(
        db,
        ticket,
        target,
        actor_type=ActorType.HUMAN_OPERATOR,
        actor_id=op_ctx.operator_id,
        reason=body.resolution_note,
        action_type="HUMAN_CLOSE_TICKET",
        risk_level=RiskLevel.L2,
        decision_result=DecisionResult.EXECUTED,
    )
    db.add(
        TicketMessage(
            tenant_id=ticket.tenant_id,
            ticket_id=ticket.ticket_id,
            sender_type=MessageSenderType.HUMAN_OPERATOR.value,
            sender_id=op_ctx.operator_id,
            content=f"[人工客服结单] {body.resolution_note}",
            created_at=datetime.now(UTC),
        )
    )
    sync_ticket_event_to_chat(
        db,
        ticket,
        role="operator",
        content=f"[人工客服结单 · {ticket.status}] {body.resolution_note}",
    )
    db.commit()
    return {
        "ticket_id": ticket.ticket_id,
        "status": ticket.status,
        "resolution_note": body.resolution_note,
    }


@router.get("/tickets/{ticket_id}/audit-logs")
def get_ticket_audit_logs(
    ticket_id: str,
    db: Session = Depends(get_db),
    op_ctx: OperatorAuthContext = Depends(get_operator_auth_context),
) -> dict[str, Any]:
    ticket = db.scalar(
        select(Ticket).where(
            Ticket.ticket_id == ticket_id,
            Ticket.tenant_id == op_ctx.tenant_id,
        )
    )
    if ticket is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Ticket not found")

    logs = list(
        db.scalars(
            select(AuditLog)
            .where(
                AuditLog.tenant_id == op_ctx.tenant_id,
                AuditLog.ticket_id == ticket.ticket_id,
            )
            .order_by(AuditLog.timestamp.asc())
        ).all()
    )
    return {
        "ticket_id": ticket.ticket_id,
        "items": [_serialize_audit(entry) for entry in logs],
    }


@router.get("/orders")
def list_orders_ledger(
    db: Session = Depends(get_db),
    op_ctx: OperatorAuthContext = Depends(get_operator_auth_context),
) -> dict[str, Any]:
    orders = list(
        db.scalars(
            select(Order)
            .where(Order.tenant_id == op_ctx.tenant_id)
            .order_by(Order.updated_at.desc())
        ).all()
    )
    ledgers = list(
        db.scalars(
            select(RefundLedger)
            .where(RefundLedger.tenant_id == op_ctx.tenant_id)
            .order_by(RefundLedger.created_at.desc())
            .limit(100)
        ).all()
    )
    accounts = list(
        db.scalars(
            select(Account).where(
                Account.tenant_id == op_ctx.tenant_id,
                Account.channel == "USER",
            )
        ).all()
    )
    default_addr_map = {a.actor_id: dict(a.default_shipping_address or {}) for a in accounts}

    return {
        "dev_mode": get_settings().enable_dev_seed,
        "orders": [
            {
                "order_id": o.order_id,
                "owner_user_id": o.owner_user_id,
                "order_status": o.order_status,
                "paid_amount": str(o.paid_amount.quantize(Decimal("0.01"))),
                "refunded_amount": str(o.refunded_amount.quantize(Decimal("0.01"))),
                "pending_refund_amount": str(o.pending_refund_amount.quantize(Decimal("0.01"))),
                "refundable_balance": str(
                    (o.paid_amount - o.refunded_amount - o.pending_refund_amount).quantize(
                        Decimal("0.01")
                    )
                ),
                "risk_flagged": o.risk_flagged,
                "risk_flag_reason": o.risk_flag_reason,
                "items": o.items or [],
                "version": o.version,
                "shipping_address": (
                    o.shipping_address
                    if o.shipping_address
                    else default_addr_map.get(o.owner_user_id, {})
                ),
                "logistics_info": o.logistics_info or {},
                "updated_at": o.updated_at.isoformat(),
            }
            for o in orders
        ],
        "refund_ledger": [
            {
                "refund_id": str(r.refund_id),
                "order_id": r.order_id,
                "ticket_id": r.ticket_id,
                "owner_user_id": r.owner_user_id,
                "amount": str(r.amount.quantize(Decimal("0.01"))),
                "execution_mode": r.execution_mode,
                "status": r.status,
                "created_at": r.created_at.isoformat(),
            }
            for r in ledgers
        ],
    }


@router.get("/policy")
def get_tenant_policy(
    db: Session = Depends(get_db),
    op_ctx: OperatorAuthContext = Depends(get_operator_auth_context),
) -> dict[str, Any]:
    policy = RiskRuleEngine().get_policy(db, op_ctx.tenant_id)
    return _serialize_policy(policy)


@router.put("/policy")
def update_tenant_policy(
    body: UpdatePolicyRequest,
    db: Session = Depends(get_db),
    op_ctx: OperatorAuthContext = Depends(require_operator_roles("SUPERVISOR")),
) -> dict[str, Any]:
    policy = db.get(TenantRiskPolicy, op_ctx.tenant_id)
    if policy is None:
        policy = TenantRiskPolicy(tenant_id=op_ctx.tenant_id)
        db.add(policy)

    before = _serialize_policy(policy)
    policy.l1_refund_amount_limit = body.l1_refund_amount_limit.quantize(Decimal("0.01"))
    policy.l1_refund_count_30d_limit = body.l1_refund_count_30d_limit
    policy.waiting_user_timeout_hours = body.waiting_user_timeout_hours
    policy.approval_timeout_hours = body.approval_timeout_hours
    policy.resolved_auto_close_hours = body.resolved_auto_close_hours
    policy.max_stalled_turns = body.max_stalled_turns
    policy.updated_at = datetime.now(UTC)
    db.flush()

    after = _serialize_policy(policy)
    write_audit_log(
        db,
        tenant_id=op_ctx.tenant_id,
        actor_type=ActorType.HUMAN_OPERATOR,
        actor_id=op_ctx.operator_id,
        action_type="UPDATE_TENANT_POLICY",
        risk_level=RiskLevel.L2,
        decision_result=DecisionResult.EXECUTED,
        reason="Supervisor updated tenant risk & timeout policy",
        metadata={"before": before, "after": after},
    )
    db.commit()
    return after


@router.get("/audit-logs")
def search_audit_logs(
    ticket_id: str | None = None,
    order_id: str | None = None,
    actor_type: str | None = None,
    risk_level: str | None = None,
    decision_result: str | None = None,
    db: Session = Depends(get_db),
    op_ctx: OperatorAuthContext = Depends(get_operator_auth_context),
) -> dict[str, Any]:
    stmt = select(AuditLog).where(AuditLog.tenant_id == op_ctx.tenant_id)
    if ticket_id:
        stmt = stmt.where(AuditLog.ticket_id == ticket_id.strip())
    if order_id:
        stmt = stmt.where(AuditLog.order_id == order_id.strip())
    if actor_type and actor_type != "ALL":
        stmt = stmt.where(AuditLog.actor_type == actor_type)
    if risk_level and risk_level != "ALL":
        stmt = stmt.where(AuditLog.risk_level == risk_level)
    if decision_result and decision_result != "ALL":
        stmt = stmt.where(AuditLog.decision_result == decision_result)

    logs = list(db.scalars(stmt.order_by(AuditLog.timestamp.desc()).limit(200)).all())
    return {"items": [_serialize_audit(entry) for entry in logs]}


@system_router.post("/timeouts/run")
def run_ticket_timeouts(
    request: Request,
    db: Session = Depends(get_db),
) -> dict[str, int]:
    orch = getattr(request.app.state, "orchestrator", None)
    return process_ticket_timeouts(db, orchestrator=orch)


def _serialize_policy(policy: TenantRiskPolicy) -> dict[str, Any]:
    return {
        "tenant_id": policy.tenant_id,
        "l1_refund_amount_limit": str(
            Decimal(str(policy.l1_refund_amount_limit or "50.00")).quantize(Decimal("0.01"))
        ),
        "l1_refund_count_30d_limit": int(policy.l1_refund_count_30d_limit or 2),
        "waiting_user_timeout_hours": int(policy.waiting_user_timeout_hours or 72),
        "approval_timeout_hours": int(policy.approval_timeout_hours or 24),
        "resolved_auto_close_hours": int(policy.resolved_auto_close_hours or 48),
        "max_stalled_turns": int(policy.max_stalled_turns or 3),
    }


def _serialize_audit(entry: AuditLog) -> dict[str, Any]:
    return {
        "audit_id": str(entry.audit_id),
        "timestamp": entry.timestamp.isoformat(),
        "actor_type": entry.actor_type,
        "actor_id": entry.actor_id,
        "ticket_id": entry.ticket_id,
        "order_id": entry.order_id,
        "action_type": entry.action_type,
        "idempotency_key": entry.idempotency_key,
        "from_state": entry.from_state,
        "to_state": entry.to_state,
        "risk_level": entry.risk_level,
        "decision_result": entry.decision_result,
        "reason": entry.reason,
        "metadata": entry.metadata_,
    }
