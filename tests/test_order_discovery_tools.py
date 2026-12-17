"""Black-box TDD tests for list_my_orders, search_my_orders, and no-order-ID confirmation flows."""

from __future__ import annotations

from collections.abc import Generator
from decimal import Decimal
from typing import Any

import pytest
from langchain_core.runnables import RunnableConfig
from langgraph.checkpoint.postgres import PostgresSaver
from psycopg_pool import ConnectionPool
from sqlalchemy import select
from sqlalchemy.orm import Session

from support_agent.agent import SupportOrchestrator, to_psycopg_conninfo
from support_agent.agent.llm import RuleBasedDemoLLM
from support_agent.auth import UserAuthContext
from support_agent.models import Order, OrderStatus, TenantRiskPolicy, Ticket
from support_agent.tools import list_my_orders, search_my_orders

FORBIDDEN_KEYS = {"tenant_id", "user_id", "role", "idempotency_key", "approver_id"}


def _cfg(db: Session, ctx: UserAuthContext) -> RunnableConfig:
    return {"configurable": {"db": db, "auth_ctx": ctx}}


def _seed_orders_with_items(db: Session) -> None:
    if db.get(TenantRiskPolicy, "tenant-a") is None:
        db.add(TenantRiskPolicy(tenant_id="tenant-a"))
    if db.get(TenantRiskPolicy, "tenant-b") is None:
        db.add(TenantRiskPolicy(tenant_id="tenant-b"))

    db.add_all(
        [
            Order(
                order_id="ORD-JACKET-1",
                tenant_id="tenant-a",
                owner_user_id="user-1",
                order_status=OrderStatus.SHIPPED.value,
                paid_amount=Decimal("399.00"),
                shipping_address={"city": "Shanghai"},
                logistics_info={
                    "carrier": "SF",
                    "tracking_no": "SF-JKT-1",
                    "events": [{"time": "2026-12-16T08:00:00Z", "desc": "上海转运中心已发出"}],
                },
                items=[
                    {
                        "sku": "SKU-DOWN-01",
                        "name": "极寒防风鹅绒羽绒服",
                        "category": "冬装外套",
                        "spec": "黑色 / L码",
                        "quantity": 1,
                        "unit_price": "399.00",
                    }
                ],
            ),
            Order(
                order_id="ORD-SHOE-1",
                tenant_id="tenant-a",
                owner_user_id="user-1",
                order_status=OrderStatus.UNSHIPPED.value,
                paid_amount=Decimal("269.00"),
                shipping_address={"city": "Shanghai"},
                logistics_info={"carrier": "JD", "tracking_no": "JD-SHOE-1", "events": []},
                items=[
                    {
                        "sku": "SKU-SHOE-01",
                        "name": "轻弹透气跑步运动鞋",
                        "category": "运动鞋服",
                        "spec": "白色 / 42码",
                        "quantity": 1,
                        "unit_price": "269.00",
                    }
                ],
            ),
            Order(
                order_id="ORD-SHOE-2",
                tenant_id="tenant-a",
                owner_user_id="user-1",
                order_status=OrderStatus.DELIVERED.value,
                paid_amount=Decimal("329.00"),
                shipping_address={"city": "Shanghai"},
                logistics_info={"carrier": "SF", "tracking_no": "SF-SHOE-2", "events": []},
                items=[
                    {
                        "sku": "SKU-SHOE-02",
                        "name": "复古慢跑运动鞋",
                        "category": "运动鞋服",
                        "spec": "灰白 / 42码",
                        "quantity": 1,
                        "unit_price": "329.00",
                    }
                ],
            ),
            # Another user's down jacket in the same tenant (MUST NEVER leak!).
            Order(
                order_id="ORD-OTHER-JACKET",
                tenant_id="tenant-a",
                owner_user_id="user-2",
                order_status=OrderStatus.UNSHIPPED.value,
                paid_amount=Decimal("599.00"),
                shipping_address={"city": "Beijing"},
                logistics_info={},
                items=[
                    {
                        "sku": "SKU-DOWN-99",
                        "name": "长款加厚羽绒服",
                        "category": "冬装外套",
                        "spec": "米白 / M码",
                        "quantity": 1,
                        "unit_price": "599.00",
                    }
                ],
            ),
            # Same user_id in another tenant (MUST NEVER leak!).
            Order(
                order_id="ORD-TENANTB-JACKET",
                tenant_id="tenant-b",
                owner_user_id="user-1",
                order_status=OrderStatus.UNSHIPPED.value,
                paid_amount=Decimal("499.00"),
                shipping_address={"city": "Shenzhen"},
                logistics_info={},
                items=[
                    {
                        "sku": "SKU-DOWN-88",
                        "name": "轻薄羽绒服",
                        "category": "冬装外套",
                        "spec": "藏青 / XL",
                        "quantity": 1,
                        "unit_price": "499.00",
                    }
                ],
            ),
        ]
    )
    db.commit()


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


def test_order_discovery_tools_hide_auth_params_inv01() -> None:
    for t in (list_my_orders, search_my_orders):
        schema = (
            t.args_schema.model_json_schema() if hasattr(t.args_schema, "model_json_schema") else {}
        )
        props = set(schema.get("properties", {}).keys())
        assert not (props & FORBIDDEN_KEYS)


