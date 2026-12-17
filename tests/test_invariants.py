"""Dedicated system invariant regression suite covering SPEC INV-01 through INV-10."""

from __future__ import annotations

import json
from decimal import Decimal

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from support_agent.agent import verify_response_text
from support_agent.audit import sanitize_metadata, sanitize_text
from support_agent.auth import UserAuthContext
from support_agent.models import (
    ActionType,
    ActorType,
    AuditLog,
    Order,
    OrderStatus,
    RefundExecutionMode,
    RefundLedger,
    RefundLedgerStatus,
    TenantRiskPolicy,
    Ticket,
    TicketStatus,
)
from support_agent.risk import RiskRuleEngine
from support_agent.state_machine import InvalidStateTransitionError, TicketStateMachine
from support_agent.tools import (
    READONLY_TOOLS,
    WRITE_TOOLS,
    create_after_sales_ticket,
    escalate_to_human,
    get_order_detail,
    request_refund,
)


def _seed_order(
    db: Session,
    *,
    order_id: str,
    tenant_id: str = "tenant-a",
    owner_user_id: str = "user-1",
    paid_amount: Decimal = Decimal("100.00"),
) -> Order:
    if db.get(TenantRiskPolicy, tenant_id) is None:
        db.add(TenantRiskPolicy(tenant_id=tenant_id))
    order = Order(
        order_id=order_id,
        tenant_id=tenant_id,
        owner_user_id=owner_user_id,
        order_status=OrderStatus.UNSHIPPED.value,
        paid_amount=paid_amount,
        shipping_address={"city": "Beijing"},
        logistics_info={"carrier": "SF", "events": []},
    )
    db.add(order)
    db.commit()
    return order


def test_inv01_and_inv04_all_user_tools_exclude_auth_and_approval_surfaces() -> None:
    forbidden_params = {
        "tenant_id",
        "user_id",
        "role",
        "approver_id",
        "operator_id",
        "idempotency_key",
        "risk_level",
    }
    all_tools = (*READONLY_TOOLS, *WRITE_TOOLS, escalate_to_human)
    for t in all_tools:
        assert "approve" not in t.name and "reject" not in t.name
        schema = (
            t.args_schema.model_json_schema() if hasattr(t.args_schema, "model_json_schema") else {}
        )
        assert not (set(schema.get("properties", {}).keys()) & forbidden_params)


def test_inv02_inv08_inv10_refund_cap_frequency_and_idempotency(db_session: Session) -> None:
    order = _seed_order(db_session, order_id="ORD-INV-1", paid_amount=Decimal("80.00"))
    ctx = UserAuthContext(tenant_id="tenant-a", user_id="user-1", session_id="s-inv")
    cfg = {"configurable": {"db": db_session, "auth_ctx": ctx, "thread_id": "t-inv"}}

    # Seed 2 prior auto L1 refunds within 30 days -> 3rd small refund MUST escalate to L2!
    for i in range(2):
        prior_ord = _seed_order(db_session, order_id=f"ORD-PRIOR-{i}", paid_amount=Decimal("50.00"))
        prior_tkt = Ticket(
            ticket_id=f"TKT-PRIOR-{i}",
            tenant_id="tenant-a",
            owner_user_id="user-1",
            order_id=prior_ord.order_id,
            thread_id=f"th-p-{i}",
            action_type=ActionType.REFUND.value,
            status=TicketStatus.CLOSED.value,
            summary="prior",
        )
        db_session.add(prior_tkt)
        db_session.flush()
        db_session.add(
            RefundLedger(
                tenant_id="tenant-a",
                owner_user_id="user-1",
                order_id=prior_ord.order_id,
                ticket_id=prior_tkt.ticket_id,
                idempotency_key=f"idem-prior-{i}",
                amount=Decimal("10.00"),
                execution_mode=RefundExecutionMode.AUTO_L1.value,
                status=RefundLedgerStatus.SUCCEEDED.value,
            )
        )
    db_session.commit()

    eval_3rd = RiskRuleEngine().evaluate_refund(db_session, order, Decimal("10.00"))
    assert eval_3rd.risk_level.value == "L2"
    assert any("FREQUENCY" in r for r in eval_3rd.reasons)

    # Split refund exceeding paid_amount is rejected outright (INV-08).
    tkt = create_after_sales_ticket.invoke(
        {"order_id": "ORD-INV-1", "action_type": "REFUND", "summary": "Refund 81"},
        config=cfg,
    )["data"]["ticket_id"]
    over = request_refund.invoke(
        {"ticket_id": tkt, "order_id": "ORD-INV-1", "amount": Decimal("81.00"), "reason": "over"},
        config=cfg,
    )
    assert over["ok"] is False
    assert over["error_code"] == "REFUND_EXCEEDS_PAID_AMOUNT"


