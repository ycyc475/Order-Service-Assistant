"""Black-box TDD tests for user default shipping address profile and proactive shipment push."""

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

TEST_SECRET = "shipping-push-test-ephemeral-signing-key"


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


def test_user_default_shipping_address_crud_and_proactive_shipment_push(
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
    op_headers = {
        "Authorization": f"Bearer {sign_operator_token(OperatorAuthContext(tenant_id='tenant-demo', operator_id='op-demo-1', role='SUPERVISOR'), secret=TEST_SECRET)}"
    }

    # 1. User fetches default shipping address (seeded on account).
    prof = client.get("/api/v1/profile/shipping-address", headers=u1_headers)
    assert prof.status_code == 200
    assert prof.json()["shipping_address"]["recipient_name"] == "张三"

    # 2. User updates default shipping address online.
    updated = client.put(
        "/api/v1/profile/shipping-address",
        headers=u1_headers,
        json={
            "recipient_name": "张三丰",
            "phone": "13911112222",
            "province": "上海市",
            "city": "上海市",
            "district": "徐汇区",
            "detail_address": "漕河泾桂平路 88 号",
        },
    )
    assert updated.status_code == 200
    assert updated.json()["shipping_address"]["detail_address"] == "漕河泾桂平路 88 号"

    # 3. User starts a chat session first (like asking about order).
    sess = client.post("/api/v1/chat/sessions", headers=u1_headers, json={})
    assert sess.status_code == 200
    thread_id = sess.json()["thread_id"]
    assert (
        client.post(
            "/api/v1/chat/messages",
            headers=u1_headers,
            json={"thread_id": thread_id, "message": "查看我的所有订单"},
        ).status_code
        == 200
    )

    # 4. Operator simulates shipping ORD-DEMO-L2 with carrier & tracking_no.
    sim = client.post(
        "/api/v1/dev/orders/ORD-DEMO-L2/simulate",
        headers=op_headers,
        json={"action": "SHIP", "carrier": "顺丰速运", "tracking_no": "SF99887766"},
    )
    assert sim.status_code == 200
    sim_body = sim.json()
    assert sim_body["order_status"] == "SHIPPED"
    assert sim_body["logistics_info"]["carrier"] == "顺丰速运"
    assert sim_body["logistics_info"]["tracking_no"] == "SF99887766"
    assert len(sim_body["logistics_info"]["events"]) >= 1
    assert sim_body["notified_thread_id"] == thread_id

    # 5. User reloads /chat messages -> proactive shipment push is immediately present!
    hist = client.get(f"/api/v1/chat/sessions/{thread_id}/messages", headers=u1_headers)
    assert hist.status_code == 200
    last_msg = hist.json()["messages"][-1]
    assert "已发货" in last_msg["content"]
    assert "ORD-DEMO-L2" in last_msg["content"]
    assert "顺丰速运" in last_msg["content"]
    assert "SF99887766" in last_msg["content"]
    assert "中关村大街 88 号" in last_msg["content"]
