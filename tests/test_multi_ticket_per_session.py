"""Black-box TDD tests: multi-order focus decoupling, multi-ticket session list, and ship-resolve."""

from __future__ import annotations

from collections.abc import Generator
from decimal import Decimal
from typing import Any

import pytest
from fastapi.testclient import TestClient
from langchain_core.messages import AIMessage, BaseMessage, SystemMessage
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
from support_agent.models import Order, OrderStatus, TenantRiskPolicy, Ticket, TicketStatus

TEST_SECRET = "multi-ticket-session-test-signing-key"


class FocusAwareScriptedLLM:
    """Reproduces real LLM behavior: reads [SYSTEM FACT] to decide create vs append."""

    def __init__(self) -> None:
        self.seen_system_facts: list[str] = []
        self._turn = 0

    def bind_tools(self, _tools: list[Any]) -> FocusAwareScriptedLLM:
        return self

    def invoke(self, messages: list[BaseMessage]) -> AIMessage:
        fact = ""
        for m in messages:
            if isinstance(m, SystemMessage) and "[SYSTEM FACT]" in str(m.content):
                fact = str(m.content)
        self.seen_system_facts.append(fact)

        last = messages[-1]
        if last.type == "tool":
            return AIMessage(content="已处理完成，请查看最新状态。")

        text = str(last.content)
        if "咖啡机" in text:
            return AIMessage(
                content="",
                tool_calls=[
                    {
                        "id": "call-coffee-tkt",
                        "name": "create_after_sales_ticket",
                        "args": {
                            "order_id": "ORD-U02-03",
                            "action_type": "GENERAL_AFTER_SALES",
                            "summary": "催发货：智能意式半自动咖啡机",
                        },
                    }
                ],
            )
        if "面膜" in text and "关键词搜" in text:
            return AIMessage(
                content="",
                tool_calls=[
                    {
                        "id": "call-mask-search",
                        "name": "search_my_orders",
                        "args": {"keyword": "面膜"},
                    }
                ],
            )
        if "面膜" in text:
            return AIMessage(
                content="",
                tool_calls=[
                    {
                        "id": "call-mask-detail",
                        "name": "get_order_detail",
                        "args": {"order_id": "ORD-U02-01"},
                    }
                ],
            )
        if "催发货" in text:
            # Mirror what a real LLM does: ONLY create a new ticket when SYSTEM FACT shows
            # ticket_id=NONE and focused_order_id=ORD-U02-01!
            if "focused_order_id=ORD-U02-01" in fact and "ticket_id=NONE" in fact:
                return AIMessage(
                    content="",
                    tool_calls=[
                        {
                            "id": "call-mask-tkt",
                            "name": "create_after_sales_ticket",
                            "args": {
                                "order_id": "ORD-U02-01",
                                "action_type": "GENERAL_AFTER_SALES",
                                "summary": "催发货：玻尿酸补水保湿面膜礼盒",
                            },
                        }
                    ],
                )
            # If the old ticket_id leaked into SYSTEM FACT, simulate the exact bug!
            return AIMessage(content="未能识别为新订单建单（旧工单未解绑）")

        return AIMessage(content="请问需要什么帮助？")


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