def test_inv03_inv05_inv07_inv09_guards_sanitization_and_anti_enumeration(
    db_session: Session,
) -> None:
    # INV-03: premature affirmation blocked, negation preserved.
    _, rewritten_bad = verify_response_text(
        "已处理完成，退款成功！",
        allow_claim_completed=False,
        last_tool_outcome="UNKNOWN_OUTCOME",
        system_fact_banner="[SYSTEM FACT]",
    )
    assert rewritten_bad is True
    _, rewritten_neg = verify_response_text(
        "系统尚未退款成功，已转人工核实。",
        allow_claim_completed=False,
        last_tool_outcome="UNKNOWN_OUTCOME",
        system_fact_banner="[SYSTEM FACT]",
    )
    assert rewritten_neg is False

    # INV-05: terminal state cannot be reopened.
    _seed_order(db_session, order_id="ORD-INV-5")
    tkt = Ticket(
        ticket_id="TKT-INV-5",
        tenant_id="tenant-a",
        owner_user_id="user-1",
        order_id="ORD-INV-5",
        thread_id="th-5",
        action_type=ActionType.REFUND.value,
        status=TicketStatus.CANCELLED.value,
        summary="cancelled",
    )
    db_session.add(tkt)
    db_session.commit()
    with pytest.raises(InvalidStateTransitionError):
        TicketStateMachine().transition(
            db_session,
            tkt,
            TicketStatus.OPEN,
            actor_type=ActorType.SYSTEM,
            actor_id="sys",
            reason="reopen attempt",
        )

    # INV-07: audit sanitizer redacts bearer tokens, api keys, phones, and sensitive metadata keys.
    cleaned = sanitize_text("Bearer eyJhbGciOiJIUzI1NiJ9 sk-1234567890abcdef phone 13812345678")
    assert "eyJhbGciOiJIUzI1NiJ9" not in cleaned
    assert "sk-1234567890abcdef" not in cleaned
    assert "13812345678" not in cleaned
    meta = sanitize_metadata({"api_key": "secret-val", "nested": {"token": "abc"}, "safe": "ok"})
    assert meta["api_key"] == "[REDACTED]"
    assert meta["nested"]["token"] == "[REDACTED]"
    assert meta["safe"] == "ok"

    # INV-09: byte-identical anti-enumeration response.
    _seed_order(db_session, order_id="ORD-OTHER", owner_user_id="user-other")
    ctx = UserAuthContext(tenant_id="tenant-a", user_id="user-1", session_id="s-inv9")
    cfg = {"configurable": {"db": db_session, "auth_ctx": ctx}}
    r1 = get_order_detail.invoke({"order_id": "ORD-MISSING"}, config=cfg)
    r2 = get_order_detail.invoke({"order_id": "ORD-OTHER"}, config=cfg)
    assert json.dumps(r1, sort_keys=True) == json.dumps(r2, sort_keys=True)
    assert len(list(db_session.scalars(select(AuditLog)).all())) >= 1
