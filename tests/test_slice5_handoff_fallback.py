"""Slice 5 black-box TDD tests: handoff summary, escalated isolation, timeouts, audit API."""

from __future__ import annotations

from collections.abc import Generator
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from langchain_core.messages import AIMessage, BaseMessage
from langgraph.checkpoint.postgres import PostgresSaver
from psycopg_pool import ConnectionPool
from sqlalchemy import select
from sqlalchemy.orm import Session

from support_agent.agent import SupportOrchestrator, to_psycopg_conninfo
from support_agent.api.operator import router as operator_router
from support_agent.api.operator import system_router
from support_agent.auth import OperatorAuthContext, UserAuthContext, sign_operator_token
from support_agent.db.session import get_db
from support_agent.models import (
    ActionType,
    ApprovalRequest,
    ApprovalStatus,
    Order,
    OrderStatus,
    TenantRiskPolicy,
    Ticket,
    TicketMessage,
    TicketStatus,
)
from support_agent.state_machine.timeouts import process_ticket_timeouts
from support_agent.tools import escalate_to_human, request_refund

TEST_SECRET = "slice5-test-ephemeral-signing-secret-32b"


class SimpleReplyLLM:
    def bind_tools(self, _tools: list[Any]) -> SimpleReplyLLM:
        return self

    def invoke(self, _messages: list[BaseMessage]) -> AIMessage:
        return AIMessage(content="请问您能补充一下具体订单号吗？")


@pytest.fixture()
def pg_checkpointer(test_database_url: str) -> Generator[PostgresSaver, None, None]:
    conninfo = to_psycopg_conninfo(test_database_url)
    with ConnectionPool(
        conninfo=conninfo,
        min_size=1,
        max_size=4,
        kwargs={"autocommit": True, "prepare_threshold": 0},
    ) as pool:
        saver = PostgresSaver(pool)
        saver.setup()
        yield saver


def _seed_order_and_ticket(
    db: Session,
    *,
    order_id: str = "ORD-ESC-1",
    ticket_id: str = "TKT-ESC-1",
    tenant_id: str = "tenant-a",
    owner_user_id: str = "user-1",
    status: TicketStatus = TicketStatus.IN_PROGRESS,
    state_entered_at: datetime | None = None,
) -> tuple[Order, Ticket]:
    if db.get(TenantRiskPolicy, tenant_id) is None:
        db.add(TenantRiskPolicy(tenant_id=tenant_id))
    order = db.get(Order, order_id)
    if order is None:
        order = Order(
            order_id=order_id,
            tenant_id=tenant_id,
            owner_user_id=owner_user_id,
            order_status=OrderStatus.UNSHIPPED.value,
            paid_amount=Decimal("200.00"),
            shipping_address={"city": "Shanghai"},
            logistics_info={"carrier": "SF", "events": []},
        )
        db.add(order)
        db.flush()
    now = state_entered_at or datetime.now(UTC)
    ticket = Ticket(
        ticket_id=ticket_id,
        tenant_id=tenant_id,
        owner_user_id=owner_user_id,
        order_id=order_id,
        thread_id=f"thread-{ticket_id}",
        action_type=ActionType.REFUND.value,
        status=status.value,
        summary="After-sales issue",
        state_entered_at=now,
    )
    db.add(ticket)
    db.commit()
    return order, ticket


def _make_client(
    db: Session, orch: SupportOrchestrator, monkeypatch: pytest.MonkeyPatch
) -> TestClient:
    monkeypatch.setenv("AUTH_SIGNING_SECRET", TEST_SECRET)
    from support_agent.config import get_settings

    get_settings.cache_clear()
    app = FastAPI()
    app.state.orchestrator = orch
    app.include_router(operator_router)
    app.include_router(system_router)

    def _override_db() -> Generator[Session, None, None]:
        yield db

    app.dependency_overrides[get_db] = _override_db
    return TestClient(app)


def test_escalate_to_human_tool_generates_handoff_summary_and_blocks_further_writes(
    db_session: Session,
) -> None:
    _, ticket = _seed_order_and_ticket(db_session)
    ctx = UserAuthContext(tenant_id="tenant-a", user_id="user-1", session_id="s-esc")
    cfg = {"configurable": {"db": db_session, "auth_ctx": ctx, "thread_id": ticket.thread_id}}

    res = escalate_to_human.invoke(
        {
            "ticket_id": ticket.ticket_id,
            "trigger_category": "PROXY_VERIFICATION",
            "reason": "User claims to act on behalf of family member",
        },
        config=cfg,
    )
    assert res["ok"] is True
    assert res["data"]["status"] == TicketStatus.ESCALATED.value
    assert res["data"]["handoff_summary"]["trigger_category"] == "PROXY_VERIFICATION"

    # Once ESCALATED, automated write tools MUST be frozen (REQ-STM-07, INV-06).
    blocked = request_refund.invoke(
        {
            "ticket_id": ticket.ticket_id,
            "order_id": "ORD-ESC-1",
            "amount": Decimal("10.00"),
            "reason": "try write while escalated",
        },
        config=cfg,
    )
    assert blocked["ok"] is False
    assert blocked["error_code"] == "TICKET_STATE_FROZEN"


