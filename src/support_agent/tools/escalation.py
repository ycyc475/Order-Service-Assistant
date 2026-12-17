"""Explicit human handoff escalation tool with structured summary generation (REQ-STM-06)."""

from __future__ import annotations

from typing import Any, Literal

from langchain_core.runnables import RunnableConfig
from langchain_core.tools import tool
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from support_agent.agent.handoff import build_handoff_summary
from support_agent.audit.logger import write_audit_log
from support_agent.auth.context import UserAuthContext
from support_agent.idempotency.middleware import derive_action_idempotency_key
from support_agent.models.enums import ActorType, DecisionResult, RiskLevel, TicketStatus
from support_agent.models.tables import Ticket
from support_agent.schemas.tools import ToolResult, resource_not_found_result
from support_agent.state_machine.engine import TERMINAL_STATES, TicketStateMachine
from support_agent.tools.readonly import extract_runtime_context

HandoffTriggerCategory = Literal[
    "USER_REQUEST",
    "HIGH_RISK_COMPLAINT",
    "PROXY_VERIFICATION",
    "STALLED",
    "OUT_OF_SCOPE",
]


class EscalateToHumanInput(BaseModel):
    ticket_id: str = Field(..., description="Ticket ID to escalate to human queue")
    trigger_category: HandoffTriggerCategory = Field(
        ..., description="Category explaining why human handoff is required"
    )
    reason: str = Field(..., description="Detailed escalation reason")


def _load_owned_ticket(db: Session, auth_ctx: UserAuthContext, ticket_id: str) -> Ticket | None:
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
    if db.scalar(select(Ticket.ticket_id).where(Ticket.ticket_id == ticket_id)) is not None:
        write_audit_log(
            db,
            tenant_id=auth_ctx.tenant_id,
            actor_type=ActorType.USER,
            actor_id=auth_ctx.user_id,
            ticket_id=ticket_id,
            action_type="ESCALATE_TO_HUMAN",
            risk_level=RiskLevel.L1,
            decision_result=DecisionResult.DENIED,
            reason="Cross-owner or cross-tenant escalation denied (anti-enumeration)",
        )
        db.commit()
    return None


@tool("escalate_to_human", args_schema=EscalateToHumanInput)
def escalate_to_human(
    ticket_id: str,
    trigger_category: HandoffTriggerCategory,
    reason: str,
    config: RunnableConfig,
) -> dict[str, Any]:
    """Escalate a ticket to human support queue and persist structured handoff summary."""
    db, auth_ctx, _ = extract_runtime_context(config)
    ticket = _load_owned_ticket(db, auth_ctx, ticket_id)
    if ticket is None:
        return resource_not_found_result()

    current = TicketStatus(ticket.status)
    if current in TERMINAL_STATES:
        return ToolResult[None](
            ok=False,
            error_code="TICKET_ALREADY_TERMINAL",
            message="工单已终结，请新建关联工单发起新诉求",
            data=None,
        ).model_dump(mode="json")

    idem_key = derive_action_idempotency_key(
        auth_ctx.tenant_id,
        ticket.ticket_id,
        "ESCALATE_TO_HUMAN",
        {"trigger_category": trigger_category, "reason": reason},
    )

    if current == TicketStatus.ESCALATED:
        summary = ticket.handoff_summary or build_handoff_summary(
            db, ticket, trigger_category=trigger_category, reason=reason
        )
        return ToolResult[dict[str, Any]](
            ok=True,
            message="工单已处于人工客服接管队列",
            data={
                "ticket_id": ticket.ticket_id,
                "status": ticket.status,
                "handoff_summary": summary,
                "replayed": True,
            },
        ).model_dump(mode="json")

    if current == TicketStatus.RESOLVED:
        TicketStateMachine().transition(
            db,
            ticket,
            TicketStatus.IN_PROGRESS,
            actor_type=ActorType.USER,
            actor_id=auth_ctx.user_id,
            reason="User requested escalation from resolved state",
            action_type="ESCALATE_TO_HUMAN",
            idempotency_key=idem_key,
            risk_level=RiskLevel.L1,
        )

    TicketStateMachine().transition(
        db,
        ticket,
        TicketStatus.ESCALATED,
        actor_type=ActorType.AGENT,
        actor_id="support_agent",
        reason=reason,
        action_type="ESCALATE_TO_HUMAN",
        idempotency_key=idem_key,
        risk_level=RiskLevel.L1,
        decision_result=DecisionResult.ESCALATED,
        metadata={"trigger_category": trigger_category},
    )
    summary = build_handoff_summary(db, ticket, trigger_category=trigger_category, reason=reason)
    ticket.handoff_summary = summary
    db.commit()

    return ToolResult[dict[str, Any]](
        ok=True,
        message="已为您转接人工客服，并生成结构化交接摘要",
        data={
            "ticket_id": ticket.ticket_id,
            "status": ticket.status,
            "handoff_summary": summary,
            "replayed": False,
        },
    ).model_dump(mode="json")
