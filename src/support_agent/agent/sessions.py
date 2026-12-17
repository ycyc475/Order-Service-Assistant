"""Persistent multi-session chat history & operator-to-user notification sync helpers."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from support_agent.auth.context import UserAuthContext
from support_agent.models.enums import TicketStatus
from support_agent.models.tables import ChatMessage, ChatSession, Order, Ticket


class SessionOwnershipError(Exception):
    """Raised when a chat session is missing, deleted, or belongs to another user/tenant."""


def _derive_title(text: str | None) -> str:
    cleaned = (text or "").strip().replace("\n", " ")
    if not cleaned:
        return "新会话"
    return cleaned[:40] + ("…" if len(cleaned) > 40 else "")


def ensure_user_session(
    db: Session,
    auth_ctx: UserAuthContext,
    *,
    thread_id: str,
    initial_message: str | None = None,
) -> ChatSession:
    """Load or create a user-owned chat session, rejecting cross-user thread hijacking."""
    existing = db.get(ChatSession, thread_id)
    if existing is not None:
        if (
            existing.tenant_id != auth_ctx.tenant_id
            or existing.owner_user_id != auth_ctx.user_id
            or existing.is_deleted
        ):
            raise SessionOwnershipError("Chat session not found")
        if existing.title == "新会话" and initial_message:
            existing.title = _derive_title(initial_message)
        existing.updated_at = datetime.now(UTC)
        db.flush()
        return existing

    now = datetime.now(UTC)
    session = ChatSession(
        thread_id=thread_id,
        tenant_id=auth_ctx.tenant_id,
        owner_user_id=auth_ctx.user_id,
        title=_derive_title(initial_message),
        is_deleted=False,
        created_at=now,
        updated_at=now,
    )
    db.add(session)
    db.flush()
    return session


def append_chat_message(
    db: Session,
    *,
    session: ChatSession,
    role: str,
    content: str,
    ticket_id: str | None = None,
    tool_trace: list[dict[str, Any]] | None = None,
    llm_mode: str | None = None,
    clear_active_ticket: bool = False,
) -> ChatMessage:
    """Persist a single chat turn message and update session metadata."""
    now = datetime.now(UTC)
    msg = ChatMessage(
        tenant_id=session.tenant_id,
        thread_id=session.thread_id,
        ticket_id=ticket_id,
        role=role,
        content=content,
        tool_trace=list(tool_trace) if tool_trace else [],
        llm_mode=llm_mode,
        created_at=now,
    )
    db.add(msg)
    if ticket_id is not None:
        session.active_ticket_id = ticket_id
    elif clear_active_ticket:
        session.active_ticket_id = None
    session.updated_at = now
    db.flush()
    return msg


def list_session_tickets(
    db: Session,
    auth_ctx: UserAuthContext,
    *,
    thread_id: str,
) -> list[dict[str, Any]]:
    """Return all tickets owned by the user associated with a given chat session."""
    msg_ticket_ids = [
        tid
        for tid in db.scalars(
            select(ChatMessage.ticket_id)
            .where(
                ChatMessage.tenant_id == auth_ctx.tenant_id,
                ChatMessage.thread_id == thread_id,
                ChatMessage.ticket_id.is_not(None),
            )
            .distinct()
        ).all()
        if tid
    ]
    sess = db.get(ChatSession, thread_id)
    if (
        sess is not None
        and sess.tenant_id == auth_ctx.tenant_id
        and sess.owner_user_id == auth_ctx.user_id
        and sess.active_ticket_id
        and sess.active_ticket_id not in msg_ticket_ids
    ):
        msg_ticket_ids.append(sess.active_ticket_id)

    conditions: list[Any] = [
        Ticket.thread_id == thread_id,
        Ticket.thread_id.like(f"{thread_id}:%"),
    ]
    if msg_ticket_ids:
        conditions.append(Ticket.ticket_id.in_(msg_ticket_ids))

    tickets = list(
        db.scalars(
            select(Ticket)
            .where(
                Ticket.tenant_id == auth_ctx.tenant_id,
                Ticket.owner_user_id == auth_ctx.user_id,
                or_(*conditions),
            )
            .order_by(Ticket.created_at.desc())
        ).all()
    )
    return [
        {
            "ticket_id": t.ticket_id,
            "order_id": t.order_id,
            "action_type": t.action_type,
            "status": t.status,
            "summary": t.summary,
            "created_at": t.created_at.isoformat(),
            "updated_at": t.updated_at.isoformat(),
        }
        for t in tickets
    ]


def find_session_for_ticket(db: Session, ticket: Ticket) -> ChatSession | None:
    """Locate the user ChatSession associated with a ticket (including multi-order threads)."""
    candidates = [ticket.thread_id]
    if ":" in ticket.thread_id:
        candidates.append(ticket.thread_id.split(":", 1)[0])

    for tid in candidates:
        sess = db.scalar(
            select(ChatSession).where(
                ChatSession.thread_id == tid,
                ChatSession.tenant_id == ticket.tenant_id,
                ChatSession.owner_user_id == ticket.owner_user_id,
            )
        )
        if sess is not None:
            return sess

    return db.scalar(
        select(ChatSession)
        .where(
            ChatSession.tenant_id == ticket.tenant_id,
            ChatSession.owner_user_id == ticket.owner_user_id,
            ChatSession.active_ticket_id == ticket.ticket_id,
        )
        .order_by(ChatSession.updated_at.desc())
    )


def sync_ticket_event_to_chat(
    db: Session,
    ticket: Ticket,
    *,
    role: str,
    content: str,
) -> None:
    """Append an operator approval/close or ticket action update into the user's chat session."""
    sess = find_session_for_ticket(db, ticket)
    if sess is None or sess.is_deleted:
        return
    append_chat_message(
        db,
        session=sess,
        role=role,
        content=content,
        ticket_id=ticket.ticket_id,
    )


def push_order_notification_to_user(
    db: Session,
    order: Order,
    *,
    content: str,
    fallback_title: str = "订单物流通知",
) -> str:
    """Proactively push an order shipment/delivery message into the owner's active chat session."""
    active_ticket = db.scalar(
        select(Ticket)
        .where(
            Ticket.tenant_id == order.tenant_id,
            Ticket.owner_user_id == order.owner_user_id,
            Ticket.order_id == order.order_id,
            Ticket.status.notin_([TicketStatus.CLOSED.value, TicketStatus.CANCELLED.value]),
        )
        .order_by(Ticket.updated_at.desc())
    )

    sess: ChatSession | None = None
    if active_ticket is not None:
        candidate = find_session_for_ticket(db, active_ticket)
        if candidate is not None and not candidate.is_deleted:
            sess = candidate

    if sess is None:
        sess = db.scalar(
            select(ChatSession)
            .where(
                ChatSession.tenant_id == order.tenant_id,
                ChatSession.owner_user_id == order.owner_user_id,
                ChatSession.is_deleted.is_(False),
            )
            .order_by(ChatSession.updated_at.desc())
        )

    if sess is None:
        now = datetime.now(UTC)
        sess = ChatSession(
            thread_id=f"notify-{uuid4().hex[:10]}",
            tenant_id=order.tenant_id,
            owner_user_id=order.owner_user_id,
            title=fallback_title,
            active_ticket_id=active_ticket.ticket_id if active_ticket else None,
            is_deleted=False,
            created_at=now,
            updated_at=now,
        )
        db.add(sess)
        db.flush()

    append_chat_message(
        db,
        session=sess,
        role="agent",
        content=content,
        ticket_id=active_ticket.ticket_id if active_ticket else sess.active_ticket_id,
    )
    return sess.thread_id
