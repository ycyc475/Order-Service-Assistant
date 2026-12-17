"""Slice 3 black-box TDD tests: write tools, cross-turn idempotency, risk grading, and audits."""

from __future__ import annotations

from decimal import Decimal
from typing import Any

from langchain_core.runnables import RunnableConfig
from sqlalchemy import select
from sqlalchemy.orm import Session

from support_agent.auth import UserAuthContext
from support_agent.downstream import DeterministicDownstreamAdapter
from support_agent.idempotency import (
    DownstreamBusinessError,
    DownstreamTransientError,
    DownstreamUnknownOutcomeError,
    IdempotentWriteExecutor,
    ReconcileResult,
    canonical_payload_hash,
    derive_action_idempotency_key,
    derive_message_idempotency_key,
)
from support_agent.models import (
    ApprovalRequest,
    ApprovalStatus,
    AuditLog,
    Order,
    OrderStatus,
    RefundLedger,
    TenantRiskPolicy,
    Ticket,
    TicketMessage,
    TicketStatus,
)
from support_agent.tools import (
    WRITE_TOOLS,
    append_ticket_message,
    cancel_ticket_by_user,
    confirm_ticket_resolution,
    create_after_sales_ticket,
    expedite_logistics,
    modify_shipping_address,
    request_refund,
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


def _cfg(
    db: Session,
    auth_ctx: UserAuthContext,
    *,
    thread_id: str = "thread-1",
    message_seq: str = "msg-1",
    downstream: DeterministicDownstreamAdapter | None = None,
) -> RunnableConfig:
    return {
        "configurable": {
            "db": db,
            "auth_ctx": auth_ctx,
            "thread_id": thread_id,
            "message_seq": message_seq,
            "downstream": downstream or DeterministicDownstreamAdapter(),
        }
    }


def _seed_order(
    db: Session,
    *,
    order_id: str = "ORD-1",
    tenant_id: str = "tenant-a",
    owner_user_id: str = "user-1",
    status: OrderStatus = OrderStatus.UNSHIPPED,
    paid_amount: Decimal = Decimal("100.00"),
    risk_flagged: bool = False,
) -> Order:
    if db.get(TenantRiskPolicy, tenant_id) is None:
        db.add(TenantRiskPolicy(tenant_id=tenant_id))
    order = Order(
        order_id=order_id,
        tenant_id=tenant_id,
        owner_user_id=owner_user_id,
        order_status=status.value,
        paid_amount=paid_amount,
        risk_flagged=risk_flagged,
        risk_flag_reason="Manual risk hold" if risk_flagged else None,
        shipping_address={"city": "Shanghai", "detail": "Old Rd 1"},
        logistics_info={"carrier": "SF", "tracking_no": "SF001", "expedited": False, "events": []},
    )
    db.add(order)
    db.commit()
    return order


def test_write_tool_schemas_hide_injected_security_and_idempotency_fields() -> None:
    for t in WRITE_TOOLS:
        schema = (
            t.args_schema.model_json_schema() if hasattr(t.args_schema, "model_json_schema") else {}
        )
        props = set(schema.get("properties", {}).keys())
        leaked = props & FORBIDDEN_LLM_SCHEMA_KEYS
        assert not leaked, f"Write tool {t.name} leaked forbidden keys: {leaked}"


def test_cross_turn_action_idempotency_key_ignores_turn_and_normalizes_decimal() -> None:
    key1 = derive_action_idempotency_key(
        "tenant-a",
        "TKT-1",
        "REFUND",
        {"order_id": "ORD-1", "amount": Decimal("50.0"), "reason": " damaged "},
    )
    key2 = derive_action_idempotency_key(
        "tenant-a",
        "TKT-1",
        "REFUND",
        {"reason": "damaged", "amount": Decimal("50.00"), "order_id": "ORD-1"},
    )
    assert key1 == key2

    # Message idempotency keys differ per message_seq so repeated user texts are preserved.
    m1 = derive_message_idempotency_key("tenant-a", "TKT-1", "seq-1")
    m2 = derive_message_idempotency_key("tenant-a", "TKT-1", "seq-2")
    assert m1 != m2


def test_l1_refund_executes_and_replays_idempotently_across_turns(db_session: Session) -> None:
    _seed_order(db_session, order_id="ORD-1", paid_amount=Decimal("100.00"))
    ctx = UserAuthContext(tenant_id="tenant-a", user_id="user-1", session_id="s1")
    adapter = DeterministicDownstreamAdapter()
    cfg = _cfg(db_session, ctx, downstream=adapter)

    created = create_after_sales_ticket.invoke(
        {"order_id": "ORD-1", "action_type": "REFUND", "summary": "Refund 30"},
        config=cfg,
    )
    assert created["ok"] is True
    ticket_id = created["data"]["ticket_id"]

    # Same order + same action_type reuses existing active ticket (REQ-RES-06).
    reused = create_after_sales_ticket.invoke(
        {"order_id": "ORD-1", "action_type": "REFUND", "summary": "Refund 30 again"},
        config=cfg,
    )
    assert reused["ok"] is True
    assert reused["data"]["ticket_id"] == ticket_id
    assert reused["data"]["reused_existing"] is True

    # Turn 1: execute L1 refund.
    res1 = request_refund.invoke(
        {"ticket_id": ticket_id, "order_id": "ORD-1", "amount": Decimal("30.00"), "reason": "slow"},
        config=cfg,
    )
    assert res1["ok"] is True
    assert res1["data"]["risk_level"] == "L1"
    assert res1["data"]["execution_status"] == "SUCCEEDED"

    # Turn 2: cross-turn repeat call with equivalent payload must replay without double refund.
    res2 = request_refund.invoke(
        {"ticket_id": ticket_id, "order_id": "ORD-1", "amount": Decimal("30.0"), "reason": " slow "},
        config=_cfg(db_session, ctx, message_seq="msg-2", downstream=adapter),
    )
    assert res2["ok"] is True
    assert res2["data"]["replayed"] is True

    order = db_session.get(Order, "ORD-1")
    assert order is not None
    assert order.refunded_amount == Decimal("30.00")
    assert len(list(db_session.scalars(select(RefundLedger)).all())) == 1


def test_cross_entity_ticket_order_mismatch_is_rejected_and_audited(db_session: Session) -> None:
    _seed_order(db_session, order_id="ORD-1", paid_amount=Decimal("100.00"))
    _seed_order(db_session, order_id="ORD-2", paid_amount=Decimal("100.00"))
    ctx = UserAuthContext(tenant_id="tenant-a", user_id="user-1", session_id="s1")
    cfg = _cfg(db_session, ctx)

    created = create_after_sales_ticket.invoke(
        {"order_id": "ORD-1", "action_type": "REFUND", "summary": "Refund ORD-1"},
        config=cfg,
    )
    ticket_id = created["data"]["ticket_id"]

    # Attempt to refund ORD-2 using a ticket bound to ORD-1.
    mismatch = request_refund.invoke(
        {"ticket_id": ticket_id, "order_id": "ORD-2", "amount": Decimal("10.00"), "reason": "oops"},
        config=cfg,
    )
    assert mismatch["ok"] is False
    assert mismatch["error_code"] == "TICKET_ORDER_MISMATCH"

    audits = list(
        db_session.scalars(
            select(AuditLog).where(AuditLog.action_type == "TICKET_ORDER_MISMATCH")
        ).all()
    )
    assert len(audits) == 1


def test_l2_refund_freezes_pending_amount_and_prevents_over_refund_cap(db_session: Session) -> None:
    _seed_order(db_session, order_id="ORD-BIG", paid_amount=Decimal("200.00"))
    ctx = UserAuthContext(tenant_id="tenant-a", user_id="user-1", session_id="s1")
    cfg = _cfg(db_session, ctx)

    created = create_after_sales_ticket.invoke(
        {"order_id": "ORD-BIG", "action_type": "REFUND", "summary": "Refund 120"},
        config=cfg,
    )
    ticket_id = created["data"]["ticket_id"]

    # Exceeding paid_amount is business-rejected immediately (never L2).
    over = request_refund.invoke(
        {"ticket_id": ticket_id, "order_id": "ORD-BIG", "amount": Decimal("250.00"), "reason": "x"},
        config=cfg,
    )
    assert over["ok"] is False
    assert over["error_code"] == "REFUND_EXCEEDS_PAID_AMOUNT"

    # Amount > 50 triggers deterministic L2 pending approval and freezes pending_refund_amount.
    l2 = request_refund.invoke(
        {"ticket_id": ticket_id, "order_id": "ORD-BIG", "amount": Decimal("120.00"), "reason": "big"},
        config=cfg,
    )
    assert l2["ok"] is True
    assert l2["data"]["risk_level"] == "L2"
    assert l2["data"]["execution_status"] == "PENDING_APPROVAL"

    order = db_session.get(Order, "ORD-BIG")
    ticket = db_session.get(Ticket, ticket_id)
    approvals = list(db_session.scalars(select(ApprovalRequest)).all())
    assert order is not None and order.pending_refund_amount == Decimal("120.00")
    assert ticket is not None and ticket.status == TicketStatus.PENDING_APPROVAL.value
    assert len(approvals) == 1 and approvals[0].status == ApprovalStatus.PENDING.value

    # Cancel while PENDING_APPROVAL voids approval and releases frozen pending_refund_amount.
    cancelled = cancel_ticket_by_user.invoke(
        {"ticket_id": ticket_id, "reason": "User changed mind"},
        config=cfg,
    )
    assert cancelled["ok"] is True
    db_session.refresh(order)
    db_session.refresh(approvals[0])
    assert order.pending_refund_amount == Decimal("0.00")
    assert approvals[0].status == ApprovalStatus.CANCELLED.value


def test_modify_address_expedite_append_and_confirm_flows(db_session: Session) -> None:
    _seed_order(db_session, order_id="ORD-UNSHIP", status=OrderStatus.UNSHIPPED)
    _seed_order(db_session, order_id="ORD-SHIP", status=OrderStatus.SHIPPED)
    ctx = UserAuthContext(tenant_id="tenant-a", user_id="user-1", session_id="s1")
    cfg = _cfg(db_session, ctx)

    # Unshipped address change -> L1 auto -> RESOLVED -> confirm CLOSED.
    t_addr = create_after_sales_ticket.invoke(
        {"order_id": "ORD-UNSHIP", "action_type": "MODIFY_ADDRESS", "summary": "Change addr"},
        config=cfg,
    )["data"]["ticket_id"]
    addr_res = modify_shipping_address.invoke(
        {
            "ticket_id": t_addr,
            "order_id": "ORD-UNSHIP",
            "recipient_name": "Alice",
            "phone": "13800138000",
            "province": "Shanghai",
            "city": "Shanghai",
            "district": "Pudong",
            "detail_address": "New Ave 99",
        },
        config=cfg,
    )
    assert addr_res["ok"] is True
    assert addr_res["data"]["risk_level"] == "L1"
    confirm = confirm_ticket_resolution.invoke(
        {"ticket_id": t_addr, "satisfied": True, "feedback": "Thanks"},
        config=cfg,
    )
    assert confirm["ok"] is True
    assert confirm["data"]["status"] == TicketStatus.CLOSED.value

    # Shipped expedite -> L1 auto.
    t_exp = create_after_sales_ticket.invoke(
        {"order_id": "ORD-SHIP", "action_type": "EXPEDITE_LOGISTICS", "summary": "Hurry"},
        config=cfg,
    )["data"]["ticket_id"]
    exp_res = expedite_logistics.invoke(
        {"ticket_id": t_exp, "order_id": "ORD-SHIP", "reason": "Urgent"},
        config=cfg,
    )
    assert exp_res["ok"] is True
    assert exp_res["data"]["risk_level"] == "L1"

    # Append two messages with identical text but different message_seq -> both stored.
    append_ticket_message.invoke(
        {"ticket_id": t_exp, "content": "Checking status"},
        config=_cfg(db_session, ctx, message_seq="m1"),
    )
    append_ticket_message.invoke(
        {"ticket_id": t_exp, "content": "Checking status"},
        config=_cfg(db_session, ctx, message_seq="m2"),
    )
    msgs = list(
        db_session.scalars(select(TicketMessage).where(TicketMessage.ticket_id == t_exp)).all()
    )
    assert len(msgs) == 2


def test_executor_bounded_retry_zero_retry_and_timeout_reconciliation(db_session: Session) -> None:
    executor = IdempotentWriteExecutor(max_attempts=3, base_backoff_sec=0.0)

    # 1. Transient error fails twice, succeeds on 3rd attempt reusing same key.
    seen_keys: list[str] = []

    def flaky_write(key: str) -> dict[str, Any]:
        seen_keys.append(key)
        if len(seen_keys) < 3:
            raise DownstreamTransientError("503 temporary")
        return {"downstream_ref_id": "REF-1", "ok": True}

    out1 = executor.execute(
        db_session,
        tenant_id="tenant-a",
        ticket_id="TKT-R1",
        action_type="REFUND",
        idempotency_key="idem-flaky-1",
        request_hash=canonical_payload_hash({"a": 1}),
        write_fn=flaky_write,
        reconcile_fn=lambda _k: ReconcileResult(status="NOT_FOUND"),
    )
    assert out1.status == "SUCCEEDED"
    assert out1.attempts == 3
    assert seen_keys == ["idem-flaky-1", "idem-flaky-1", "idem-flaky-1"]

    # 2. Deterministic business error -> 0 retries (called exactly once).
    biz_calls = 0

    def biz_fail(_key: str) -> dict[str, Any]:
        nonlocal biz_calls
        biz_calls += 1
        raise DownstreamBusinessError("CONFLICT", "Already shipped")

    out2 = executor.execute(
        db_session,
        tenant_id="tenant-a",
        ticket_id="TKT-R2",
        action_type="MODIFY_ADDRESS",
        idempotency_key="idem-biz-1",
        request_hash=canonical_payload_hash({"a": 2}),
        write_fn=biz_fail,
        reconcile_fn=lambda _k: ReconcileResult(status="NOT_FOUND"),
    )
    assert out2.status == "BUSINESS_ERROR"
    assert biz_calls == 1

    # 3. Timeout with unknown outcome -> reconcile finds SUCCEEDED -> completes without retry!
    timeout_calls = 0

    def timeout_write(_key: str) -> dict[str, Any]:
        nonlocal timeout_calls
        timeout_calls += 1
        raise DownstreamUnknownOutcomeError("read timeout")

    out3 = executor.execute(
        db_session,
        tenant_id="tenant-a",
        ticket_id="TKT-R3",
        action_type="REFUND",
        idempotency_key="idem-timeout-hit",
        request_hash=canonical_payload_hash({"a": 3}),
        write_fn=timeout_write,
        reconcile_fn=lambda _k: ReconcileResult(
            status="SUCCEEDED", downstream_ref_id="REF-RECON", payload={"reconciled": True}
        ),
    )
    assert out3.status == "SUCCEEDED"
    assert timeout_calls == 1
    assert out3.downstream_ref_id == "REF-RECON"

    # 4. Timeout with reconcile UNKNOWN -> stops and returns UNKNOWN_OUTCOME for escalation.
    out4 = executor.execute(
        db_session,
        tenant_id="tenant-a",
        ticket_id="TKT-R4",
        action_type="REFUND",
        idempotency_key="idem-timeout-unknown",
        request_hash=canonical_payload_hash({"a": 4}),
        write_fn=timeout_write,
        reconcile_fn=lambda _k: ReconcileResult(status="UNKNOWN"),
    )
    assert out4.status == "UNKNOWN_OUTCOME"
