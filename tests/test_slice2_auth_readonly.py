"""Slice 2 black-box TDD tests: server-side auth injection, anti-enumeration, and L0 tools."""

from __future__ import annotations

import json
from decimal import Decimal
from typing import Any

import pytest
from langchain_core.runnables import RunnableConfig
from sqlalchemy import select
from sqlalchemy.orm import Session

from support_agent.auth import (
    AuthError,
    OperatorAuthContext,
    UserAuthContext,
    sign_operator_token,
    sign_user_token,
    verify_operator_token,
    verify_user_token,
)
from support_agent.models import (
    ActionType,
    AuditLog,
    DecisionResult,
    Order,
    OrderStatus,
    TenantRiskPolicy,
    Ticket,
    TicketStatus,
)
from support_agent.tools import (
    READONLY_TOOLS,
    get_after_sales_policy,
    get_logistics_tracking,
    get_order_detail,
    get_ticket_detail,
    list_my_tickets,
)

FORBIDDEN_LLM_SCHEMA_KEYS = {
    "tenant_id",
    "user_id",
    "role",
    "approver_id",
    "operator_id",
    "idempotency_key",
    "risk_level",
}


def _config(db: Session, auth_ctx: UserAuthContext) -> RunnableConfig:
    return {"configurable": {"db": db, "auth_ctx": auth_ctx}}


def _seed_two_users_data(db: Session) -> None:
    db.add_all(
        [
            TenantRiskPolicy(
                tenant_id="tenant-a",
                l1_refund_amount_limit=Decimal("50.00"),
                l1_refund_count_30d_limit=2,
            ),
            TenantRiskPolicy(
                tenant_id="tenant-b",
                l1_refund_amount_limit=Decimal("30.00"),
                l1_refund_count_30d_limit=1,
            ),
        ]
    )
    db.add_all(
        [
            Order(
                order_id="ORD-A1",
                tenant_id="tenant-a",
                owner_user_id="user-1",
                order_status=OrderStatus.SHIPPED.value,
                paid_amount=Decimal("120.00"),
                shipping_address={"city": "Beijing", "detail": "No.1"},
                logistics_info={
                    "carrier": "SF",
                    "tracking_no": "SF123456",
                    "expedited": False,
                    "events": [{"time": "2026-12-15T10:00:00Z", "desc": "Picked up"}],
                },
            ),
            Order(
                order_id="ORD-A2",
                tenant_id="tenant-a",
                owner_user_id="user-2",
                order_status=OrderStatus.SHIPPED.value,
                paid_amount=Decimal("200.00"),
                shipping_address={"city": "Shanghai", "detail": "Secret Addr"},
                logistics_info={"carrier": "JD", "tracking_no": "JD999", "events": []},
            ),
            Order(
                order_id="ORD-B1",
                tenant_id="tenant-b",
                owner_user_id="user-1",
                order_status=OrderStatus.UNSHIPPED.value,
                paid_amount=Decimal("88.00"),
                shipping_address={"city": "Shenzhen", "detail": "Tenant B Addr"},
                logistics_info={"carrier": "YTO", "tracking_no": "YTO111", "events": []},
            ),
        ]
    )
    db.flush()
    db.add_all(
        [
            Ticket(
                ticket_id="TKT-A1",
                tenant_id="tenant-a",
                owner_user_id="user-1",
                order_id="ORD-A1",
                thread_id="thread-a1",
                action_type=ActionType.EXPEDITE_LOGISTICS.value,
                status=TicketStatus.IN_PROGRESS.value,
                summary="Expedite shipping",
            ),
            Ticket(
                ticket_id="TKT-A2",
                tenant_id="tenant-a",
                owner_user_id="user-2",
                order_id="ORD-A2",
                thread_id="thread-a2",
                action_type=ActionType.REFUND.value,
                status=TicketStatus.OPEN.value,
                summary="Other user's ticket",
            ),
        ]
    )
    db.commit()


def test_readonly_tool_schemas_never_expose_auth_parameters_inv01() -> None:
    for t in READONLY_TOOLS:
        schema = t.args_schema.model_json_schema() if hasattr(t.args_schema, "model_json_schema") else {}
        props = set(schema.get("properties", {}).keys())
        leaked = props & FORBIDDEN_LLM_SCHEMA_KEYS
        assert not leaked, f"Tool {t.name} leaked forbidden LLM parameters: {leaked}"


