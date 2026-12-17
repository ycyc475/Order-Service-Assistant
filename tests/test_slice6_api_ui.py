"""Slice 6 black-box TDD tests: sync FastAPI app, ENABLE_DEV_SEED gate, UI, and E2E loop."""

from __future__ import annotations

from collections.abc import Generator
from decimal import Decimal
from typing import Any

import pytest
from fastapi.testclient import TestClient
from langchain_core.messages import AIMessage, BaseMessage
from langgraph.checkpoint.postgres import PostgresSaver
from psycopg_pool import ConnectionPool
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from support_agent.agent import to_psycopg_conninfo
from support_agent.auth import (
    OperatorAuthContext,
    UserAuthContext,
    sign_operator_token,
    sign_user_token,
)
from support_agent.config import get_settings
from support_agent.main import create_app
from support_agent.models import Order, Ticket, TicketStatus

TEST_SECRET = "slice6-test-ephemeral-signing-secret-32b"


class E2EScriptedLLM:
    def __init__(self, db_factory: sessionmaker[Session]) -> None:
        self._db_factory = db_factory
        self._step = 0

    def bind_tools(self, _tools: list[Any]) -> E2EScriptedLLM:
        return self

    def invoke(self, _messages: list[BaseMessage]) -> AIMessage:
        self._step += 1
        if self._step == 1:
            return AIMessage(
                content="",
                tool_calls=[
                    {
                        "id": "e2e-1",
                        "name": "create_after_sales_ticket",
                        "args": {
                            "order_id": "ORD-DEMO-L2",
                            "action_type": "REFUND",
                            "summary": "大额退款 150 元",
                        },
                    }
                ],
            )
        if self._step == 2:
            with self._db_factory() as s:
                tkt = s.scalar(select(Ticket).where(Ticket.order_id == "ORD-DEMO-L2"))
                assert tkt is not None
                tid = tkt.ticket_id
            return AIMessage(
                content="",
                tool_calls=[
                    {
                        "id": "e2e-2",
                        "name": "request_refund",
                        "args": {
                            "ticket_id": tid,
                            "order_id": "ORD-DEMO-L2",
                            "amount": "150.00",
                            "reason": "商品不合适申请大额退款",
                        },
                    }
                ],
            )
        return AIMessage(content="已收到，请查看最新工单状态。")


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


