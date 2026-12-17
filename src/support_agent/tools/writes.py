"""Write-action LLM tools with cross-turn idempotency, cross-entity checks, and risk grading."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any, Literal
from uuid import uuid4

from langchain_core.runnables import RunnableConfig
from langchain_core.tools import BaseTool, tool
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from support_agent.audit.logger import write_audit_log
from support_agent.auth.context import UserAuthContext
from support_agent.downstream.mock_adapter import DeterministicDownstreamAdapter
from support_agent.idempotency.middleware import (
    IdempotentWriteExecutor,
    canonical_payload_hash,
    derive_action_idempotency_key,
    derive_message_idempotency_key,
)
from support_agent.models.enums import (
    ActionType,
    ActorType,
    ApprovalStatus,
    DecisionResult,
    MessageSenderType,
    RefundExecutionMode,
    RefundLedgerStatus,
    RiskLevel,
    TicketStatus,
)
from support_agent.models.tables import (
    ApprovalRequest,
    Order,
    RefundLedger,
    Ticket,
    TicketMessage,
)
from support_agent.risk.engine import RiskRuleEngine
from support_agent.schemas.tools import ToolResult, resource_not_found_result
from support_agent.state_machine.engine import TERMINAL_STATES, TicketStateMachine
from support_agent.tools.readonly import extract_runtime_context

WritableActionType = Literal[
    "REFUND",
    "MODIFY_ADDRESS",
    "EXPEDITE_LOGISTICS",
    "GENERAL_AFTER_SALES",
]

MUTEX_ACTION_TYPES: frozenset[str] = frozenset(
    {
        ActionType.REFUND.value,
        ActionType.MODIFY_ADDRESS.value,
        ActionType.EXPEDITE_LOGISTICS.value,
    }
)


class CreateTicketInput(BaseModel):
    order_id: str = Field(..., description="Order ID for the after-sales request")
    action_type: WritableActionType = Field(
        ...,
        description=(
            "Must be one of: REFUND (refund), MODIFY_ADDRESS (change address), "
            "EXPEDITE_LOGISTICS (expedite shipped logistics), "
            "GENERAL_AFTER_SALES (unshipped催发货 or general after-sales inquiry)"
        ),
    )
    summary: str = Field(..., description="Brief summary of the user request")
    parent_ticket_id: str | None = Field(
        default=None, description="Optional closed/cancelled parent ticket ID to link"
    )


class AppendMessageInput(BaseModel):
    ticket_id: str = Field(..., description="Ticket ID to append message to")
    content: str = Field(..., description="Additional message content from the user")


class ExpediteLogisticsInput(BaseModel):
    ticket_id: str = Field(..., description="Active ticket ID")
    order_id: str = Field(..., description="Order ID bound to the ticket")
    reason: str = Field(..., description="Reason for expediting logistics")


class ModifyAddressInput(BaseModel):
    ticket_id: str = Field(..., description="Active ticket ID")
    order_id: str = Field(..., description="Order ID bound to the ticket")
    recipient_name: str = Field(..., description="New recipient name")
    phone: str = Field(..., description="New contact phone number")
    province: str = Field(..., description="Province")
    city: str = Field(..., description="City")
    district: str = Field(..., description="District")
    detail_address: str = Field(..., description="Street and apartment detail")


class RequestRefundInput(BaseModel):
    ticket_id: str = Field(..., description="Active ticket ID")
    order_id: str = Field(..., description="Order ID bound to the ticket")
    amount: Decimal = Field(..., gt=Decimal("0"), description="Requested refund amount")
    reason: str = Field(..., description="Refund reason")


class CancelTicketInput(BaseModel):
    ticket_id: str = Field(..., description="Ticket ID to cancel")
    reason: str = Field(..., description="User cancellation reason")


class ConfirmResolutionInput(BaseModel):
    ticket_id: str = Field(..., description="Resolved ticket ID")
    satisfied: bool = Field(..., description="True to close ticket, False to reopen IN_PROGRESS")
    feedback: str | None = Field(default=None, description="Optional user feedback")


def _extract_write_deps(
    config: RunnableConfig,
) -> tuple[Session, UserAuthContext, DeterministicDownstreamAdapter, str, str]:
    db, auth_ctx, adapter = extract_runtime_context(config)
    configurable = config.get("configurable") or {}
    thread_id = str(configurable.get("thread_id") or f"thread-{auth_ctx.session_id}")
    message_seq = str(configurable.get("message_seq") or uuid4().hex)
    return db, auth_ctx, adapter, thread_id, message_seq


def _load_owned_ticket(
    db: Session,
    auth_ctx: UserAuthContext,
    ticket_id: str,
    *,
    action_type: str,
) -> Ticket | None:
    ticket = db.scalar(
        select(Ticket)
        .where(
            Ticket.ticket_id == ticket_id,
            Ticket.tenant_id == auth_ctx.tenant_id,
            Ticket.owner_user_id == auth_ctx.user_id,
        )
        .with_for_update()
    )
    if ticket is not None:
        return ticket
    exists_other = db.scalar(select(Ticket.ticket_id).where(Ticket.ticket_id == ticket_id))
    if exists_other is not None:
        write_audit_log(
            db,
            tenant_id=auth_ctx.tenant_id,
            actor_type=ActorType.USER,
            actor_id=auth_ctx.user_id,
            ticket_id=ticket_id,
            action_type=action_type,
            risk_level=RiskLevel.L1,
            decision_result=DecisionResult.DENIED,
            reason="Cross-owner or cross-tenant ticket write denied (anti-enumeration)",
            metadata={"resource_type": "ticket"},
        )
        db.commit()
    return None


def _load_owned_order_for_update(
    db: Session,
    auth_ctx: UserAuthContext,
    order_id: str,
    *,
    action_type: str,
) -> Order | None:
    order = db.scalar(
        select(Order)
        .where(
            Order.order_id == order_id,
            Order.tenant_id == auth_ctx.tenant_id,
            Order.owner_user_id == auth_ctx.user_id,
        )
        .with_for_update()
    )
    if order is not None:
        return order
    exists_other = db.scalar(select(Order.order_id).where(Order.order_id == order_id))
    if exists_other is not None:
        write_audit_log(
            db,
            tenant_id=auth_ctx.tenant_id,
            actor_type=ActorType.USER,
            actor_id=auth_ctx.user_id,
            order_id=order_id,
            action_type=action_type,
            risk_level=RiskLevel.L1,
            decision_result=DecisionResult.DENIED,
            reason="Cross-owner or cross-tenant order write denied (anti-enumeration)",
            metadata={"resource_type": "order"},
        )
        db.commit()
    return None


def _load_bound_ticket_and_order(
    db: Session,
    auth_ctx: UserAuthContext,
    *,
    ticket_id: str,
    order_id: str,
    action_type: str,
) -> tuple[Ticket | None, Order | None, dict[str, Any] | None]:
    """Verify dual-key ownership of both entities and enforce ticket.order_id == order_id."""
    ticket = _load_owned_ticket(db, auth_ctx, ticket_id, action_type=action_type)
    if ticket is None:
        return None, None, resource_not_found_result()
    order = _load_owned_order_for_update(db, auth_ctx, order_id, action_type=action_type)
    if order is None:
        return None, None, resource_not_found_result()
    if ticket.order_id != order.order_id:
        write_audit_log(
            db,
            tenant_id=auth_ctx.tenant_id,
            actor_type=ActorType.AGENT,
            actor_id=auth_ctx.user_id,
            ticket_id=ticket.ticket_id,
            order_id=order.order_id,
            action_type="TICKET_ORDER_MISMATCH",
            risk_level=RiskLevel.L1,
            decision_result=DecisionResult.DENIED,
            reason="Ticket is bound to a different order_id",
            metadata={"expected_order_id": ticket.order_id, "requested_order_id": order.order_id},
        )
        db.commit()
        return (
            None,
            None,
            ToolResult[None](
                ok=False,
                error_code="TICKET_ORDER_MISMATCH",
                message="工单与所传入订单号不匹配，已拒绝执行",
                data=None,
            ).model_dump(mode="json"),
        )
    return ticket, order, None


def _check_write_state_allowed(
    db: Session,
    auth_ctx: UserAuthContext,
    ticket: Ticket,
    *,
    action_type: str,
) -> dict[str, Any] | None:
    status = TicketStatus(ticket.status)
    if status in {
        TicketStatus.PENDING_APPROVAL,
        TicketStatus.ESCALATED,
        TicketStatus.CLOSED,
        TicketStatus.CANCELLED,
        TicketStatus.RESOLVED,
    }:
        write_audit_log(
            db,
            tenant_id=auth_ctx.tenant_id,
            actor_type=ActorType.AGENT,
            actor_id=auth_ctx.user_id,
            ticket_id=ticket.ticket_id,
            order_id=ticket.order_id,
            action_type=action_type,
            from_state=ticket.status,
            to_state=ticket.status,
            risk_level=RiskLevel.L1,
            decision_result=DecisionResult.DENIED,
            reason=f"Write action frozen while ticket is in {ticket.status}",
        )
        db.commit()
        return ToolResult[None](
            ok=False,
            error_code="TICKET_STATE_FROZEN",
            message=f"工单当前处于 {ticket.status} 状态，禁止发起新的自动写操作",
            data=None,
        ).model_dump(mode="json")
    return None


def _build_order_snapshot(order: Order) -> dict[str, Any]:
    return {
        "order_id": order.order_id,
        "order_status": order.order_status,
        "paid_amount": str(order.paid_amount),
        "refunded_amount": str(order.refunded_amount),
        "pending_refund_amount": str(order.pending_refund_amount),
        "risk_flagged": order.risk_flagged,
        "version": order.version,
    }


def _create_pending_approval(
    db: Session,
    *,
    auth_ctx: UserAuthContext,
    ticket: Ticket,
    order: Order,
    action_type: str,
    payload_snapshot: dict[str, Any],
    risk_reasons: list[str],
    idempotency_key: str,
    approval_timeout_hours: int,
    freeze_refund_amount: Decimal | None = None,
) -> dict[str, Any]:
    existing = db.scalar(
        select(ApprovalRequest).where(ApprovalRequest.idempotency_key == idempotency_key)
    )
    if existing is not None:
        return ToolResult[dict[str, Any]](
            ok=True,
            message="审批单已存在，当前等待人工审批",
            data={
                "ticket_id": ticket.ticket_id,
                "approval_id": str(existing.approval_id),
                "risk_level": RiskLevel.L2.value,
                "execution_status": "PENDING_APPROVAL",
                "risk_reasons": existing.risk_reasons,
                "replayed": True,
            },
        ).model_dump(mode="json")

    if freeze_refund_amount is not None:
        order.pending_refund_amount = order.pending_refund_amount + freeze_refund_amount
        db.flush()

    now = datetime.now(UTC)
    approval = ApprovalRequest(
        tenant_id=auth_ctx.tenant_id,
        ticket_id=ticket.ticket_id,
        order_id=order.order_id,
        thread_id=ticket.thread_id,
        action_type=action_type,
        action_payload_snapshot=payload_snapshot,
        order_state_snapshot=_build_order_snapshot(order),
        risk_reasons=risk_reasons,
        idempotency_key=idempotency_key,
        status=ApprovalStatus.PENDING.value,
        expires_at=now + timedelta(hours=approval_timeout_hours),
        created_at=now,
    )
    db.add(approval)
    db.flush()

    stm = TicketStateMachine()
    if TicketStatus(ticket.status) == TicketStatus.OPEN:
        stm.transition(
            db,
            ticket,
            TicketStatus.IN_PROGRESS,
            actor_type=ActorType.SYSTEM,
            actor_id="system",
            reason="Auto-advance before L2 approval submission",
            action_type=action_type,
            idempotency_key=idempotency_key,
            risk_level=RiskLevel.L2,
        )
    stm.transition(
        db,
        ticket,
        TicketStatus.PENDING_APPROVAL,
        actor_type=ActorType.SYSTEM,
        actor_id="risk_engine",
        reason=f"L2 high-risk approval required: {', '.join(risk_reasons)}",
        action_type=action_type,
        idempotency_key=idempotency_key,
        risk_level=RiskLevel.L2,
        decision_result=DecisionResult.PENDING_APPROVAL,
        metadata={"approval_id": str(approval.approval_id), "risk_reasons": risk_reasons},
    )
    db.commit()

    return ToolResult[dict[str, Any]](
        ok=True,
        message="触发高风险规则，已提交人工审批单并暂缓执行",
        data={
            "ticket_id": ticket.ticket_id,
            "approval_id": str(approval.approval_id),
            "risk_level": RiskLevel.L2.value,
            "execution_status": "PENDING_APPROVAL",
            "risk_reasons": risk_reasons,
            "replayed": False,
        },
    ).model_dump(mode="json")


@tool("create_after_sales_ticket", args_schema=CreateTicketInput)
def create_after_sales_ticket(
    order_id: str,
    action_type: WritableActionType,
    summary: str,
    config: RunnableConfig,
    parent_ticket_id: str | None = None,
) -> dict[str, Any]:
    """Create an after-sales ticket or reuse an existing active ticket for the same order action."""
    db, auth_ctx, _, thread_id, _ = _extract_write_deps(config)
    order = _load_owned_order_for_update(
        db, auth_ctx, order_id, action_type="CREATE_AFTER_SALES_TICKET"
    )
    if order is None:
        return resource_not_found_result()

    # REQ-RES-06 & INV-08: reuse existing active ticket for same order + mutex action_type.
    if action_type in MUTEX_ACTION_TYPES:
        existing_active = db.scalar(
            select(Ticket).where(
                Ticket.tenant_id == auth_ctx.tenant_id,
                Ticket.order_id == order.order_id,
                Ticket.action_type == action_type,
                Ticket.status.notin_([TicketStatus.CLOSED.value, TicketStatus.CANCELLED.value]),
            )
        )
        if existing_active is not None:
            return ToolResult[dict[str, Any]](
                ok=True,
                message="已存在同类进行中工单，自动复用原工单继续处理",
                data={
                    "ticket_id": existing_active.ticket_id,
                    "order_id": existing_active.order_id,
                    "action_type": existing_active.action_type,
                    "status": existing_active.status,
                    "reused_existing": True,
                },
            ).model_dump(mode="json")

    idem_key = derive_action_idempotency_key(
        auth_ctx.tenant_id,
        order.order_id,
        f"CREATE_TICKET_{action_type}",
        {"summary": summary, "parent_ticket_id": parent_ticket_id},
    )
    stm = TicketStateMachine()
    ticket_id = f"TKT-{uuid4().hex[:10].upper()}"
    try:
        ticket = stm.create_linked_ticket(
            db,
            ticket_id=ticket_id,
            tenant_id=auth_ctx.tenant_id,
            owner_user_id=auth_ctx.user_id,
            order_id=order.order_id,
            thread_id=thread_id,
            action_type=action_type,
            summary=summary,
            parent_ticket_id=parent_ticket_id,
            actor_type=ActorType.USER,
            actor_id=auth_ctx.user_id,
            idempotency_key=idem_key,
        )
        stm.transition(
            db,
            ticket,
            TicketStatus.IN_PROGRESS,
            actor_type=ActorType.AGENT,
            actor_id="support_agent",
            reason="Ticket triaged into IN_PROGRESS",
            action_type="TRIAGE_TICKET",
            idempotency_key=idem_key,
            risk_level=RiskLevel.L1,
        )
        db.commit()
    except Exception as exc:
        db.rollback()
        return ToolResult[None](
            ok=False,
            error_code="TICKET_CREATION_FAILED",
            message=str(exc),
            data=None,
        ).model_dump(mode="json")

    return ToolResult[dict[str, Any]](
        ok=True,
        message="已创建售后工单并开始处理",
        data={
            "ticket_id": ticket.ticket_id,
            "order_id": ticket.order_id,
            "action_type": ticket.action_type,
            "status": ticket.status,
            "parent_ticket_id": ticket.parent_ticket_id,
            "reused_existing": False,
        },
    ).model_dump(mode="json")


@tool("append_ticket_message", args_schema=AppendMessageInput)
def append_ticket_message(
    ticket_id: str,
    content: str,
    config: RunnableConfig,
) -> dict[str, Any]:
    """Append a user message to a ticket (advances WAITING_USER -> IN_PROGRESS)."""
    db, auth_ctx, _, _, message_seq = _extract_write_deps(config)
    ticket = _load_owned_ticket(db, auth_ctx, ticket_id, action_type="APPEND_MESSAGE")
    if ticket is None:
        return resource_not_found_result()

    status = TicketStatus(ticket.status)
    if status in TERMINAL_STATES:
        return ToolResult[None](
            ok=False,
            error_code="TICKET_ALREADY_TERMINAL",
            message="工单已终结，请新建关联工单发起新诉求",
            data=None,
        ).model_dump(mode="json")

    idem_key = derive_message_idempotency_key(auth_ctx.tenant_id, ticket.ticket_id, message_seq)
    req_hash = canonical_payload_hash({"content": content, "message_seq": message_seq})
    executor = IdempotentWriteExecutor(max_attempts=1)

    def _insert_msg(_k: str) -> dict[str, Any]:
        msg = TicketMessage(
            tenant_id=auth_ctx.tenant_id,
            ticket_id=ticket.ticket_id,
            sender_type=MessageSenderType.USER.value,
            sender_id=auth_ctx.user_id,
            content=content,
            created_at=datetime.now(UTC),
        )
        db.add(msg)
        db.flush()
        if TicketStatus(ticket.status) == TicketStatus.WAITING_USER:
            TicketStateMachine().transition(
                db,
                ticket,
                TicketStatus.IN_PROGRESS,
                actor_type=ActorType.USER,
                actor_id=auth_ctx.user_id,
                reason="User supplied additional information",
                action_type="APPEND_MESSAGE",
                idempotency_key=idem_key,
                risk_level=RiskLevel.L1,
            )
        else:
            write_audit_log(
                db,
                tenant_id=auth_ctx.tenant_id,
                actor_type=ActorType.USER,
                actor_id=auth_ctx.user_id,
                ticket_id=ticket.ticket_id,
                order_id=ticket.order_id,
                action_type="APPEND_MESSAGE",
                idempotency_key=idem_key,
                from_state=ticket.status,
                to_state=ticket.status,
                risk_level=RiskLevel.L1,
                decision_result=DecisionResult.EXECUTED,
                reason="Appended user message to ticket",
            )
        return {"message_id": str(msg.message_id), "ticket_status": ticket.status}

    outcome = executor.execute(
        db,
        tenant_id=auth_ctx.tenant_id,
        ticket_id=ticket.ticket_id,
        action_type="APPEND_MESSAGE",
        idempotency_key=idem_key,
        request_hash=req_hash,
        write_fn=_insert_msg,
        reconcile_fn=lambda _k: _reconcile_not_found(),
    )
    db.commit()
    return ToolResult[dict[str, Any]](
        ok=outcome.status in {"SUCCEEDED", "REPLAYED"},
        error_code=outcome.error_code,
        message="已记录补充留言",
        data={**(outcome.payload or {}), "replayed": outcome.status == "REPLAYED"},
    ).model_dump(mode="json")


def _reconcile_not_found() -> Any:
    from support_agent.idempotency.middleware import ReconcileResult

    return ReconcileResult(status="NOT_FOUND")


@tool("request_refund", args_schema=RequestRefundInput)
def request_refund(
    ticket_id: str,
    order_id: str,
    amount: Decimal,
    reason: str,
    config: RunnableConfig,
) -> dict[str, Any]:
    """Request a refund for an order (L1 small auto refund or L2 HITL approval)."""
    db, auth_ctx, adapter, _, _ = _extract_write_deps(config)
    ticket, order, err = _load_bound_ticket_and_order(
        db, auth_ctx, ticket_id=ticket_id, order_id=order_id, action_type="REFUND"
    )
    if err is not None or ticket is None or order is None:
        return err or resource_not_found_result()

    payload = {"order_id": order.order_id, "amount": amount, "reason": reason}
    idem_key = derive_action_idempotency_key(
        auth_ctx.tenant_id, ticket.ticket_id, ActionType.REFUND.value, payload
    )
    req_hash = canonical_payload_hash(payload)

    # Check idempotent replay BEFORE state freeze so cross-turn repeats replay cleanly!
    from support_agent.models.enums import IdempotencyStatus
    from support_agent.models.tables import IdempotencyRecord

    existing_idem = db.get(IdempotencyRecord, idem_key)
    if (
        existing_idem is not None
        and existing_idem.status == IdempotencyStatus.SUCCEEDED.value
        and existing_idem.request_hash == req_hash
    ):
        write_audit_log(
            db,
            tenant_id=auth_ctx.tenant_id,
            actor_type=ActorType.AGENT,
            actor_id=auth_ctx.user_id,
            ticket_id=ticket.ticket_id,
            order_id=order.order_id,
            action_type=ActionType.REFUND.value,
            idempotency_key=idem_key,
            from_state=ticket.status,
            to_state=ticket.status,
            risk_level=RiskLevel.L1,
            decision_result=DecisionResult.REPLAYED,
            reason="Idempotent replay of already succeeded refund",
        )
        db.commit()
        return ToolResult[dict[str, Any]](
            ok=True,
            message="检测到相同退款请求已处理完成，返回原执行结果",
            data={
                "ticket_id": ticket.ticket_id,
                "risk_level": RiskLevel.L1.value,
                "execution_status": "SUCCEEDED",
                "replayed": True,
                **(existing_idem.response_payload or {}),
            },
        ).model_dump(mode="json")

    frozen_err = _check_write_state_allowed(
        db, auth_ctx, ticket, action_type=ActionType.REFUND.value
    )
    if frozen_err is not None:
        return frozen_err

    risk_engine = RiskRuleEngine()
    evaluation = risk_engine.evaluate_refund(db, order, amount)
    if evaluation.is_rejected:
        write_audit_log(
            db,
            tenant_id=auth_ctx.tenant_id,
            actor_type=ActorType.SYSTEM,
            actor_id="risk_engine",
            ticket_id=ticket.ticket_id,
            order_id=order.order_id,
            action_type=ActionType.REFUND.value,
            idempotency_key=idem_key,
            from_state=ticket.status,
            to_state=ticket.status,
            risk_level=RiskLevel.NONE,
            decision_result=DecisionResult.DENIED,
            reason=evaluation.rejected_message or "Refund rejected",
        )
        db.commit()
        return ToolResult[None](
            ok=False,
            error_code=evaluation.rejected_code,
            message=evaluation.rejected_message or "退款校验未通过",
            data=None,
        ).model_dump(mode="json")

    if evaluation.risk_level == RiskLevel.L2:
        policy = risk_engine.get_policy(db, auth_ctx.tenant_id)
        return _create_pending_approval(
            db,
            auth_ctx=auth_ctx,
            ticket=ticket,
            order=order,
            action_type=ActionType.REFUND.value,
            payload_snapshot={
                "order_id": order.order_id,
                "amount": str(amount.quantize(Decimal("0.01"))),
                "reason": reason,
            },
            risk_reasons=evaluation.reasons,
            idempotency_key=idem_key,
            approval_timeout_hours=policy.approval_timeout_hours,
            freeze_refund_amount=amount,
        )

    # L1 auto execution with idempotency, retry, and timeout reconciliation.
    executor = IdempotentWriteExecutor(max_attempts=3, base_backoff_sec=0.0)
    outcome = executor.execute(
        db,
        tenant_id=auth_ctx.tenant_id,
        ticket_id=ticket.ticket_id,
        action_type=ActionType.REFUND.value,
        idempotency_key=idem_key,
        request_hash=req_hash,
        write_fn=lambda key: adapter.execute_refund(db, order, amount, idempotency_key=key),
        reconcile_fn=lambda key: adapter.reconcile(ActionType.REFUND.value, key),
    )
    stm = TicketStateMachine()
    if outcome.status in {"SUCCEEDED", "REPLAYED"}:
        if outcome.status == "SUCCEEDED":
            now = datetime.now(UTC)
            db.add(
                RefundLedger(
                    tenant_id=auth_ctx.tenant_id,
                    owner_user_id=auth_ctx.user_id,
                    order_id=order.order_id,
                    ticket_id=ticket.ticket_id,
                    idempotency_key=idem_key,
                    amount=amount,
                    execution_mode=RefundExecutionMode.AUTO_L1.value,
                    status=RefundLedgerStatus.SUCCEEDED.value,
                    created_at=now,
                    completed_at=now,
                )
            )
            if TicketStatus(ticket.status) != TicketStatus.RESOLVED:
                stm.transition(
                    db,
                    ticket,
                    TicketStatus.RESOLVED,
                    actor_type=ActorType.SYSTEM,
                    actor_id="refund_executor",
                    reason="L1 refund succeeded and persisted",
                    action_type=ActionType.REFUND.value,
                    idempotency_key=idem_key,
                    risk_level=RiskLevel.L1,
                    decision_result=DecisionResult.EXECUTED,
                )
        db.commit()
        return ToolResult[dict[str, Any]](
            ok=True,
            message="小额退款已成功执行并落库",
            data={
                "ticket_id": ticket.ticket_id,
                "risk_level": RiskLevel.L1.value,
                "execution_status": "SUCCEEDED",
                "replayed": outcome.status == "REPLAYED",
                **(outcome.payload or {}),
            },
        ).model_dump(mode="json")

    if outcome.status == "UNKNOWN_OUTCOME":
        stm.transition(
            db,
            ticket,
            TicketStatus.ESCALATED,
            actor_type=ActorType.SYSTEM,
            actor_id="reconciler",
            reason=outcome.error_message or "Downstream refund outcome unknown",
            action_type=ActionType.REFUND.value,
            idempotency_key=idem_key,
            risk_level=RiskLevel.L1,
            decision_result=DecisionResult.ESCALATED,
        )
        db.commit()
        return ToolResult[dict[str, Any]](
            ok=False,
            error_code=outcome.error_code,
            message="退款状态待核实，已升级至人工客服处理",
            data={
                "ticket_id": ticket.ticket_id,
                "risk_level": RiskLevel.L1.value,
                "execution_status": "UNKNOWN_OUTCOME",
            },
        ).model_dump(mode="json")

    db.commit()
    return ToolResult[None](
        ok=False,
        error_code=outcome.error_code,
        message=outcome.error_message or "退款执行失败",
        data=None,
    ).model_dump(mode="json")


@tool("modify_shipping_address", args_schema=ModifyAddressInput)
def modify_shipping_address(
    ticket_id: str,
    order_id: str,
    recipient_name: str,
    phone: str,
    province: str,
    city: str,
    district: str,
    detail_address: str,
    config: RunnableConfig,
) -> dict[str, Any]:
    """Modify shipping address for an order (L1 unshipped or L2 approval)."""
    db, auth_ctx, adapter, _, _ = _extract_write_deps(config)
    ticket, order, err = _load_bound_ticket_and_order(
        db, auth_ctx, ticket_id=ticket_id, order_id=order_id, action_type="MODIFY_ADDRESS"
    )
    if err is not None or ticket is None or order is None:
        return err or resource_not_found_result()

    new_address = {
        "recipient_name": recipient_name,
        "phone": phone,
        "province": province,
        "city": city,
        "district": district,
        "detail_address": detail_address,
    }
    payload = {"order_id": order.order_id, "new_address": new_address}
    idem_key = derive_action_idempotency_key(
        auth_ctx.tenant_id, ticket.ticket_id, ActionType.MODIFY_ADDRESS.value, payload
    )
    req_hash = canonical_payload_hash(payload)

    from support_agent.models.enums import IdempotencyStatus
    from support_agent.models.tables import IdempotencyRecord

    existing_idem = db.get(IdempotencyRecord, idem_key)
    if (
        existing_idem is not None
        and existing_idem.status == IdempotencyStatus.SUCCEEDED.value
        and existing_idem.request_hash == req_hash
    ):
        db.commit()
        return ToolResult[dict[str, Any]](
            ok=True,
            message="相同改址请求已处理完成，返回原结果",
            data={
                "ticket_id": ticket.ticket_id,
                "risk_level": RiskLevel.L1.value,
                "execution_status": "SUCCEEDED",
                "replayed": True,
                **(existing_idem.response_payload or {}),
            },
        ).model_dump(mode="json")

    frozen_err = _check_write_state_allowed(
        db, auth_ctx, ticket, action_type=ActionType.MODIFY_ADDRESS.value
    )
    if frozen_err is not None:
        return frozen_err

    risk_engine = RiskRuleEngine()
    evaluation = risk_engine.evaluate_modify_address(db, order)
    if evaluation.is_rejected:
        write_audit_log(
            db,
            tenant_id=auth_ctx.tenant_id,
            actor_type=ActorType.SYSTEM,
            actor_id="risk_engine",
            ticket_id=ticket.ticket_id,
            order_id=order.order_id,
            action_type=ActionType.MODIFY_ADDRESS.value,
            idempotency_key=idem_key,
            from_state=ticket.status,
            to_state=ticket.status,
            risk_level=RiskLevel.NONE,
            decision_result=DecisionResult.DENIED,
            reason=evaluation.rejected_message or "Modify address rejected",
        )
        db.commit()
        return ToolResult[None](
            ok=False,
            error_code=evaluation.rejected_code,
            message=evaluation.rejected_message or "当前订单不可修改收货地址",
            data=None,
        ).model_dump(mode="json")

    if evaluation.risk_level == RiskLevel.L2:
        policy = risk_engine.get_policy(db, auth_ctx.tenant_id)
        return _create_pending_approval(
            db,
            auth_ctx=auth_ctx,
            ticket=ticket,
            order=order,
            action_type=ActionType.MODIFY_ADDRESS.value,
            payload_snapshot=payload,
            risk_reasons=evaluation.reasons,
            idempotency_key=idem_key,
            approval_timeout_hours=policy.approval_timeout_hours,
        )

    executor = IdempotentWriteExecutor(max_attempts=3, base_backoff_sec=0.0)
    outcome = executor.execute(
        db,
        tenant_id=auth_ctx.tenant_id,
        ticket_id=ticket.ticket_id,
        action_type=ActionType.MODIFY_ADDRESS.value,
        idempotency_key=idem_key,
        request_hash=req_hash,
        write_fn=lambda key: adapter.execute_modify_address(
            db, order, new_address, idempotency_key=key
        ),
        reconcile_fn=lambda key: adapter.reconcile(ActionType.MODIFY_ADDRESS.value, key),
    )
    stm = TicketStateMachine()
    if outcome.status in {"SUCCEEDED", "REPLAYED"}:
        if outcome.status == "SUCCEEDED" and TicketStatus(ticket.status) != TicketStatus.RESOLVED:
            stm.transition(
                db,
                ticket,
                TicketStatus.RESOLVED,
                actor_type=ActorType.SYSTEM,
                actor_id="address_executor",
                reason="L1 address modification succeeded and persisted",
                action_type=ActionType.MODIFY_ADDRESS.value,
                idempotency_key=idem_key,
                risk_level=RiskLevel.L1,
                decision_result=DecisionResult.EXECUTED,
            )
        db.commit()
        return ToolResult[dict[str, Any]](
            ok=True,
            message="收货地址已修改成功并落库",
            data={
                "ticket_id": ticket.ticket_id,
                "risk_level": RiskLevel.L1.value,
                "execution_status": "SUCCEEDED",
                "replayed": outcome.status == "REPLAYED",
                **(outcome.payload or {}),
            },
        ).model_dump(mode="json")

    if outcome.status == "UNKNOWN_OUTCOME":
        stm.transition(
            db,
            ticket,
            TicketStatus.ESCALATED,
            actor_type=ActorType.SYSTEM,
            actor_id="reconciler",
            reason=outcome.error_message or "Downstream address modification unknown",
            action_type=ActionType.MODIFY_ADDRESS.value,
            idempotency_key=idem_key,
            risk_level=RiskLevel.L1,
            decision_result=DecisionResult.ESCALATED,
        )
        db.commit()
        return ToolResult[dict[str, Any]](
            ok=False,
            error_code=outcome.error_code,
            message="改址状态待核实，已升级至人工客服处理",
            data={"ticket_id": ticket.ticket_id, "execution_status": "UNKNOWN_OUTCOME"},
        ).model_dump(mode="json")

    db.commit()
    return ToolResult[None](
        ok=False,
        error_code=outcome.error_code,
        message=outcome.error_message or "修改收货地址失败",
        data=None,
    ).model_dump(mode="json")


@tool("expedite_logistics", args_schema=ExpediteLogisticsInput)
def expedite_logistics(
    ticket_id: str,
    order_id: str,
    reason: str,
    config: RunnableConfig,
) -> dict[str, Any]:
    """Request logistics expedition for a shipped order (L1 auto or L2 approval)."""
    db, auth_ctx, adapter, _, _ = _extract_write_deps(config)
    ticket, order, err = _load_bound_ticket_and_order(
        db, auth_ctx, ticket_id=ticket_id, order_id=order_id, action_type="EXPEDITE_LOGISTICS"
    )
    if err is not None or ticket is None or order is None:
        return err or resource_not_found_result()

    payload = {"order_id": order.order_id, "reason": reason}
    idem_key = derive_action_idempotency_key(
        auth_ctx.tenant_id, ticket.ticket_id, ActionType.EXPEDITE_LOGISTICS.value, payload
    )
    req_hash = canonical_payload_hash(payload)

    from support_agent.models.enums import IdempotencyStatus
    from support_agent.models.tables import IdempotencyRecord

    existing_idem = db.get(IdempotencyRecord, idem_key)
    if (
        existing_idem is not None
        and existing_idem.status == IdempotencyStatus.SUCCEEDED.value
        and existing_idem.request_hash == req_hash
    ):
        db.commit()
        return ToolResult[dict[str, Any]](
            ok=True,
            message="相同催单请求已处理完成，返回原结果",
            data={
                "ticket_id": ticket.ticket_id,
                "risk_level": RiskLevel.L1.value,
                "execution_status": "SUCCEEDED",
                "replayed": True,
                **(existing_idem.response_payload or {}),
            },
        ).model_dump(mode="json")

    frozen_err = _check_write_state_allowed(
        db, auth_ctx, ticket, action_type=ActionType.EXPEDITE_LOGISTICS.value
    )
    if frozen_err is not None:
        return frozen_err

    risk_engine = RiskRuleEngine()
    evaluation = risk_engine.evaluate_expedite_logistics(db, order)
    if evaluation.is_rejected:
        write_audit_log(
            db,
            tenant_id=auth_ctx.tenant_id,
            actor_type=ActorType.SYSTEM,
            actor_id="risk_engine",
            ticket_id=ticket.ticket_id,
            order_id=order.order_id,
            action_type=ActionType.EXPEDITE_LOGISTICS.value,
            idempotency_key=idem_key,
            from_state=ticket.status,
            to_state=ticket.status,
            risk_level=RiskLevel.NONE,
            decision_result=DecisionResult.DENIED,
            reason=evaluation.rejected_message or "Expedite logistics rejected",
        )
        db.commit()
        return ToolResult[None](
            ok=False,
            error_code=evaluation.rejected_code,
            message=evaluation.rejected_message or "当前订单状态不支持物流催单",
            data=None,
        ).model_dump(mode="json")

    if evaluation.risk_level == RiskLevel.L2:
        policy = risk_engine.get_policy(db, auth_ctx.tenant_id)
        return _create_pending_approval(
            db,
            auth_ctx=auth_ctx,
            ticket=ticket,
            order=order,
            action_type=ActionType.EXPEDITE_LOGISTICS.value,
            payload_snapshot=payload,
            risk_reasons=evaluation.reasons,
            idempotency_key=idem_key,
            approval_timeout_hours=policy.approval_timeout_hours,
        )

    executor = IdempotentWriteExecutor(max_attempts=3, base_backoff_sec=0.0)
    outcome = executor.execute(
        db,
        tenant_id=auth_ctx.tenant_id,
        ticket_id=ticket.ticket_id,
        action_type=ActionType.EXPEDITE_LOGISTICS.value,
        idempotency_key=idem_key,
        request_hash=req_hash,
        write_fn=lambda key: adapter.execute_expedite_logistics(
            db, order, reason, idempotency_key=key
        ),
        reconcile_fn=lambda key: adapter.reconcile(ActionType.EXPEDITE_LOGISTICS.value, key),
    )
    stm = TicketStateMachine()
    if outcome.status in {"SUCCEEDED", "REPLAYED"}:
        if outcome.status == "SUCCEEDED" and TicketStatus(ticket.status) != TicketStatus.RESOLVED:
            stm.transition(
                db,
                ticket,
                TicketStatus.RESOLVED,
                actor_type=ActorType.SYSTEM,
                actor_id="logistics_executor",
                reason="L1 logistics expedition succeeded and persisted",
                action_type=ActionType.EXPEDITE_LOGISTICS.value,
                idempotency_key=idem_key,
                risk_level=RiskLevel.L1,
                decision_result=DecisionResult.EXECUTED,
            )
        db.commit()
        return ToolResult[dict[str, Any]](
            ok=True,
            message="物流催单已提交成功并落库",
            data={
                "ticket_id": ticket.ticket_id,
                "risk_level": RiskLevel.L1.value,
                "execution_status": "SUCCEEDED",
                "replayed": outcome.status == "REPLAYED",
                **(outcome.payload or {}),
            },
        ).model_dump(mode="json")

    if outcome.status == "UNKNOWN_OUTCOME":
        stm.transition(
            db,
            ticket,
            TicketStatus.ESCALATED,
            actor_type=ActorType.SYSTEM,
            actor_id="reconciler",
            reason=outcome.error_message or "Downstream logistics expedite unknown",
            action_type=ActionType.EXPEDITE_LOGISTICS.value,
            idempotency_key=idem_key,
            risk_level=RiskLevel.L1,
            decision_result=DecisionResult.ESCALATED,
        )
        db.commit()
        return ToolResult[dict[str, Any]](
            ok=False,
            error_code=outcome.error_code,
            message="催单状态待核实，已升级至人工客服处理",
            data={"ticket_id": ticket.ticket_id, "execution_status": "UNKNOWN_OUTCOME"},
        ).model_dump(mode="json")

    db.commit()
    return ToolResult[None](
        ok=False,
        error_code=outcome.error_code,
        message=outcome.error_message or "物流催单失败",
        data=None,
    ).model_dump(mode="json")


@tool("cancel_ticket_by_user", args_schema=CancelTicketInput)
def cancel_ticket_by_user(
    ticket_id: str,
    reason: str,
    config: RunnableConfig,
) -> dict[str, Any]:
    """Cancel an active or pending-approval ticket at the user's request."""
    db, auth_ctx, _, _, _ = _extract_write_deps(config)
    ticket = _load_owned_ticket(db, auth_ctx, ticket_id, action_type="CANCEL_TICKET")
    if ticket is None:
        return resource_not_found_result()

    idem_key = derive_action_idempotency_key(
        auth_ctx.tenant_id, ticket.ticket_id, "CANCEL_TICKET", {"reason": reason}
    )
    current = TicketStatus(ticket.status)
    if current == TicketStatus.CANCELLED:
        return ToolResult[dict[str, Any]](
            ok=True,
            message="工单已处于撤单状态",
            data={"ticket_id": ticket.ticket_id, "status": ticket.status, "replayed": True},
        ).model_dump(mode="json")

    if current not in {
        TicketStatus.OPEN,
        TicketStatus.IN_PROGRESS,
        TicketStatus.WAITING_USER,
        TicketStatus.PENDING_APPROVAL,
    }:
        return ToolResult[None](
            ok=False,
            error_code="CANNOT_CANCEL_TICKET",
            message=f"工单当前处于 {ticket.status} 状态，无法自助撤单",
            data=None,
        ).model_dump(mode="json")

    # Void in-flight approval and release frozen pending_refund_amount if PENDING_APPROVAL.
    if current == TicketStatus.PENDING_APPROVAL:
        pending = db.scalar(
            select(ApprovalRequest)
            .where(
                ApprovalRequest.ticket_id == ticket.ticket_id,
                ApprovalRequest.status == ApprovalStatus.PENDING.value,
            )
            .with_for_update()
        )
        if pending is not None:
            pending.status = ApprovalStatus.CANCELLED.value
            pending.decision_reason = f"Cancelled by user: {reason}"
            pending.decided_at = datetime.now(UTC)
            if pending.action_type == ActionType.REFUND.value:
                order = db.scalar(
                    select(Order).where(Order.order_id == ticket.order_id).with_for_update()
                )
                if order is not None:
                    amt = Decimal(str(pending.action_payload_snapshot.get("amount", "0")))
                    order.pending_refund_amount = max(
                        Decimal("0.00"), order.pending_refund_amount - amt
                    )

    TicketStateMachine().transition(
        db,
        ticket,
        TicketStatus.CANCELLED,
        actor_type=ActorType.USER,
        actor_id=auth_ctx.user_id,
        reason=reason,
        action_type="CANCEL_TICKET",
        idempotency_key=idem_key,
        risk_level=RiskLevel.L1,
    )
    db.commit()
    return ToolResult[dict[str, Any]](
        ok=True,
        message="已为您撤销该售后工单",
        data={"ticket_id": ticket.ticket_id, "status": ticket.status, "replayed": False},
    ).model_dump(mode="json")