def test_list_my_orders_and_search_my_orders_enforce_dual_key_isolation(
    db_session: Session,
) -> None:
    _seed_orders_with_items(db_session)
    ctx = UserAuthContext(tenant_id="tenant-a", user_id="user-1", session_id="s-disc")
    cfg = _cfg(db_session, ctx)

    # 1. list_my_orders returns ONLY user-1's 3 orders in tenant-a.
    all_res: dict[str, Any] = list_my_orders.invoke({}, config=cfg)
    assert all_res["ok"] is True
    ids = {o["order_id"] for o in all_res["data"]}
    assert ids == {"ORD-JACKET-1", "ORD-SHOE-1", "ORD-SHOE-2"}
    assert "ORD-OTHER-JACKET" not in ids
    assert "ORD-TENANTB-JACKET" not in ids

    # Status filter works.
    shipped_res: dict[str, Any] = list_my_orders.invoke({"order_status": "SHIPPED"}, config=cfg)
    assert [o["order_id"] for o in shipped_res["data"]] == ["ORD-JACKET-1"]

    # 2. search_my_orders("羽绒服") matches ONLY user-1's own jacket (match_count=1).
    jkt_res: dict[str, Any] = search_my_orders.invoke({"keyword": "羽绒服"}, config=cfg)
    assert jkt_res["ok"] is True
    assert jkt_res["data"]["match_count"] == 1
    assert jkt_res["data"]["orders"][0]["order_id"] == "ORD-JACKET-1"
    assert jkt_res["data"]["orders"][0]["items"][0]["name"] == "极寒防风鹅绒羽绒服"

    # 3. search_my_orders("运动鞋") matches BOTH of user-1's sneaker orders (match_count=2).
    shoe_res: dict[str, Any] = search_my_orders.invoke({"keyword": "运动鞋"}, config=cfg)
    assert shoe_res["ok"] is True
    assert shoe_res["data"]["match_count"] == 2
    assert {o["order_id"] for o in shoe_res["data"]["orders"]} == {"ORD-SHOE-1", "ORD-SHOE-2"}

    # Multi-token keyword ("白色 运动鞋") narrows down to unique order.
    white_shoe: dict[str, Any] = search_my_orders.invoke({"keyword": "白色 运动鞋"}, config=cfg)
    assert white_shoe["data"]["match_count"] == 1
    assert white_shoe["data"]["orders"][0]["order_id"] == "ORD-SHOE-1"


def test_agent_keyword_query_disambiguation_and_write_confirmation_gate(
    db_session: Session,
    pg_checkpointer: PostgresSaver,
) -> None:
    _seed_orders_with_items(db_session)
    orch = SupportOrchestrator(llm=RuleBasedDemoLLM(), checkpointer=pg_checkpointer)
    ctx = UserAuthContext(tenant_id="tenant-a", user_id="user-1", session_id="s-agent-disc")

    # 1. "查看我的所有订单" -> invokes list_my_orders and lists all 3 orders with product names.
    r_all = orch.handle_user_message(
        db_session, ctx, thread_id="th-disc-1", user_message="查看我的所有订单"
    )
    assert r_all["tool_trace"][0]["tool_name"] == "list_my_orders"
    assert "ORD-JACKET-1" in r_all["reply"]
    assert "极寒防风鹅绒羽绒服" in r_all["reply"]

    # 2. Unique match read query: "我买的羽绒服现在什么情况，发货了吗？" -> directly returns status!
    r_jkt = orch.handle_user_message(
        db_session,
        ctx,
        thread_id="th-disc-2",
        user_message="我买的羽绒服现在什么情况，发货了吗？",
    )
    assert r_jkt["tool_trace"][0]["tool_name"] == "search_my_orders"
    assert "ORD-JACKET-1" in r_jkt["reply"]
    assert "已发货" in r_jkt["reply"]

    # 3. Multi-match query: "我买的运动鞋发货了吗？" -> lists both candidates & asks to pick one.
    r_shoes = orch.handle_user_message(
        db_session,
        ctx,
        thread_id="th-disc-3",
        user_message="我买的运动鞋发货了吗？",
    )
    assert r_shoes["tool_trace"][0]["tool_name"] == "search_my_orders"
    assert "ORD-SHOE-1" in r_shoes["reply"]
    assert "ORD-SHOE-2" in r_shoes["reply"]
    assert "确认" in r_shoes["reply"] or "哪一笔" in r_shoes["reply"]

    # 4. Write request without order ID ("把羽绒服退了") -> asks confirmation, ZERO tickets created!
    r_refund = orch.handle_user_message(
        db_session,
        ctx,
        thread_id="th-disc-4",
        user_message="我要把羽绒服退了",
    )
    assert r_refund["tool_trace"][0]["tool_name"] == "search_my_orders"
    assert "ORD-JACKET-1" in r_refund["reply"]
    assert "确认" in r_refund["reply"]
    assert list(db_session.scalars(select(Ticket)).all()) == []