def test_dev_seed_endpoint_is_disabled_by_default_returns_404(
    db_session: Session,
    db_session_factory: sessionmaker[Session],
    pg_checkpointer: PostgresSaver,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _ = db_session
    monkeypatch.setenv("AUTH_SIGNING_SECRET", TEST_SECRET)
    monkeypatch.delenv("ENABLE_DEV_SEED", raising=False)
    get_settings.cache_clear()

    app = create_app(
        llm=E2EScriptedLLM(db_session_factory),
        checkpointer=pg_checkpointer,
        session_factory=db_session_factory,
    )
    client = TestClient(app)

    resp = client.post("/api/v1/dev/seed")
    assert resp.status_code == 404


def test_minimal_ui_and_full_e2e_hitl_audit_loop_with_dev_seed_enabled(
    db_session: Session,
    db_session_factory: sessionmaker[Session],
    pg_checkpointer: PostgresSaver,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _ = db_session
    monkeypatch.setenv("AUTH_SIGNING_SECRET", TEST_SECRET)
    monkeypatch.setenv("ENABLE_DEV_SEED", "true")
    get_settings.cache_clear()

    app = create_app(
        llm=E2EScriptedLLM(db_session_factory),
        checkpointer=pg_checkpointer,
        session_factory=db_session_factory,
    )
    client = TestClient(app)

    # 1. Static dual-view minimal UI loads cleanly.
    ui_resp = client.get("/")
    assert ui_resp.status_code == 200
    assert "客服对话端" in ui_resp.text
    assert "人工审批" in ui_resp.text

    # 2. Dev seed works when ENABLE_DEV_SEED=true.
    seed_resp = client.post("/api/v1/dev/seed")
    assert seed_resp.status_code == 200
    assert "ORD-DEMO-L2" in seed_resp.json()["seeded_orders"]

    user_token = sign_user_token(
        UserAuthContext(tenant_id="tenant-demo", user_id="user-demo-1", session_id="sess-ui-1"),
        secret=TEST_SECRET,
    )
    op_token = sign_operator_token(
        OperatorAuthContext(tenant_id="tenant-demo", operator_id="op-demo-1", role="SUPERVISOR"),
        secret=TEST_SECRET,
    )

    # 3. Auth channel isolation: user token cannot access operator API and vice versa.
    assert (
        client.get(
            "/api/v1/operator/approvals", headers={"Authorization": f"Bearer {user_token}"}
        ).status_code
        == 401
    )
    assert (
        client.post(
            "/api/v1/chat/messages",
            headers={"Authorization": f"Bearer {op_token}"},
            json={"thread_id": "t1", "message": "hi"},
        ).status_code
        == 401
    )

    # 4. End-to-end HITL loop: user requests 150 refund -> PENDING_APPROVAL.
    chat_resp = client.post(
        "/api/v1/chat/messages",
        headers={"Authorization": f"Bearer {user_token}"},
        json={"thread_id": "thread-ui-e2e", "message": "给订单 ORD-DEMO-L2 退款 150 元"},
    )
    assert chat_resp.status_code == 200
    chat_body = chat_resp.json()
    assert chat_body["status"] == TicketStatus.PENDING_APPROVAL.value
    ticket_id = chat_body["ticket_id"]
    approval_id = chat_body["approval_id"]

    # 5. Operator sees pending approval and approves it -> RESOLVED.
    approvals_resp = client.get(
        "/api/v1/operator/approvals", headers={"Authorization": f"Bearer {op_token}"}
    )
    assert approvals_resp.status_code == 200
    assert any(a["approval_id"] == approval_id for a in approvals_resp.json()["items"])

    dec_resp = client.post(
        f"/api/v1/operator/approvals/{approval_id}/decision",
        headers={"Authorization": f"Bearer {op_token}"},
        json={"decision": "APPROVED", "reason": "核验通过，同意退款"},
    )
    assert dec_resp.status_code == 200
    assert dec_resp.json()["ticket_status"] == TicketStatus.RESOLVED.value

    # 6. Operator inspects chronological audit log timeline.
    audit_resp = client.get(
        f"/api/v1/operator/tickets/{ticket_id}/audit-logs",
        headers={"Authorization": f"Bearer {op_token}"},
    )
    assert audit_resp.status_code == 200
    assert len(audit_resp.json()["items"]) >= 3

    # 7. User confirms resolution -> CLOSED and order refunded amount persisted.
    confirm_resp = client.post(
        f"/api/v1/tickets/{ticket_id}/confirm",
        headers={"Authorization": f"Bearer {user_token}"},
        json={"satisfied": True, "feedback": "处理很顺利"},
    )
    assert confirm_resp.status_code == 200
    assert confirm_resp.json()["data"]["status"] == TicketStatus.CLOSED.value

    with db_session_factory() as verify_db:
        order = verify_db.get(Order, "ORD-DEMO-L2")
        assert order is not None
        assert order.refunded_amount == Decimal("150.00")
        assert order.pending_refund_amount == Decimal("0.00")


def test_demo_llm_multi_order_sequence_returns_rich_details_and_tool_trace(
    db_session: Session,
    db_session_factory: sessionmaker[Session],
    pg_checkpointer: PostgresSaver,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Regression test for screenshot flow: L0 detail -> L1 refund -> L2 refund on new order."""
    _ = db_session
    monkeypatch.setenv("AUTH_SIGNING_SECRET", TEST_SECRET)
    monkeypatch.setenv("ENABLE_DEV_SEED", "true")
    monkeypatch.delenv("LLM_API_KEY", raising=False)
    monkeypatch.delenv("DASHSCOPE_API_KEY", raising=False)
    get_settings.cache_clear()

    app = create_app(
        checkpointer=pg_checkpointer,
        session_factory=db_session_factory,
    )
    client = TestClient(app)
    assert client.post("/api/v1/dev/seed").status_code == 200

    user_token = sign_user_token(
        UserAuthContext(tenant_id="tenant-demo", user_id="user-demo-1", session_id="sess-demo"),
        secret=TEST_SECRET,
    )
    headers = {"Authorization": f"Bearer {user_token}"}

    # 1. Query order returns actual order fields + L0 tool trace.
    r1 = client.post(
        "/api/v1/chat/messages",
        headers=headers,
        json={"thread_id": "thread-demo-seq", "message": "查询订单 ORD-DEMO-L1 详情"},
    )
    assert r1.status_code == 200
    b1 = r1.json()
    assert "80.00" in b1["reply"]
    assert "未发货" in b1["reply"]
    assert b1["tool_trace"][0]["tool_name"] == "get_order_detail"
    assert b1["tool_trace"][0]["risk_level"] == "L0"

    # 2. L1 refund 30 on ORD-DEMO-L1 -> RESOLVED with multi-step trace.
    r2 = client.post(
        "/api/v1/chat/messages",
        headers=headers,
        json={"thread_id": "thread-demo-seq", "message": "给订单 ORD-DEMO-L1 退款 30 元"},
    )
    assert r2.status_code == 200
    b2 = r2.json()
    assert b2["status"] == TicketStatus.RESOLVED.value
    assert "30.00" in b2["reply"]
    assert [s["tool_name"] for s in b2["tool_trace"]] == [
        "create_after_sales_ticket",
        "request_refund",
    ]

    # 3. Same session & old resolved ticket_id, now request L2 refund 150 on ORD-DEMO-L2!
    r3 = client.post(
        "/api/v1/chat/messages",
        headers=headers,
        json={
            "thread_id": "thread-demo-seq",
            "ticket_id": b2["ticket_id"],
            "message": "给订单 ORD-DEMO-L2 退款 150 元",
        },
    )
    assert r3.status_code == 200
    b3 = r3.json()
    assert b3["status"] == TicketStatus.PENDING_APPROVAL.value
    assert b3["approval_id"] is not None
    assert b3["ticket_id"] != b2["ticket_id"]
    assert [s["tool_name"] for s in b3["tool_trace"]] == [
        "create_after_sales_ticket",
        "request_refund",
    ]
    assert b3["tool_trace"][1]["risk_level"] == "L2"

    # 4. Cross-user order query returns anti-enumeration guidance + DENIED trace.
    r4 = client.post(
        "/api/v1/chat/messages",
        headers=headers,
        json={
            "thread_id": "thread-demo-seq",
            "ticket_id": b3["ticket_id"],
            "message": "查询订单 ORD-DEMO-OTHER 详情",
        },
    )
    assert r4.status_code == 200
    b4 = r4.json()
    assert "未查到" in b4["reply"]
    assert b4["tool_trace"][0]["error_code"] == "RESOURCE_NOT_FOUND"


def test_default_llm_factory_configures_bailian_qwen_from_dashscope_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from langchain_openai import ChatOpenAI

    from support_agent.agent.llm import create_default_llm

    monkeypatch.delenv("LLM_API_KEY", raising=False)
    monkeypatch.delenv("LLM_MODEL", raising=False)
    monkeypatch.delenv("LLM_API_BASE", raising=False)
    monkeypatch.setenv("DASHSCOPE_API_KEY", "test-ephemeral-dashscope-key")
    get_settings.cache_clear()

    llm = create_default_llm()
    assert isinstance(llm, ChatOpenAI)
    assert llm.model_name == "qwen3.7-flash"
    assert llm.openai_api_base == "https://dashscope.aliyuncs.com/compatible-mode/v1"
    assert llm.extra_body == {"enable_thinking": False}


