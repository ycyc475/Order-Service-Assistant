"""Slice P2-2 black-box TDD tests: overview KPI, tickets, orders ledger, policy, audit, dev sim."""

from __future__ import annotations

from collections.abc import Generator
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient
from langgraph.checkpoint.postgres import PostgresSaver
from psycopg_pool import ConnectionPool
from sqlalchemy.orm import Session, sessionmaker

from support_agent.agent import to_psycopg_conninfo
from support_agent.auth import OperatorAuthContext, sign_operator_token
from support_agent.config import get_settings
from support_agent.main import create_app
from support_agent.models import ActionType, Order, OrderStatus, Ticket, TicketStatus

TEST_SECRET = "p2-slice2-test-ephemeral-signing-secret"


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


def test_ops_dashboard_tickets_orders_policy_audit_and_dev_simulate(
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

    # Add a ticket in tenant-demo and another order/ticket in tenant-other to verify isolation.
    with db_session_factory() as s:
        s.add(
            Ticket(
                ticket_id="TKT-OPS-1",
                tenant_id="tenant-demo",
                owner_user_id="user-demo-1",
                order_id="ORD-DEMO-L1",
                thread_id="th-ops-1",
                action_type=ActionType.REFUND.value,
                status=TicketStatus.RESOLVED.value,
                summary="Ops test ticket",
            )
        )
        s.add(
            Order(
                order_id="ORD-OTHER-TENANT",
                tenant_id="tenant-other",
                owner_user_id="u-x",
                order_status=OrderStatus.UNSHIPPED.value,
                paid_amount=Decimal("999.00"),
                shipping_address={},
                logistics_info={},
            )
        )
        s.commit()

    sup_tok = sign_operator_token(
        OperatorAuthContext(tenant_id="tenant-demo", operator_id="op-demo-1", role="SUPERVISOR"),
        secret=TEST_SECRET,
    )
    app_tok = sign_operator_token(
        OperatorAuthContext(tenant_id="tenant-demo", operator_id="op-demo-2", role="APPROVER"),
        secret=TEST_SECRET,
    )
    sup_headers = {"Authorization": f"Bearer {sup_tok}"}
    app_headers = {"Authorization": f"Bearer {app_tok}"}

    # 1. Overview KPI & 8-state distribution.
    ov = client.get("/api/v1/operator/dashboard/overview", headers=sup_headers)
    assert ov.status_code == 200
    ov_data = ov.json()
    assert ov_data["kpis"]["total_tickets"] == 1
    assert ov_data["status_distribution"]["RESOLVED"] == 1
    assert "funds" in ov_data

    # 2. All tickets list & detail drawer.
    tkts = client.get("/api/v1/operator/tickets?q=TKT-OPS-1", headers=sup_headers)
    assert tkts.status_code == 200
    assert len(tkts.json()["items"]) == 1

    detail = client.get("/api/v1/operator/tickets/TKT-OPS-1", headers=sup_headers)
    assert detail.status_code == 200
    assert detail.json()["ticket"]["ticket_id"] == "TKT-OPS-1"

    # 3. Orders ledger strictly isolates tenant-demo (never leaks ORD-OTHER-TENANT).
    orders_res = client.get("/api/v1/operator/orders", headers=sup_headers)
    assert orders_res.status_code == 200
    order_ids = {o["order_id"] for o in orders_res.json()["orders"]}
    assert "ORD-DEMO-L1" in order_ids
    assert "ORD-OTHER-TENANT" not in order_ids

    # 4. Policy update: APPROVER gets 403, SUPERVISOR succeeds and writes audit log.
    pol_payload = {
        "l1_refund_amount_limit": 80.0,
        "l1_refund_count_30d_limit": 3,
        "waiting_user_timeout_hours": 72,
        "approval_timeout_hours": 24,
        "resolved_auto_close_hours": 48,
        "max_stalled_turns": 3,
    }
    assert (
        client.put("/api/v1/operator/policy", headers=app_headers, json=pol_payload).status_code
        == 403
    )
    pol_ok = client.put("/api/v1/operator/policy", headers=sup_headers, json=pol_payload)
    assert pol_ok.status_code == 200
    assert Decimal(str(pol_ok.json()["l1_refund_amount_limit"])) == Decimal("80.00")

    # 5. Global audit search returns the policy update audit record.
    aud = client.get("/api/v1/operator/audit-logs?actor_type=HUMAN_OPERATOR", headers=sup_headers)
    assert aud.status_code == 200
    assert any(item["action_type"] == "UPDATE_TENANT_POLICY" for item in aud.json()["items"])

    # 6. Dev order state simulation mutates order status + increments version + audits.
    sim = client.post(
        "/api/v1/dev/orders/ORD-DEMO-L2/simulate",
        headers=sup_headers,
        json={"action": "SHIP"},
    )
    assert sim.status_code == 200
    assert sim.json()["order_status"] == OrderStatus.SHIPPED.value
    assert sim.json()["version"] == 2

    # 7. React SPA routes return index.html (200), while unknown /api/* still returns 404.
    assert client.get("/admin/overview").status_code == 200
    assert client.get("/chat/login").status_code == 200
    assert client.get("/api/v1/does-not-exist").status_code == 404