def test_two_rush_orders_in_same_chat_create_two_tickets_and_ship_resolves_target(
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

    with db_session_factory() as s:
        s.add(TenantRiskPolicy(tenant_id="tenant-demo"))
        s.add_all(
            [
                Order(
                    order_id="ORD-U02-03",
                    tenant_id="tenant-demo",
                    owner_user_id="user-002",
                    order_status=OrderStatus.UNSHIPPED.value,
                    paid_amount=Decimal("520.00"),
                    shipping_address={"recipient_name": "林婉清", "city": "北京市", "detail": "12号"},
                    logistics_info={"carrier": "SF", "tracking_no": "SF100203", "events": []},
                    items=[{"name": "智能意式半自动咖啡机", "quantity": 1, "unit_price": "520.00"}],
                ),
                Order(
                    order_id="ORD-U02-01",
                    tenant_id="tenant-demo",
                    owner_user_id="user-002",
                    order_status=OrderStatus.UNSHIPPED.value,
                    paid_amount=Decimal("45.00"),
                    shipping_address={"recipient_name": "林婉清", "city": "北京市", "detail": "12号"},
                    logistics_info={"carrier": "JD", "tracking_no": "JD100201", "events": []},
                    items=[{"name": "玻尿酸补水保湿面膜礼盒", "quantity": 1, "unit_price": "45.00"}],
                ),
            ]
        )
        s.commit()

    llm = FocusAwareScriptedLLM()
    app = create_app(llm=llm, checkpointer=pg_checkpointer, session_factory=db_session_factory)
    client = TestClient(app)

    u_headers = {
        "Authorization": f"Bearer {sign_user_token(UserAuthContext(tenant_id='tenant-demo', user_id='user-002', session_id='s-u2'), secret=TEST_SECRET)}"
    }
    op_headers = {
        "Authorization": f"Bearer {sign_operator_token(OperatorAuthContext(tenant_id='tenant-demo', operator_id='admin-001', role='SUPERVISOR'), secret=TEST_SECRET)}"
    }

    sess = client.post("/api/v1/chat/sessions", headers=u_headers, json={})
    assert sess.status_code == 200
    thread_id = sess.json()["thread_id"]

    # Turn 1: Rush coffee machine -> creates Ticket 1 for ORD-U02-03.
    r1 = client.post(
        "/api/v1/chat/messages",
        headers=u_headers,
        json={"thread_id": thread_id, "message": "帮我催咖啡机发货"},
    )
    assert r1.status_code == 200
    tkt_coffee = r1.json()["ticket_id"]
    assert tkt_coffee is not None

    # Turn 2: Query face mask order detail -> MUST decouple active ticket from coffee machine!
    r2 = client.post(
        "/api/v1/chat/messages",
        headers=u_headers,
        json={"thread_id": thread_id, "message": "查看我的面膜订单详情"},
    )
    assert r2.status_code == 200

    # Turn 3: "催发货，越快越好" -> MUST create a SECOND independent ticket for ORD-U02-01!
    r3 = client.post(
        "/api/v1/chat/messages",
        headers=u_headers,
        json={"thread_id": thread_id, "message": "催发货，越快越好"},
    )
    assert r3.status_code == 200
    tkt_mask = r3.json()["ticket_id"]
    assert tkt_mask is not None
    assert tkt_mask != tkt_coffee

    # Backend operator ticket list MUST show BOTH tickets!
    op_tkts = client.get("/api/v1/operator/tickets", headers=op_headers)
    assert op_tkts.status_code == 200
    op_order_ids = {t["order_id"] for t in op_tkts.json()["items"]}
    assert op_order_ids == {"ORD-U02-03", "ORD-U02-01"}

    # Chat session history endpoint MUST return BOTH tickets in session_tickets!
    hist = client.get(f"/api/v1/chat/sessions/{thread_id}/messages", headers=u_headers)
    assert hist.status_code == 200
    sess_tkt_ids = {t["ticket_id"] for t in hist.json()["session_tickets"]}
    assert sess_tkt_ids == {tkt_coffee, tkt_mask}

    # Admin simulates shipping ORD-U02-01 (mask) -> auto-resolves ONLY tkt_mask to RESOLVED!
    sim = client.post(
        "/api/v1/dev/orders/ORD-U02-01/simulate",
        headers=op_headers,
        json={"action": "SHIP", "carrier": "京东物流", "tracking_no": "JD9999"},
    )
    assert sim.status_code == 200
    assert tkt_mask in sim.json()["resolved_ticket_ids"]

    with db_session_factory() as verify_db:
        m = verify_db.get(Ticket, tkt_mask)
        c = verify_db.get(Ticket, tkt_coffee)
        assert m is not None and m.status == TicketStatus.RESOLVED.value
        assert c is not None and c.status == TicketStatus.IN_PROGRESS.value
        assert len(list(verify_db.scalars(select(Ticket)).all())) == 2


def test_search_my_orders_unique_match_also_decouples_ticket_focus(
    db_session: Session,
    db_session_factory: sessionmaker[Session],
    pg_checkpointer: PostgresSaver,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _ = db_session
    monkeypatch.setenv("AUTH_SIGNING_SECRET", TEST_SECRET)
    monkeypatch.delenv("LLM_API_KEY", raising=False)
    monkeypatch.delenv("DASHSCOPE_API_KEY", raising=False)
    get_settings.cache_clear()

    with db_session_factory() as s:
        s.add(TenantRiskPolicy(tenant_id="tenant-demo"))
        s.add_all(
            [
                Order(
                    order_id="ORD-U02-03",
                    tenant_id="tenant-demo",
                    owner_user_id="user-002",
                    order_status=OrderStatus.UNSHIPPED.value,
                    paid_amount=Decimal("520.00"),
                    shipping_address={"recipient_name": "林婉清", "city": "北京市", "detail": "12号"},
                    logistics_info={"carrier": "SF", "tracking_no": "SF100203", "events": []},
                    items=[{"name": "智能意式半自动咖啡机", "quantity": 1, "unit_price": "520.00"}],
                ),
                Order(
                    order_id="ORD-U02-01",
                    tenant_id="tenant-demo",
                    owner_user_id="user-002",
                    order_status=OrderStatus.UNSHIPPED.value,
                    paid_amount=Decimal("45.00"),
                    shipping_address={"recipient_name": "林婉清", "city": "北京市", "detail": "12号"},
                    logistics_info={"carrier": "JD", "tracking_no": "JD100201", "events": []},
                    items=[{"name": "玻尿酸补水保湿面膜礼盒", "quantity": 1, "unit_price": "45.00"}],
                ),
            ]
        )
        s.commit()

    llm = FocusAwareScriptedLLM()
    app = create_app(llm=llm, checkpointer=pg_checkpointer, session_factory=db_session_factory)
    client = TestClient(app)
    u_headers = {
        "Authorization": f"Bearer {sign_user_token(UserAuthContext(tenant_id='tenant-demo', user_id='user-002', session_id='s-u2b'), secret=TEST_SECRET)}"
    }

    thread_id = client.post("/api/v1/chat/sessions", headers=u_headers, json={}).json()["thread_id"]
    t1 = client.post(
        "/api/v1/chat/messages",
        headers=u_headers,
        json={"thread_id": thread_id, "message": "帮我催咖啡机发货"},
    ).json()["ticket_id"]

    # Product-keyword search (match_count == 1) switches focus to ORD-U02-01 & decouples t1!
    r2 = client.post(
        "/api/v1/chat/messages",
        headers=u_headers,
        json={"thread_id": thread_id, "message": "关键词搜一下我的面膜"},
    )
    assert r2.status_code == 200
    assert r2.json()["focused_order_id"] == "ORD-U02-01"
    assert r2.json()["ticket_id"] is None

    r3 = client.post(
        "/api/v1/chat/messages",
        headers=u_headers,
        json={"thread_id": thread_id, "message": "催发货，越快越好"},
    )
    assert r3.status_code == 200
    t2 = r3.json()["ticket_id"]
    assert t2 is not None and t2 != t1
    assert {t["ticket_id"] for t in r3.json()["session_tickets"]} == {t1, t2}
