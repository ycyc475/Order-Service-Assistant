"""Deterministic 8-state ticket lifecycle engine with atomic audit logging."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from sqlalchemy.orm import Session

from support_agent.models.enums import ActorType, DecisionResult, RiskLevel, TicketStatus
from support_agent.models.tables import AuditLog, Ticket

TERMINAL_STATES: frozenset[TicketStatus] = frozenset(
    {TicketStatus.CLOSED, TicketStatus.CANCELLED}
)

ALLOWED_TRANSITIONS: dict[TicketStatus, frozenset[TicketStatus]] = {
    TicketStatus.OPEN: frozenset(
        {
            TicketStatus.IN_PROGRESS,
            TicketStatus.ESCALATED,
            TicketStatus.CANCELLED,
        }
    ),
    TicketStatus.IN_PROGRESS: frozenset(
        {
            TicketStatus.WAITING_USER,
            TicketStatus.PENDING_APPROVAL,
            TicketStatus.RESOLVED,
            TicketStatus.ESCALATED,
            TicketStatus.CANCELLED,
        }
    ),
    TicketStatus.WAITING_USER: frozenset(
        {
            TicketStatus.IN_PROGRESS,
            TicketStatus.ESCALATED,
            TicketStatus.CANCELLED,
        }
    ),
    TicketStatus.PENDING_APPROVAL: frozenset(
        {
            TicketStatus.RESOLVED,
            TicketStatus.IN_PROGRESS,
            TicketStatus.ESCALATED,
            TicketStatus.CANCELLED,
        }
    ),
    TicketStatus.RESOLVED: frozenset(
        {
            TicketStatus.IN_PROGRESS,
            TicketStatus.CLOSED,
        }
    ),
    TicketStatus.ESCALATED: frozenset(
        {
            TicketStatus.RESOLVED,
            TicketStatus.CLOSED,
            TicketStatus.CANCELLED,
        }
    ),
    TicketStatus.CLOSED: frozenset(),
    TicketStatus.CANCELLED: frozenset(),
}


class InvalidStateTransitionError(ValueError):
    """Raised when an illegal ticket state transition or terminal reopen is attempted."""


class TicketStateMachine:
    """Deterministic 8-state ticket lifecycle engine (INV-05, INV-07)."""

    def can_transition(self, from_state: TicketStatus, to_state: TicketStatus) -> bool:
        return to_state in ALLOWED_TRANSITIONS.get(from_state, frozenset())

    def transition(
        self,
        db: Session,
        ticket: Ticket,
        to_state: TicketStatus,
        *,
        actor_type: ActorType,
        actor_id: str,
        reason: str,
        action_type: str = "STATE_TRANSITION",
        idempotency_key: str | None = None,
        risk_level: RiskLevel = RiskLevel.NONE,
        decision_result: DecisionResult = DecisionResult.EXECUTED,
        metadata: dict[str, Any] | None = None,
    ) -> Ticket:
        from_state = TicketStatus(ticket.status)
        if not self.can_transition(from_state, to_state):
            raise InvalidStateTransitionError(
                f"Illegal transition for ticket {ticket.ticket_id}: "
                f"{from_state.value} -> {to_state.value}"
            )

        now = datetime.now(UTC)
        ticket.status = to_state.value
        ticket.state_entered_at = now
        ticket.updated_at = now
        if to_state in TERMINAL_STATES:
            ticket.closed_at = now

        audit = AuditLog(
            timestamp=now,
            tenant_id=ticket.tenant_id,
            actor_type=actor_type.value,
            actor_id=actor_id,
            ticket_id=ticket.ticket_id,
            order_id=ticket.order_id,
            action_type=action_type,
            idempotency_key=idempotency_key,
            from_state=from_state.value,
            to_state=to_state.value,
            risk_level=risk_level.value,
            decision_result=decision_result.value,
            reason=reason,
            metadata_=dict(metadata) if metadata else {},
        )
        db.add(audit)
        db.flush()
        return ticket

    def create_linked_ticket(
        self,
        db: Session,
        *,
        ticket_id: str,
        tenant_id: str,
        owner_user_id: str,
        order_id: str,
        thread_id: str,
        action_type: str,
        summary: str,
        parent_ticket_id: str | None = None,
        actor_type: ActorType = ActorType.USER,
        actor_id: str | None = None,
        idempotency_key: str | None = None,
    ) -> Ticket:
        if parent_ticket_id is not None:
            parent = db.get(Ticket, parent_ticket_id)
            if (
                parent is None
                or parent.tenant_id != tenant_id
                or parent.owner_user_id != owner_user_id
            ):
                raise ValueError(f"Parent ticket {parent_ticket_id} not found for owner")
            if TicketStatus(parent.status) not in TERMINAL_STATES:
                raise InvalidStateTransitionError(
                    f"Parent ticket {parent_ticket_id} must be in a terminal state before linking"
                )

        now = datetime.now(UTC)
        ticket = Ticket(
            ticket_id=ticket_id,
            tenant_id=tenant_id,
            owner_user_id=owner_user_id,
            order_id=order_id,
            parent_ticket_id=parent_ticket_id,
            thread_id=thread_id,
            action_type=action_type,
            status=TicketStatus.OPEN.value,
            summary=summary,
            state_entered_at=now,
            created_at=now,
            updated_at=now,
        )
        db.add(ticket)
        audit = AuditLog(
            timestamp=now,
            tenant_id=tenant_id,
            actor_type=actor_type.value,
            actor_id=actor_id or owner_user_id,
            ticket_id=ticket_id,
            order_id=order_id,
            action_type="CREATE_TICKET",
            idempotency_key=idempotency_key,
            from_state=None,
            to_state=TicketStatus.OPEN.value,
            risk_level=RiskLevel.L1.value,
            decision_result=DecisionResult.EXECUTED.value,
            reason=(
                f"Created ticket linked to {parent_ticket_id}"
                if parent_ticket_id
                else "Created new after-sales ticket"
            ),
            metadata_={"parent_ticket_id": parent_ticket_id} if parent_ticket_id else {},
        )
        db.add(audit)
        db.flush()
        return ticket