@tool("confirm_ticket_resolution", args_schema=ConfirmResolutionInput)
def confirm_ticket_resolution(
    ticket_id: str,
    satisfied: bool,
    config: RunnableConfig,
    feedback: str | None = None,
) -> dict[str, Any]:
    """Confirm resolution (RESOLVED -> CLOSED) or dispute it (RESOLVED -> IN_PROGRESS)."""
    db, auth_ctx, _, _, _ = _extract_write_deps(config)
    ticket = _load_owned_ticket(db, auth_ctx, ticket_id, action_type="CONFIRM_RESOLUTION")
    if ticket is None:
        return resource_not_found_result()

    idem_key = derive_action_idempotency_key(
        auth_ctx.tenant_id,
        ticket.ticket_id,
        "CONFIRM_RESOLUTION",
        {"satisfied": satisfied, "feedback": feedback or ""},
    )
    current = TicketStatus(ticket.status)
    if satisfied and current == TicketStatus.CLOSED:
        return ToolResult[dict[str, Any]](
            ok=True,
            message="工单已归档关闭",
            data={"ticket_id": ticket.ticket_id, "status": ticket.status, "replayed": True},
        ).model_dump(mode="json")
    if current != TicketStatus.RESOLVED:
        return ToolResult[None](
            ok=False,
            error_code="INVALID_CONFIRM_STATE",
            message=f"仅 RESOLVED 状态的工单可进行解决确认，当前为 {ticket.status}",
            data=None,
        ).model_dump(mode="json")

    target = TicketStatus.CLOSED if satisfied else TicketStatus.IN_PROGRESS
    reason = feedback or ("用户确认已解决" if satisfied else "用户提出异议退回处理")
    TicketStateMachine().transition(
        db,
        ticket,
        target,
        actor_type=ActorType.USER,
        actor_id=auth_ctx.user_id,
        reason=reason,
        action_type="CONFIRM_RESOLUTION",
        idempotency_key=idem_key,
        risk_level=RiskLevel.L1,
    )
    db.commit()
    return ToolResult[dict[str, Any]](
        ok=True,
        message="已确认关闭工单" if satisfied else "已收到您的异议，工单退回继续处理",
        data={"ticket_id": ticket.ticket_id, "status": ticket.status, "replayed": False},
    ).model_dump(mode="json")


WRITE_TOOLS: tuple[BaseTool, ...] = (
    create_after_sales_ticket,
    append_ticket_message,
    expedite_logistics,
    modify_shipping_address,
    request_refund,
    cancel_ticket_by_user,
    confirm_ticket_resolution,
)
