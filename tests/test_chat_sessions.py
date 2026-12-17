"""Black-box TDD tests for persistent chat sessions, multi-session switching, and operator sync."""

from __future__ import annotations

from collections.abc import Generator

import pytest
from fastapi.testclient import TestClient
from langgraph.checkpoint.postgres import PostgresSaver
from psycopg_pool import ConnectionPool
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
from support_agent.models import TicketStatus

TEST_SECRET = "chat-sessions-test-ephemeral-signing-key"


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


def test_chat_sessions_persist_across_reloads_isolate_users_and_sync_operator_decisions(
    db_session: Session,
    db_session_factory: sessionmaker[Session],
    pg_checkpointer: PostgresSaver,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _ = db_session
    monkeypatch.setenv("AUTH_SIGNING_SECRET", TEST_SECRET)
    monkeypatch.setenv("ENABLE_DEV_SEED", "true")
    monkeypatch.delenv("LLM_API_KEY", raising=False)
    monkeypatch.delenv("DASHSCOPE_API_KEY", raising=False)
    get_settings.cache_clear()

    app = create_app(checkpointer=pg_checkpointer, session_factory=db_session_factory)
    client = TestClient(app)
    assert client.post("/api/v1/dev/seed").status_code == 200

    u1_headers = {
        "Authorization": f"Bearer {sign_user_token(UserAuthContext(tenant_id='tenant-demo', user_id='user-demo-1', session_id='s1'), secret=TEST_SECRET)}"
    }
    u2_headers = {
        "Authorization": f"Bearer {sign_user_token(UserAuthContext(tenant_id='tenant-demo', user_id='user-demo-2', session_id='s2'), secret=TEST_SECRET)}"
    }
    op_headers = {
        "Authorization": f"Bearer {sign_operator_token(OperatorAuthContext(tenant_id='tenant-demo', operator_id='op-demo-1', role='SUPERVISOR'), secret=TEST_SECRET)}"
    }

    # 1. Create a session and send an L0 query + L2 refund request.
    created = client.post("/api/v1/chat/sessions", headers=u1_headers, json={})
    assert created.status_code == 200
    thread_id = created.json()["thread_id"]

    r_l0 = client.post(
        "/api/v1/chat/messages",
        headers=u1_headers,
        json={"thread_id": thread_id, "message": "查看我的所有订单"},
    )
    assert r_l0.status_code == 200

    r_l2 = client.post(
        "/api/v1/chat/messages",
        headers=u1_headers,
        json={"thread_id": thread_id, "message": "给订单 ORD-DEMO-L2 退款 150 元"},
    )
    assert r_l2.status_code == 200
    approval_id = r_l2.json()["approval_id"]
    ticket_id = r_l2.json()["ticket_id"]
    assert approval_id is not None

    # 2. Simulate navigating away and returning: list sessions & fetch persisted messages + trace!
    sessions_resp = client.get("/api/v1/chat/sessions", headers=u1_headers)
    assert sessions_resp.status_code == 200
    sessions = sessions_resp.json()["items"]
    assert len(sessions) == 1
    assert sessions[0]["thread_id"] == thread_id
    assert sessions[0]["active_ticket_id"] == ticket_id
    assert sessions[0]["active_ticket_status"] == TicketStatus.PENDING_APPROVAL.value

    hist = client.get(f"/api/v1/chat/sessions/{thread_id}/messages", headers=u1_headers)
    assert hist.status_code == 200
    msgs = hist.json()["messages"]
    assert len(msgs) == 4  # 2 user + 2 agent
    assert msgs[1]["tool_trace"][0]["tool_name"] == "list_my_orders"
    assert msgs[3]["tool_trace"][1]["tool_name"] == "request_refund"

    # 3. Cross-user isolation: user-2 MUST NOT see or hijack user-1's session (404)!
    assert client.get(f"/api/v1/chat/sessions/{thread_id}/messages", headers=u2_headers).status_code == 404
    assert client.delete(f"/api/v1/chat/sessions/{thread_id}", headers=u2_headers).status_code == 404
    assert (
        client.post(
            "/api/v1/chat/messages",
            headers=u2_headers,
            json={"thread_id": thread_id, "message": "hijack"},
        ).status_code
        == 404
    )

    # 4. Operator approves L2 request in admin console -> notification & live RESOLVED sync back!
    dec = client.post(
        f"/api/v1/operator/approvals/{approval_id}/decision",
        headers=op_headers,
        json={"decision": "APPROVED", "reason": "管理员核验通过"},
    )
    assert dec.status_code == 200

    hist_after = client.get(f"/api/v1/chat/sessions/{thread_id}/messages", headers=u1_headers)
    assert hist_after.status_code == 200
    assert hist_after.json()["session"]["active_ticket_status"] == TicketStatus.RESOLVED.value
    msgs_after = hist_after.json()["messages"]
    assert len(msgs_after) == 5
    assert "审批" in msgs_after[-1]["content"]

    # 5. Soft delete hides session from user's sidebar without deleting underlying ticket!
    deleted = client.delete(f"/api/v1/chat/sessions/{thread_id}", headers=u1_headers)
    assert deleted.status_code == 200
    assert client.get("/api/v1/chat/sessions", headers=u1_headers).json()["items"] == []
    assert client.get(f"/api/v1/tickets/{ticket_id}", headers=u1_headers).status_code == 200