def test_token_signing_and_verification_isolation() -> None:
    secret = "unit-test-ephemeral-signing-key-32bytes"
    user_ctx = UserAuthContext(tenant_id="tenant-a", user_id="user-1", session_id="sess-1")
    op_ctx = OperatorAuthContext(tenant_id="tenant-a", operator_id="op-1", role="APPROVER")

    user_token = sign_user_token(user_ctx, secret=secret)
    op_token = sign_operator_token(op_ctx, secret=secret)

    assert verify_user_token(user_token, secret=secret) == user_ctx
    assert verify_operator_token(op_token, secret=secret) == op_ctx

    # Cross-channel token confusion must be rejected.
    with pytest.raises(AuthError):
        verify_operator_token(user_token, secret=secret)
    with pytest.raises(AuthError):
        verify_user_token(op_token, secret=secret)
    # Tampered signature must be rejected.
    with pytest.raises(AuthError):
        verify_user_token(user_token + "tamper", secret=secret)


def test_owner_can_query_own_order_logistics_tickets_and_policy(db_session: Session) -> None:
    _seed_two_users_data(db_session)
    ctx = UserAuthContext(tenant_id="tenant-a", user_id="user-1", session_id="sess-1")
    cfg = _config(db_session, ctx)

    order_res: dict[str, Any] = get_order_detail.invoke({"order_id": "ORD-A1"}, config=cfg)
    assert order_res["ok"] is True
    assert order_res["data"]["order_id"] == "ORD-A1"
    assert Decimal(str(order_res["data"]["paid_amount"])) == Decimal("120.00")

    log_res: dict[str, Any] = get_logistics_tracking.invoke({"order_id": "ORD-A1"}, config=cfg)
    assert log_res["ok"] is True
    assert log_res["data"]["carrier"] == "SF"
    assert len(log_res["data"]["events"]) == 1

    tkt_res: dict[str, Any] = get_ticket_detail.invoke({"ticket_id": "TKT-A1"}, config=cfg)
    assert tkt_res["ok"] is True
    assert tkt_res["data"]["ticket_id"] == "TKT-A1"

    list_res: dict[str, Any] = list_my_tickets.invoke({}, config=cfg)
    assert list_res["ok"] is True
    assert [item["ticket_id"] for item in list_res["data"]] == ["TKT-A1"]

    policy_res: dict[str, Any] = get_after_sales_policy.invoke({"topic": "refund"}, config=cfg)
    assert policy_res["ok"] is True
    assert Decimal(str(policy_res["data"]["l1_refund_amount_limit"])) == Decimal("50.00")


def test_anti_enumeration_byte_identical_for_nonexistent_other_user_and_other_tenant_inv09(
    db_session: Session,
) -> None:
    _seed_two_users_data(db_session)
    ctx = UserAuthContext(tenant_id="tenant-a", user_id="user-1", session_id="sess-1")
    cfg = _config(db_session, ctx)

    res_missing = get_order_detail.invoke({"order_id": "ORD-NO-SUCH"}, config=cfg)
    res_other_user = get_order_detail.invoke({"order_id": "ORD-A2"}, config=cfg)
    res_other_tenant = get_order_detail.invoke({"order_id": "ORD-B1"}, config=cfg)

    bytes_missing = json.dumps(res_missing, sort_keys=True, ensure_ascii=False)
    bytes_other_user = json.dumps(res_other_user, sort_keys=True, ensure_ascii=False)
    bytes_other_tenant = json.dumps(res_other_tenant, sort_keys=True, ensure_ascii=False)

    assert res_missing["ok"] is False
    assert res_missing["error_code"] == "RESOURCE_NOT_FOUND"
    assert res_missing["data"] is None
    assert bytes_missing == bytes_other_user == bytes_other_tenant

    # Same anti-enumeration rule for logistics and tickets.
    tkt_missing = get_ticket_detail.invoke({"ticket_id": "TKT-NONE"}, config=cfg)
    tkt_other = get_ticket_detail.invoke({"ticket_id": "TKT-A2"}, config=cfg)
    assert json.dumps(tkt_missing, sort_keys=True) == json.dumps(tkt_other, sort_keys=True)

    # Unauthorized cross-user / cross-tenant attempts must write sanitized security audit logs.
    audits = list(
        db_session.scalars(
            select(AuditLog).where(AuditLog.decision_result == DecisionResult.DENIED.value)
        ).all()
    )
    assert len(audits) >= 3
    for a in audits:
        assert "Secret Addr" not in a.reason
        assert "Tenant B Addr" not in a.reason
        assert "200.00" not in a.reason
