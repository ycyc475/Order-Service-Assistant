"""Slice 1 black-box TDD tests: DB schema constraints and 8-state ticket state machine."""

from __future__ import annotations

from decimal import Decimal

import pytest
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from support_agent.models import (
    ActionType,
    ActorType,
    AuditLog,
    Order,
    OrderStatus,
    TenantRiskPolicy,
    Ticket,
    TicketStatus,
)
from support_agent.state_machine import (
    ALLOWED_TRANSITIONS,
    TERMINAL_STATES,
    InvalidStateTransitionError,
    TicketStateMachine,
)


def _seed_order(
    db: Session,
    *,
    order_id: str = "ORD-1001",
    tenant_id: str = "tenant-a",
    owner_user_id: str = "user-1",
    paid_amount: Decimal = Decimal("100.00"),
) -> Order:
    if db.get(TenantRiskPolicy, tenant_id) is None:
        db.add(TenantRiskPolicy(tenant_id=tenant_id))
    order = Order(
        order_id=order_id,
        tenant_id=tenant_id,
        owner_user_id=owner_user_id,
        order_status=OrderStatus.UNSHIPPED.value,
        paid_amount=paid_amount,
        shipping_address={"city": "Shanghai", "detail": "Road 1"},
        logistics_info={"carrier": "SF", "events": []},
    )
    db.add(order)
    db.commit()
    return order


def _seed_ticket(
    db: Session,
    *,
    ticket_id: str = "TKT-1001",
    order_id: str = "ORD-1001",
    tenant_id: str = "tenant-a",
    owner_user_id: str = "user-1",
    action_type: ActionType = ActionType.REFUND,
    status: TicketStatus = TicketStatus.OPEN,
) -> Ticket:
    ticket = Ticket(
        ticket_id=ticket_id,
        tenant_id=tenant_id,
        owner_user_id=owner_user_id,
        order_id=order_id,
        thread_id=f"thread-{ticket_id}",
        action_type=action_type.value,
        status=status.value,
        summary="Test ticket",
    )
    db.add(ticket)
    db.commit()
    return ticket


def test_allowed_transitions_match_spec_4_2() -> None:
    expected: dict[TicketStatus, frozenset[TicketStatus]] = {
        TicketStatus.OPEN: frozenset(
            {TicketStatus.IN_PROGRESS, TicketStatus.ESCALATED, TicketStatus.CANCELLED}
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
            {TicketStatus.IN_PROGRESS, TicketStatus.ESCALATED, TicketStatus.CANCELLED}
        ),
        TicketStatus.PENDING_APPROVAL: frozenset(
            {
                TicketStatus.RESOLVED,
                TicketStatus.IN_PROGRESS,
                TicketStatus.ESCALATED,
                TicketStatus.CANCELLED,
            }
        ),
        TicketStatus.RESOLVED: frozenset({TicketStatus.IN_PROGRESS, TicketStatus.CLOSED}),
        TicketStatus.ESCALATED: frozenset(
            {TicketStatus.RESOLVED, TicketStatus.CLOSED, TicketStatus.CANCELLED}
        ),
        TicketStatus.CLOSED: frozenset(),
        TicketStatus.CANCELLED: frozenset(),
    }
    assert ALLOWED_TRANSITIONS == expected
    assert TERMINAL_STATES == frozenset({TicketStatus.CLOSED, TicketStatus.CANCELLED})


def test_all_legal_transitions_succeed_and_write_audit_logs(db_session: Session) -> None:
    _seed_order(db_session)
    engine = TicketStateMachine()
    counter = 0

    for from_state, targets in ALLOWED_TRANSITIONS.items():
        for to_state in targets:
            counter += 1
            ticket = _seed_ticket(
                db_session,
                ticket_id=f"TKT-LEGAL-{counter}",
                action_type=ActionType.GENERAL_AFTER_SALES,
                status=from_state,
            )
            updated = engine.transition(
                db_session,
                ticket,
                to_state,
                actor_type=ActorType.SYSTEM,
                actor_id="sys",
                reason=f"test {from_state.value}->{to_state.value}",
            )
            db_session.commit()

            assert updated.status == to_state.value
            if to_state in TERMINAL_STATES:
                assert updated.closed_at is not None

            audits = list(
                db_session.scalars(
                    select(AuditLog).where(AuditLog.ticket_id == ticket.ticket_id)
                ).all()
            )
            assert len(audits) == 1
            assert audits[0].from_state == from_state.value
            assert audits[0].to_state == to_state.value


