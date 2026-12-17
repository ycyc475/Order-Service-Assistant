"""End-user synchronous FastAPI endpoints (chat sessions, messages, tickets, cancel, confirm)."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException, Request, status
from langchain_core.runnables import RunnableConfig
from langgraph.types import Command
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from support_agent.agent.graph import SupportOrchestrator
from support_agent.agent.sessions import (
    SessionOwnershipError,
    ensure_user_session,
    list_session_tickets,
    sync_ticket_event_to_chat,
)
from support_agent.audit.logger import write_audit_log
from support_agent.auth.context import UserAuthContext
from support_agent.auth.dependencies import get_user_auth_context
from support_agent.db.session import get_db
from support_agent.models.enums import (
    ActorType,
    ApprovalStatus,
    DecisionResult,
    RiskLevel,
    TicketStatus,
)
from support_agent.models.tables import (
    Account,
    ApprovalRequest,
    ChatMessage,
    ChatSession,
    Order,
    Ticket,
)
from support_agent.tools.readonly import get_ticket_detail, list_my_tickets
from support_agent.tools.writes import cancel_ticket_by_user, confirm_ticket_resolution

router = APIRouter(prefix="/api/v1", tags=["user"])


class CreateSessionRequest(BaseModel):
    title: str | None = None


class ChatMessageRequest(BaseModel):
    thread_id: str = Field(..., min_length=1)
    message: str = Field(..., min_length=1)
    ticket_id: str | None = None
    message_seq: str | None = None


class CancelTicketRequest(BaseModel):
    reason: str = Field(default="用户主动撤单", min_length=1)


class ConfirmResolutionRequest(BaseModel):
    satisfied: bool
    feedback: str | None = None


class DefaultShippingAddressRequest(BaseModel):
    recipient_name: str = Field(..., min_length=1)
    phone: str = Field(..., min_length=6)
    province: str = Field(..., min_length=1)
    city: str = Field(..., min_length=1)
    district: str = Field(..., min_length=1)
    detail_address: str = Field(..., min_length=1)


@router.get("/profile/shipping-address")
def get_default_shipping_address(
    db: Session = Depends(get_db),
    auth_ctx: UserAuthContext = Depends(get_user_auth_context),
) -> dict[str, Any]:
    account = db.scalar(
        select(Account).where(
            Account.tenant_id == auth_ctx.tenant_id,
            Account.actor_id == auth_ctx.user_id,
            Account.channel == "USER",
        )
    )
    address: dict[str, Any] = dict(account.default_shipping_address or {}) if account else {}
    if not address:
        latest_order = db.scalar(
            select(Order)
            .where(
                Order.tenant_id == auth_ctx.tenant_id,
                Order.owner_user_id == auth_ctx.user_id,
            )
            .order_by(Order.created_at.desc())
        )
        if latest_order is not None and latest_order.shipping_address:
            address = dict(latest_order.shipping_address)
    return {
        "user_id": auth_ctx.user_id,
        "display_name": account.display_name if account else auth_ctx.user_id,
        "shipping_address": address,
    }


@router.put("/profile/shipping-address")
def update_default_shipping_address(
    body: DefaultShippingAddressRequest,
    db: Session = Depends(get_db),
    auth_ctx: UserAuthContext = Depends(get_user_auth_context),
) -> dict[str, Any]:
    account = db.scalar(
        select(Account)
        .where(
            Account.tenant_id == auth_ctx.tenant_id,
            Account.actor_id == auth_ctx.user_id,
            Account.channel == "USER",
        )
        .with_for_update()
    )
    if account is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Account not found")

    new_addr = body.model_dump()
    account.default_shipping_address = new_addr
    write_audit_log(
        db,
        tenant_id=auth_ctx.tenant_id,
        actor_type=ActorType.USER,
        actor_id=auth_ctx.user_id,
        action_type="UPDATE_DEFAULT_ADDRESS",
        risk_level=RiskLevel.L1,
        decision_result=DecisionResult.EXECUTED,
        reason="User updated default shipping address",
    )
    db.commit()
    return {
        "user_id": auth_ctx.user_id,
        "display_name": account.display_name,
        "shipping_address": new_addr,
    }


def _get_orchestrator(request: Request) -> SupportOrchestrator:
    orch = getattr(request.app.state, "orchestrator", None)
    if not isinstance(orch, SupportOrchestrator):
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="SupportOrchestrator is not initialized",
        )
    return orch


def _serialize_session(db: Session, sess: ChatSession, message_count: int = 0) -> dict[str, Any]:
    live_status: str | None = None
    if sess.active_ticket_id is not None:
        tkt = db.get(Ticket, sess.active_ticket_id)
        if tkt is not None:
            live_status = tkt.status
    return {
        "thread_id": sess.thread_id,
        "title": sess.title,
        "active_ticket_id": sess.active_ticket_id,
        "active_ticket_status": live_status,
        "message_count": message_count,
        "created_at": sess.created_at.isoformat(),
        "updated_at": sess.updated_at.isoformat(),
    }


@router.get("/chat/sessions")
def list_chat_sessions(
    db: Session = Depends(get_db),
    auth_ctx: UserAuthContext = Depends(get_user_auth_context),
) -> dict[str, Any]:
    sessions = list(
        db.scalars(
            select(ChatSession)
            .where(
                ChatSession.tenant_id == auth_ctx.tenant_id,
                ChatSession.owner_user_id == auth_ctx.user_id,
                ChatSession.is_deleted.is_(False),
            )
            .order_by(ChatSession.updated_at.desc())
            .limit(50)
        ).all()
    )
    items: list[dict[str, Any]] = []
    for s in sessions:
        cnt = int(
            db.scalar(
                select(func.count(ChatMessage.message_id)).where(
                    ChatMessage.tenant_id == auth_ctx.tenant_id,
                    ChatMessage.thread_id == s.thread_id,
                )
            )
            or 0
        )
        items.append(_serialize_session(db, s, message_count=cnt))
    return {"items": items}


@router.post("/chat/sessions")
def create_chat_session(
    body: CreateSessionRequest | None = None,
    db: Session = Depends(get_db),
    auth_ctx: UserAuthContext = Depends(get_user_auth_context),
) -> dict[str, Any]:
    thread_id = f"chat-{uuid4().hex[:12]}"
    title = body.title if body and body.title else None
    sess = ensure_user_session(db, auth_ctx, thread_id=thread_id, initial_message=title)
    db.commit()
    return _serialize_session(db, sess, message_count=0)


@router.get("/chat/sessions/{thread_id}/messages")
def get_chat_session_messages(
    thread_id: str,
    db: Session = Depends(get_db),
    auth_ctx: UserAuthContext = Depends(get_user_auth_context),
) -> dict[str, Any]:
    sess = db.scalar(
        select(ChatSession).where(
            ChatSession.thread_id == thread_id,
            ChatSession.tenant_id == auth_ctx.tenant_id,
            ChatSession.owner_user_id == auth_ctx.user_id,
            ChatSession.is_deleted.is_(False),
        )
    )
    if sess is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Chat session not found"
        )

    msgs = list(
        db.scalars(
            select(ChatMessage)
            .where(
                ChatMessage.tenant_id == auth_ctx.tenant_id,
                ChatMessage.thread_id == sess.thread_id,
            )
            .order_by(ChatMessage.created_at.asc())
        ).all()
    )
    return {
        "session": _serialize_session(db, sess, message_count=len(msgs)),
        "session_tickets": list_session_tickets(db, auth_ctx, thread_id=sess.thread_id),
        "messages": [
            {
                "message_id": str(m.message_id),
                "role": m.role,
                "content": m.content,
                "ticket_id": m.ticket_id,
                "tool_trace": m.tool_trace or [],
                "llm_mode": m.llm_mode,
                "created_at": m.created_at.isoformat(),
            }
            for m in msgs
        ],
    }


@router.delete("/chat/sessions/{thread_id}")
def delete_chat_session(
    thread_id: str,
    db: Session = Depends(get_db),
    auth_ctx: UserAuthContext = Depends(get_user_auth_context),
) -> dict[str, bool]:
    sess = db.scalar(
        select(ChatSession)
        .where(
            ChatSession.thread_id == thread_id,
            ChatSession.tenant_id == auth_ctx.tenant_id,
            ChatSession.owner_user_id == auth_ctx.user_id,
            ChatSession.is_deleted.is_(False),
        )
        .with_for_update()
    )
    if sess is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Chat session not found"
        )
    sess.is_deleted = True
    sess.updated_at = datetime.now(UTC)
    db.commit()
    return {"ok": True}


@router.post("/chat/messages")
def post_chat_message(
    body: ChatMessageRequest,
    request: Request,
    db: Session = Depends(get_db),
    auth_ctx: UserAuthContext = Depends(get_user_auth_context),
) -> dict[str, Any]:
    orch = _get_orchestrator(request)
    try:
        return orch.handle_user_message(
            db,
            auth_ctx,
            thread_id=body.thread_id,
            user_message=body.message,
            ticket_id=body.ticket_id,
            message_seq=body.message_seq,
        )
    except SessionOwnershipError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)
        ) from exc


@router.get("/tickets")
def get_my_tickets(
    order_id: str | None = None,
    db: Session = Depends(get_db),
    auth_ctx: UserAuthContext = Depends(get_user_auth_context),
) -> dict[str, Any]:
    cfg: RunnableConfig = {"configurable": {"db": db, "auth_ctx": auth_ctx}}
    result: dict[str, Any] = list_my_tickets.invoke({"order_id": order_id}, config=cfg)
    return result


@router.get("/tickets/{ticket_id}")
def get_my_ticket_detail(
    ticket_id: str,
    db: Session = Depends(get_db),
    auth_ctx: UserAuthContext = Depends(get_user_auth_context),
) -> dict[str, Any]:
    cfg: RunnableConfig = {"configurable": {"db": db, "auth_ctx": auth_ctx}}
    result: dict[str, Any] = get_ticket_detail.invoke({"ticket_id": ticket_id}, config=cfg)
    if not result.get("ok"):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=result)
    return result


@router.post("/tickets/{ticket_id}/cancel")
def cancel_my_ticket(
    ticket_id: str,
    body: CancelTicketRequest,
    request: Request,
    db: Session = Depends(get_db),
    auth_ctx: UserAuthContext = Depends(get_user_auth_context),
) -> dict[str, Any]:
    orch = _get_orchestrator(request)
    ticket = db.scalar(
        select(Ticket).where(
            Ticket.ticket_id == ticket_id,
            Ticket.tenant_id == auth_ctx.tenant_id,
            Ticket.owner_user_id == auth_ctx.user_id,
        )
    )
    was_pending = ticket is not None and ticket.status == TicketStatus.PENDING_APPROVAL.value
    pending_approval_id = ""
    if was_pending and ticket is not None:
        pending = db.scalar(
            select(ApprovalRequest).where(
                ApprovalRequest.ticket_id == ticket.ticket_id,
                ApprovalRequest.status == ApprovalStatus.PENDING.value,
            )
        )
        pending_approval_id = str(pending.approval_id) if pending else ""

    cfg: RunnableConfig = {
        "configurable": {
            "db": db,
            "auth_ctx": auth_ctx,
            "thread_id": ticket.thread_id if ticket else f"thread-{auth_ctx.session_id}",
            "downstream": orch.downstream,
        }
    }
    res: dict[str, Any] = cancel_ticket_by_user.invoke(
        {"ticket_id": ticket_id, "reason": body.reason}, config=cfg
    )
    if res.get("ok") and ticket is not None:
        if was_pending:
            orch.graph.invoke(
                Command(
                    resume={
                        "decision": "CANCELLED_BY_USER",
                        "reason": body.reason,
                        "approval_id": pending_approval_id,
                    }
                ),
                config=cfg,
            )
        sync_ticket_event_to_chat(
            db, ticket, role="agent", content=str(res.get("message", "已撤销工单"))
        )
        db.commit()
    return res


@router.post("/tickets/{ticket_id}/confirm")
def confirm_my_ticket_resolution(
    ticket_id: str,
    body: ConfirmResolutionRequest,
    db: Session = Depends(get_db),
    auth_ctx: UserAuthContext = Depends(get_user_auth_context),
) -> dict[str, Any]:
    cfg: RunnableConfig = {"configurable": {"db": db, "auth_ctx": auth_ctx}}
    res: dict[str, Any] = confirm_ticket_resolution.invoke(
        {"ticket_id": ticket_id, "satisfied": body.satisfied, "feedback": body.feedback},
        config=cfg,
    )
    if res.get("ok"):
        ticket = db.scalar(
            select(Ticket).where(
                Ticket.ticket_id == ticket_id,
                Ticket.tenant_id == auth_ctx.tenant_id,
                Ticket.owner_user_id == auth_ctx.user_id,
            )
        )
        if ticket is not None:
            sync_ticket_event_to_chat(
                db, ticket, role="agent", content=str(res.get("message", "已更新工单状态"))
            )
            db.commit()
    return res
