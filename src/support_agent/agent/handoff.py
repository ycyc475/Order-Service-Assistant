"""Structured human handoff summary builder (REQ-STM-06, Slice 4/5)."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from support_agent.models.tables import ApprovalRequest, AuditLog, Order, Ticket


def build_handoff_summary(
    db: Session,
    ticket: Ticket,
    *,
    trigger_category: str,
    reason: str,
) -> dict[str, Any]:
    """Assemble deterministic structured handoff summary for human agent takeover."""
    order = db.get(Order, ticket.order_id)
    approvals = list(
        db.scalars(
            select(ApprovalRequest)
            .where(ApprovalRequest.ticket_id == ticket.ticket_id)
            .order_by(ApprovalRequest.created_at.asc())
        ).all()
    )
    audits = list(
        db.scalars(
            select(AuditLog)
            .where(AuditLog.ticket_id == ticket.ticket_id)
            .order_by(AuditLog.timestamp.asc())
        ).all()
    )

    order_snapshot: dict[str, Any] = {}
    if order is not None:
        order_snapshot = {
            "order_id": order.order_id,
            "order_status": order.order_status,
            "paid_amount": str(order.paid_amount),
            "refunded_amount": str(order.refunded_amount),
            "pending_refund_amount": str(order.pending_refund_amount),
            "risk_flagged": order.risk_flagged,
            "risk_flag_reason": order.risk_flag_reason,
        }

    executed_actions = [
        {
            "action_type": a.action_type,
            "decision_result": a.decision_result,
            "from_state": a.from_state,
            "to_state": a.to_state,
            "reason": a.reason,
        }
        for a in audits[-10:]
    ]

    approval_history = [
        {
            "approval_id": str(ap.approval_id),
            "action_type": ap.action_type,
            "status": ap.status,
            "risk_reasons": ap.risk_reasons,
            "decision_reason": ap.decision_reason,
        }
        for ap in approvals
    ]

    suggested_steps: list[str] = [
        "核实用户诉求及订单当前实时状态",
        "检查是否存在在途冻结退款或未对账下游流水",
        "处理完成后通过人工结单接口流转至 RESOLVED / CLOSED / CANCELLED",
    ]
    if trigger_category == "PROXY_VERIFICATION":
        suggested_steps.insert(0, "优先进行线下身份核验，确认代办授权关系后再做业务处理")
    elif trigger_category == "HIGH_RISK_COMPLAINT":
        suggested_steps.insert(0, "高危客诉优先升级主管跟进并安抚情绪")

    return {
        "generated_at": datetime.now(UTC).isoformat(),
        "ticket_id": ticket.ticket_id,
        "order_id": ticket.order_id,
        "trigger_category": trigger_category,
        "escalation_reason": reason,
        "user_intent": ticket.summary,
        "verified_order_snapshot": order_snapshot,
        "executed_actions": executed_actions,
        "approval_history": approval_history,
        "suggested_next_steps": suggested_steps,
    }