def test_high_risk_complaint_and_stalled_turns_trigger_escalation_and_operator_close(
    db_session: Session,
    pg_checkpointer: PostgresSaver,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, ticket = _seed_order_and_ticket(db_session, order_id="ORD-HR-1", ticket_id="TKT-HR-1")
    orch = SupportOrchestrator(
        llm=SimpleReplyLLM(), checkpointer=pg_checkpointer, extra_tools=(escalate_to_human,)
    )
    user_ctx = UserAuthContext(tenant_id="tenant-a", user_id="user-1", session_id="s-hr")

    # High-risk complaint keyword triggers immediate ESCALATED + handoff summary.
    res = orch.handle_user_message(
        db_session,
        user_ctx,
        thread_id=ticket.thread_id,
        ticket_id=ticket.ticket_id,
        user_message="你们不处理我就打 12315 市场监管举报！",
    )
    assert res["status"] == TicketStatus.ESCALATED.value
    db_session.refresh(ticket)
    assert ticket.handoff_summary is not None
    assert ticket.handoff_summary["trigger_category"] == "HIGH_RISK_COMPLAINT"

    # Follow-up message while ESCALATED records user message without mutating status.
    followup = orch.handle_user_message(
        db_session,
        user_ctx,
        thread_id=ticket.thread_id,
        ticket_id=ticket.ticket_id,
        user_message="补充一下我的联系电话 13812345678",
    )
    assert followup["status"] == TicketStatus.ESCALATED.value
    msgs = list(
        db_session.scalars(
            select(TicketMessage).where(TicketMessage.ticket_id == ticket.ticket_id)
        ).all()
    )
    assert any("联系电话" in m.content for m in msgs)

    # Operator lists escalated queue, queries audit timeline, and closes ticket.
    client = _make_client(db_session, orch, monkeypatch)
    op_a = sign_operator_token(
        OperatorAuthContext(tenant_id="tenant-a", operator_id="agent-99", role="HUMAN_AGENT"),
        secret=TEST_SECRET,
    )
    op_b = sign_operator_token(
        OperatorAuthContext(tenant_id="tenant-b", operator_id="agent-88", role="HUMAN_AGENT"),
        secret=TEST_SECRET,
    )

    q_resp = client.get(
        "/api/v1/operator/tickets/escalated",
        headers={"Authorization": f"Bearer {op_a}"},
    )
    assert q_resp.status_code == 200
    assert any(item["ticket_id"] == ticket.ticket_id for item in q_resp.json()["items"])

    # Audit logs endpoint enforces tenant isolation!
    audit_ok = client.get(
        f"/api/v1/operator/tickets/{ticket.ticket_id}/audit-logs",
        headers={"Authorization": f"Bearer {op_a}"},
    )
    assert audit_ok.status_code == 200
    assert len(audit_ok.json()["items"]) >= 1

    audit_cross = client.get(
        f"/api/v1/operator/tickets/{ticket.ticket_id}/audit-logs",
        headers={"Authorization": f"Bearer {op_b}"},
    )
    assert audit_cross.status_code == 404

    close_resp = client.post(
        f"/api/v1/operator/tickets/{ticket.ticket_id}/close",
        headers={"Authorization": f"Bearer {op_a}"},
        json={"target_status": "CLOSED", "resolution_note": "人工电话沟通妥善解决"},
    )
    assert close_resp.status_code == 200
    assert close_resp.json()["status"] == TicketStatus.CLOSED.value

    # Stalled turns (>= 3 turns with no tool progress) auto-escalates.
    _, stalled_tkt = _seed_order_and_ticket(
        db_session, order_id="ORD-STALL", ticket_id="TKT-STALL"
    )
    last_res: dict[str, Any] = {}
    for idx in range(3):
        last_res = orch.handle_user_message(
            db_session,
            user_ctx,
            thread_id=stalled_tkt.thread_id,
            ticket_id=stalled_tkt.ticket_id,
            user_message=f"第 {idx + 1} 次问：怎么回事？",
        )
    assert last_res["status"] == TicketStatus.ESCALATED.value


def test_ticket_timeouts_72h_waiting_24h_approval_and_48h_resolved(
    db_session: Session,
) -> None:
    now = datetime.now(UTC)

    # 1. WAITING_USER > 72h -> CANCELLED.
    _, t_wait = _seed_order_and_ticket(
        db_session,
        order_id="ORD-TO-1",
        ticket_id="TKT-TO-WAIT",
        status=TicketStatus.WAITING_USER,
        state_entered_at=now - timedelta(hours=73),
    )

    # 2. PENDING_APPROVAL > 24h -> ESCALATED + approval EXPIRED + frozen refund released.
    order_app, t_app = _seed_order_and_ticket(
        db_session,
        order_id="ORD-TO-2",
        ticket_id="TKT-TO-APP",
        status=TicketStatus.PENDING_APPROVAL,
        state_entered_at=now - timedelta(hours=25),
    )
    order_app.pending_refund_amount = Decimal("80.00")
    approval = ApprovalRequest(
        tenant_id="tenant-a",
        ticket_id=t_app.ticket_id,
        order_id=order_app.order_id,
        thread_id=t_app.thread_id,
        action_type=ActionType.REFUND.value,
        action_payload_snapshot={"order_id": order_app.order_id, "amount": "80.00"},
        order_state_snapshot={"order_status": OrderStatus.UNSHIPPED.value},
        risk_reasons=["REFUND_AMOUNT_EXCEEDS_L1_LIMIT"],
        idempotency_key="idem-timeout-exp-1",
        status=ApprovalStatus.PENDING.value,
        expires_at=now - timedelta(hours=1),
        created_at=now - timedelta(hours=25),
    )
    db_session.add(approval)

    # 3. RESOLVED > 48h -> CLOSED.
    _, t_res = _seed_order_and_ticket(
        db_session,
        order_id="ORD-TO-3",
        ticket_id="TKT-TO-RES",
        status=TicketStatus.RESOLVED,
        state_entered_at=now - timedelta(hours=49),
    )
    db_session.commit()

    summary = process_ticket_timeouts(db_session, now=now)
    assert summary["waiting_user_cancelled"] == 1
    assert summary["approval_escalated"] == 1
    assert summary["resolved_closed"] == 1

    db_session.refresh(t_wait)
    db_session.refresh(t_app)
    db_session.refresh(t_res)
    db_session.refresh(order_app)
    db_session.refresh(approval)

    assert t_wait.status == TicketStatus.CANCELLED.value
    assert t_app.status == TicketStatus.ESCALATED.value
    assert t_app.handoff_summary is not None
    assert approval.status == ApprovalStatus.EXPIRED.value
    assert order_app.pending_refund_amount == Decimal("0.00")
    assert t_res.status == TicketStatus.CLOSED.value


def test_escalation_from_resolved_and_first_turn_without_ticket_populates_handoff_queue(
    db_session: Session,
    pg_checkpointer: PostgresSaver,
) -> None:
    # Case 1: Ticket already in RESOLVED -> user says "我要转人工" -> RESOLVED->IN_PROGRESS->ESCALATED.
    _, resolved_tkt = _seed_order_and_ticket(
        db_session,
        order_id="ORD-RES-ESC",
        ticket_id="TKT-RES-ESC",
        status=TicketStatus.RESOLVED,
    )
    orch = SupportOrchestrator(
        llm=SimpleReplyLLM(), checkpointer=pg_checkpointer, extra_tools=(escalate_to_human,)
    )
    user_ctx = UserAuthContext(tenant_id="tenant-a", user_id="user-1", session_id="s-res-esc")
    res1 = orch.handle_user_message(
        db_session,
        user_ctx,
        thread_id=resolved_tkt.thread_id,
        ticket_id=resolved_tkt.ticket_id,
        user_message="我要转人工",
    )
    assert res1["status"] == TicketStatus.ESCALATED.value
    db_session.refresh(resolved_tkt)
    assert resolved_tkt.status == TicketStatus.ESCALATED.value
    assert resolved_tkt.handoff_summary is not None
    assert resolved_tkt.handoff_summary["trigger_category"] == "USER_REQUEST"

    # Case 2: First-turn escalation with no existing ticket auto-creates OPEN->ESCALATED ticket.
    res2 = orch.handle_user_message(
        db_session,
        user_ctx,
        thread_id="thread-first-turn-esc",
        user_message="我要打 12315 市场监管举报订单 ORD-RES-ESC",
    )
    assert res2["status"] == TicketStatus.ESCALATED.value
    assert res2["ticket_id"] is not None
    created = db_session.get(Ticket, res2["ticket_id"])
    assert created is not None
    assert created.status == TicketStatus.ESCALATED.value
    assert created.handoff_summary is not None
    assert created.handoff_summary["trigger_category"] == "HIGH_RISK_COMPLAINT"
