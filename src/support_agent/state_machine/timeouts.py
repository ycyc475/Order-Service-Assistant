"""Deterministic ticket timeout processor (REQ-STM-03, REQ-STM-05, REQ-STM-09)."""

from __future__ import annotations

import contextlib
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

from langgraph.types import Command
from sqlalchemy import select
from sqlalchemy.orm import Session

from support_agent.agent.handoff import build_handoff_summary
from support_agent.models.enums import (
    ActionType,
    ActorType,
    ApprovalStatus,
    DecisionResult,
    RiskLevel,
    TicketStatus,
)
from support_agent.models.tables import ApprovalRequest, Order, Ticket
from support_agent.risk.engine import RiskRuleEngine
from support_agent.state_machine.engine import TicketStateMachine


def process_ticket_timeouts(
    db: Session,
    *,
    now: datetime | None = None,
    orchestrator: Any | None = None,
) -> dict[str, int]:
    """Scan and transition timed-out WAITING_USER (72h), PENDING_APPROVAL (24h), RESOLVED (48h)."""
    current_time = now or datetime.now(UTC)
    risk_engine = RiskRuleEngine()
    stm = TicketStateMachine()

    waiting_cancelled = 0
    approval_escalated = 0
    resolved_closed = 0

    candidates = list(
        db.scalars(
            select(Ticket)
            .where(
                Ticket.status.in_(
                    [
                        TicketStatus.WAITING_USER.value,
                        TicketStatus.PENDING_APPROVAL.value,
                        TicketStatus.RESOLVED.value,
                    ]
                )
            )
            .with_for_update()
        ).all()
    )

    for ticket in candidates:
        policy = risk_engine.get_policy(db, ticket.tenant_id)
        entered = ticket.state_entered_at
        if entered.tzinfo is None:
            entered = entered.replace(tzinfo=UTC)

        if ticket.status == TicketStatus.WAITING_USER.value:
            if current_time - entered >= timedelta(hours=policy.waiting_user_timeout_hours):
                stm.transition(
                    db,
                    ticket,
                    TicketStatus.CANCELLED,
                    actor_type=ActorType.SYSTEM,
                    actor_id="timeout_scheduler",
                    reason=f"WAITING_USER exceeded {policy.waiting_user_timeout_hours}h timeout",
                    action_type="TIMEOUT_WAITING_USER",
                    risk_level=RiskLevel.NONE,
                    decision_result=DecisionResult.EXECUTED,
                )
                waiting_cancelled += 1

        elif ticket.status == TicketStatus.PENDING_APPROVAL.value:
            if current_time - entered >= timedelta(hours=policy.approval_timeout_hours):
                pending = db.scalar(
                    select(ApprovalRequest)
                    .where(
                        ApprovalRequest.ticket_id == ticket.ticket_id,
                        ApprovalRequest.status == ApprovalStatus.PENDING.value,
                    )
                    .with_for_update()
                )
                if pending is not None:
                    pending.status = ApprovalStatus.EXPIRED.value
                    pending.decision_reason = "Approval wait exceeded timeout threshold"
                    pending.decided_at = current_time
                    if pending.action_type == ActionType.REFUND.value:
                        order = db.scalar(
                            select(Order)
                            .where(Order.order_id == ticket.order_id)
                            .with_for_update()
                        )
                        if order is not None:
                            amt = Decimal(str(pending.action_payload_snapshot.get("amount", "0")))
                            order.pending_refund_amount = max(
                                Decimal("0.00"), order.pending_refund_amount - amt
                            )

                stm.transition(
                    db,
                    ticket,
                    TicketStatus.ESCALATED,
                    actor_type=ActorType.SYSTEM,
                    actor_id="timeout_scheduler",
                    reason=f"PENDING_APPROVAL exceeded {policy.approval_timeout_hours}h timeout",
                    action_type="TIMEOUT_APPROVAL",
                    risk_level=RiskLevel.L2,
                    decision_result=DecisionResult.ESCALATED,
                )
                ticket.handoff_summary = build_handoff_summary(
                    db,
                    ticket,
                    trigger_category="APPROVAL_TIMEOUT",
                    reason=f"审批超过 {policy.approval_timeout_hours} 小时未处理，自动升级人工队列",
                )
                approval_escalated += 1

                if orchestrator is not None and hasattr(orchestrator, "graph"):
                    with contextlib.suppress(Exception):
                        orchestrator.graph.invoke(
                            Command(resume={"decision": "EXPIRED"}),
                            config={
                                "configurable": {
                                    "thread_id": ticket.thread_id,
                                    "db": db,
                                    "downstream": orchestrator.downstream,
                                }
                            },
                        )

        elif (
            ticket.status == TicketStatus.RESOLVED.value
            and current_time - entered >= timedelta(hours=policy.resolved_auto_close_hours)
        ):
                stm.transition(
                    db,
                    ticket,
                    TicketStatus.CLOSED,
                    actor_type=ActorType.SYSTEM,
                    actor_id="timeout_scheduler",
                    reason=f"RESOLVED auto-closed after {policy.resolved_auto_close_hours}h",
                    action_type="TIMEOUT_AUTO_CLOSE",
                    risk_level=RiskLevel.NONE,
                    decision_result=DecisionResult.EXECUTED,
                )
                resolved_closed += 1

    db.commit()
    return {
        "waiting_user_cancelled": waiting_cancelled,
        "approval_escalated": approval_escalated,
        "resolved_closed": resolved_closed,
    }