def test_illegal_transitions_and_terminal_reopen_are_rejected(db_session: Session) -> None:
    _seed_order(db_session)
    engine = TicketStateMachine()

    illegal_pairs = [
        (TicketStatus.OPEN, TicketStatus.RESOLVED),
        (TicketStatus.OPEN, TicketStatus.PENDING_APPROVAL),
        (TicketStatus.WAITING_USER, TicketStatus.RESOLVED),
        (TicketStatus.PENDING_APPROVAL, TicketStatus.CLOSED),
        (TicketStatus.ESCALATED, TicketStatus.IN_PROGRESS),
        (TicketStatus.CLOSED, TicketStatus.OPEN),
        (TicketStatus.CLOSED, TicketStatus.IN_PROGRESS),
        (TicketStatus.CANCELLED, TicketStatus.OPEN),
        (TicketStatus.CANCELLED, TicketStatus.IN_PROGRESS),
    ]
    for idx, (from_state, to_state) in enumerate(illegal_pairs, start=1):
        ticket = _seed_ticket(
            db_session,
            ticket_id=f"TKT-BAD-{idx}",
            action_type=ActionType.GENERAL_AFTER_SALES,
            status=from_state,
        )
        with pytest.raises(InvalidStateTransitionError):
            engine.transition(
                db_session,
                ticket,
                to_state,
                actor_type=ActorType.AGENT,
                actor_id="agent-1",
                reason="illegal attempt",
            )
        db_session.refresh(ticket)
        assert ticket.status == from_state.value


def test_create_linked_ticket_from_terminal_state(db_session: Session) -> None:
    _seed_order(db_session)
    closed_ticket = _seed_ticket(
        db_session,
        ticket_id="TKT-OLD",
        action_type=ActionType.REFUND,
        status=TicketStatus.CLOSED,
    )
    engine = TicketStateMachine()

    new_ticket = engine.create_linked_ticket(
        db_session,
        ticket_id="TKT-NEW",
        tenant_id="tenant-a",
        owner_user_id="user-1",
        order_id="ORD-1001",
        thread_id="thread-new",
        action_type=ActionType.REFUND.value,
        summary="Follow-up refund request",
        parent_ticket_id=closed_ticket.ticket_id,
    )
    db_session.commit()

    assert new_ticket.parent_ticket_id == "TKT-OLD"
    assert new_ticket.status == TicketStatus.OPEN.value
    audits = list(
        db_session.scalars(select(AuditLog).where(AuditLog.ticket_id == "TKT-NEW")).all()
    )
    assert len(audits) == 1
    assert audits[0].to_state == TicketStatus.OPEN.value


def test_db_check_constraint_enforces_refund_cap_invariant_inv08(db_session: Session) -> None:
    order = _seed_order(db_session, paid_amount=Decimal("100.00"))
    order.refunded_amount = Decimal("60.00")
    order.pending_refund_amount = Decimal("41.00")
    with pytest.raises(IntegrityError):
        db_session.commit()
    db_session.rollback()


def test_db_partial_unique_index_enforces_single_active_ticket_per_order_action(
    db_session: Session,
) -> None:
    _seed_order(db_session)
    _seed_ticket(
        db_session,
        ticket_id="TKT-ACT-1",
        action_type=ActionType.REFUND,
        status=TicketStatus.IN_PROGRESS,
    )
    duplicate = Ticket(
        ticket_id="TKT-ACT-2",
        tenant_id="tenant-a",
        owner_user_id="user-1",
        order_id="ORD-1001",
        thread_id="thread-dup",
        action_type=ActionType.REFUND.value,
        status=TicketStatus.OPEN.value,
        summary="Duplicate active refund ticket",
    )
    db_session.add(duplicate)
    with pytest.raises(IntegrityError):
        db_session.commit()
    db_session.rollback()

    # Terminal ticket allows a new active ticket for the same order and action_type.
    first = db_session.get(Ticket, "TKT-ACT-1")
    assert first is not None
    first.status = TicketStatus.CLOSED.value
    db_session.commit()

    allowed = _seed_ticket(
        db_session,
        ticket_id="TKT-ACT-3",
        action_type=ActionType.REFUND,
        status=TicketStatus.OPEN,
    )
    assert allowed.ticket_id == "TKT-ACT-3"
