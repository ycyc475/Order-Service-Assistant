"""Slice 4 black-box TDD tests: sync LangGraph, HITL interrupt/resume, drift check, output guard."""

from __future__ import annotations

from collections.abc import Generator
from decimal import Decimal
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from langchain_core.messages import AIMessage, BaseMessage, SystemMessage
from langgraph.checkpoint.postgres import PostgresSaver
from psycopg_pool import ConnectionPool
from sqlalchemy import select
from sqlalchemy.orm import Session

from support_agent.agent import SupportOrchestrator, to_psycopg_conninfo, verify_response_text
from support_agent.api.operator import router as operator_router
from support_agent.auth import (
    OperatorAuthContext,
    UserAuthContext,
    sign_operator_token,
)
from support_agent.db.session import get_db
from support_agent.downstream import DeterministicDownstreamAdapter
from support_agent.models import (
    ApprovalRequest,
    ApprovalStatus,
    AuditLog,
    DecisionResult,
    Order,
    OrderStatus,
    TenantRiskPolicy,
    Ticket,
    TicketMessage,
    TicketStatus,
)
from support_agent.tools import READONLY_TOOLS, WRITE_TOOLS

TEST_SECRET = "slice4-test-ephemeral-signing-secret-32b"


class ScriptedToolCallingLLM:
    """Deterministic synchronous fake LLM recording bound tools and SYSTEM FACT injections."""

    def __init__(self, responses: list[AIMessage]) -> None:
        self._responses = list(responses)
        self.bind_tools_history: list[list[str]] = []
        self.invocations: list[list[BaseMessage]] = []

    def bind_tools(self, tools: list[Any]) -> ScriptedToolCallingLLM:
        names = [getattr(t, "name", str(t)) for t in tools]
        self.bind_tools_history.append(names)
        return self

    def invoke(self, messages: list[BaseMessage]) -> AIMessage:
        self.invocations.append(list(messages))
        if not self._responses:
            return AIMessage(content="已为您记录最新情况，如有需要请随时告知。")
        return self._responses.pop(0)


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


def _seed_order(
    db: Session,
    *,
    order_id: str = "ORD-HITL-1",
    tenant_id: str = "tenant-a",
    owner_user_id: str = "user-1",
    status: OrderStatus = OrderStatus.UNSHIPPED,
    paid_amount: Decimal = Decimal("200.00"),
) -> Order:
    if db.get(TenantRiskPolicy, tenant_id) is None:
        db.add(TenantRiskPolicy(tenant_id=tenant_id))
    order = Order(
        order_id=order_id,
        tenant_id=tenant_id,
        owner_user_id=owner_user_id,
        order_status=status.value,
        paid_amount=paid_amount,
        shipping_address={"city": "Beijing", "detail": "Road 1"},
        logistics_info={"carrier": "SF", "tracking_no": "SF1", "events": []},
    )
    db.add(order)
    db.commit()
    return order


def _make_operator_client(
    db: Session, orchestrator: SupportOrchestrator, monkeypatch: pytest.MonkeyPatch
) -> TestClient:
    monkeypatch.setenv("AUTH_SIGNING_SECRET", TEST_SECRET)
    from support_agent.config import get_settings

    get_settings.cache_clear()
    app = FastAPI()
    app.state.orchestrator = orchestrator
    app.include_router(operator_router)

    def _override_db() -> Generator[Session, None, None]:
        yield db

    app.dependency_overrides[get_db] = _override_db
    return TestClient(app)


def test_operator_endpoints_are_physically_excluded_from_llm_tools_inv04() -> None:
    tool_names = {t.name for t in (*READONLY_TOOLS, *WRITE_TOOLS)}
    for forbidden in ("approve", "reject", "decision", "operator", "close_escalated"):
        assert all(forbidden not in name for name in tool_names)


def test_response_verifier_blocks_affirmative_but_allows_negation_inv03() -> None:
    # Affirmative claim when allow_claim_completed=False MUST be rewritten.
    bad_text, rewritten = verify_response_text(
        "已为您退款成功，资金将在1-3天原路退回。",
        allow_claim_completed=False,
        last_tool_outcome="PENDING_APPROVAL",
        system_fact_banner="[SYSTEM FACT] status=PENDING_APPROVAL | persisted=False",
    )
    assert rewritten is True
    assert "退款成功" not in bad_text or "尚未" in bad_text or "暂未" in bad_text

    # Negated factual statement MUST NOT be falsely blocked.
    neg_text, neg_rewritten = verify_response_text(
        "您的申请已提交人工审批，目前尚未退款成功，请耐心等待审批结果。",
        allow_claim_completed=False,
        last_tool_outcome="PENDING_APPROVAL",
        system_fact_banner="[SYSTEM FACT] status=PENDING_APPROVAL | persisted=False",
    )
    assert neg_rewritten is False
    assert "尚未退款成功" in neg_text


def test_l2_hitl_interrupt_and_operator_approve_executes_and_resolves(
    db_session: Session,
    pg_checkpointer: PostgresSaver,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _seed_order(db_session, order_id="ORD-HITL-1", paid_amount=Decimal("200.00"))
    llm = ScriptedToolCallingLLM(
        [
            AIMessage(
                content="",
                tool_calls=[
                    {
                        "id": "call-1",
                        "name": "create_after_sales_ticket",
                        "args": {
                            "order_id": "ORD-HITL-1",
                            "action_type": "REFUND",
                            "summary": "Refund 120",
                        },
                    }
                ],
            ),
            AIMessage(
                content="",
                tool_calls=[
                    {
                        "id": "call-2",
                        "name": "request_refund",
                        "args": {
                            "ticket_id": "__AUTO_TICKET__",
                            "order_id": "ORD-HITL-1",
                            "amount": "120.00",
                            "reason": "Too expensive",
                        },
                    }
                ],
            ),
        ]
    )

    # Patch second tool call dynamically once ticket_id is known via a thin wrapper.
    orig_invoke = llm.invoke

    def _dynamic_invoke(messages: list[BaseMessage]) -> AIMessage:
        msg = orig_invoke(messages)
        if msg.tool_calls and msg.tool_calls[0]["args"].get("ticket_id") == "__AUTO_TICKET__":
            tkt = db_session.scalar(select(Ticket).where(Ticket.order_id == "ORD-HITL-1"))
            assert tkt is not None
            msg.tool_calls[0]["args"]["ticket_id"] = tkt.ticket_id
        return msg

    llm.invoke = _dynamic_invoke  # type: ignore[method-assign]

    adapter = DeterministicDownstreamAdapter()
    orch = SupportOrchestrator(llm=llm, checkpointer=pg_checkpointer, downstream=adapter)
    user_ctx = UserAuthContext(tenant_id="tenant-a", user_id="user-1", session_id="sess-hitl-1")

    res = orch.handle_user_message(
        db_session,
        user_ctx,
        thread_id="thread-hitl-approve",
        user_message="我要给订单 ORD-HITL-1 退款 120 元",
    )
    assert res["status"] == TicketStatus.PENDING_APPROVAL.value
    assert res["approval_id"] is not None
    ticket_id = res["ticket_id"]
    approval_id = res["approval_id"]

    # Verify SYSTEM FACT banner was injected into LLM messages.
    assert any(
        isinstance(m, SystemMessage) and "[SYSTEM FACT]" in str(m.content)
        for batch in llm.invocations
        for m in batch
    )

    # User asks for status during PENDING_APPROVAL -> bypass query does NOT break interrupt!
    probe = orch.handle_user_message(
        db_session,
        user_ctx,
        thread_id="thread-hitl-approve",
        ticket_id=ticket_id,
        user_message="请问审批进度怎么样了？",
    )
    assert probe["status"] == TicketStatus.PENDING_APPROVAL.value

    client = _make_operator_client(db_session, orch, monkeypatch)

    # Self-approval attempt (operator_id == owner_user_id) MUST return 403 and log security audit!
    self_op_token = sign_operator_token(
        OperatorAuthContext(tenant_id="tenant-a", operator_id="user-1", role="APPROVER"),
        secret=TEST_SECRET,
    )
    resp_self = client.post(
        f"/api/v1/operator/approvals/{approval_id}/decision",
        headers={"Authorization": f"Bearer {self_op_token}"},
        json={"decision": "APPROVED", "reason": "Self approve"},
    )
    assert resp_self.status_code == 403
    self_audits = list(
        db_session.scalars(
            select(AuditLog).where(AuditLog.decision_result == DecisionResult.DENIED.value)
        ).all()
    )
    assert len(self_audits) >= 1

    # Valid operator approves -> resumes graph -> executes downstream -> RESOLVED.
    op_token = sign_operator_token(
        OperatorAuthContext(tenant_id="tenant-a", operator_id="op-9", role="APPROVER"),
        secret=TEST_SECRET,
    )
    resp_ok = client.post(
        f"/api/v1/operator/approvals/{approval_id}/decision",
        headers={"Authorization": f"Bearer {op_token}"},
        json={"decision": "APPROVED", "reason": "Verified valid refund"},
    )
    assert resp_ok.status_code == 200
    body = resp_ok.json()
    assert body["ticket_status"] == TicketStatus.RESOLVED.value

    order = db_session.get(Order, "ORD-HITL-1")
    assert order is not None
    assert order.refunded_amount == Decimal("120.00")
    assert order.pending_refund_amount == Decimal("0.00")

    # Duplicate decision on already-decided approval MUST return 409 Conflict.
    resp_dup = client.post(
        f"/api/v1/operator/approvals/{approval_id}/decision",
        headers={"Authorization": f"Bearer {op_token}"},
        json={"decision": "APPROVED", "reason": "Double click"},
    )
    assert resp_dup.status_code == 409


def test_hitl_reject_and_drift_abort_resume_with_empty_tools_only(
    db_session: Session,
    pg_checkpointer: PostgresSaver,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Scenario A: REJECTED -> releases freeze, ticket -> IN_PROGRESS, planner bound with tools=[].
    _seed_order(db_session, order_id="ORD-REJ-1", paid_amount=Decimal("200.00"))
    llm_rej = ScriptedToolCallingLLM(
        [
            AIMessage(
                content="",
                tool_calls=[
                    {
                        "id": "r1",
                        "name": "create_after_sales_ticket",
                        "args": {
                            "order_id": "ORD-REJ-1",
                            "action_type": "REFUND",
                            "summary": "Refund 150",
                        },
                    }
                ],
            ),
            AIMessage(
                content="",
                tool_calls=[
                    {
                        "id": "r2",
                        "name": "request_refund",
                        "args": {
                            "ticket_id": "__AUTO_REJ__",
                            "order_id": "ORD-REJ-1",
                            "amount": "150.00",
                            "reason": "Want refund",
                        },
                    }
                ],
            ),
            # Even if LLM text tries to sound helpful, it must be bound with tools=[] on resume.
            AIMessage(content="您的退款审批未通过（原因：缺少凭证），您可补充说明或申请转人工。"),
        ]
    )
    orig_rej = llm_rej.invoke

    def _dyn_rej(messages: list[BaseMessage]) -> AIMessage:
        msg = orig_rej(messages)
        if msg.tool_calls and msg.tool_calls[0]["args"].get("ticket_id") == "__AUTO_REJ__":
            tkt = db_session.scalar(select(Ticket).where(Ticket.order_id == "ORD-REJ-1"))
            assert tkt is not None
            msg.tool_calls[0]["args"]["ticket_id"] = tkt.ticket_id
        return msg

    llm_rej.invoke = _dyn_rej  # type: ignore[method-assign]

    orch_rej = SupportOrchestrator(llm=llm_rej, checkpointer=pg_checkpointer)
    user_ctx = UserAuthContext(tenant_id="tenant-a", user_id="user-1", session_id="sess-rej")
    r_init = orch_rej.handle_user_message(
        db_session, user_ctx, thread_id="thread-rej-1", user_message="退款 150"
    )
    approval_id = r_init["approval_id"]
    ticket_id = r_init["ticket_id"]

    op_ctx = OperatorAuthContext(tenant_id="tenant-a", operator_id="op-2", role="APPROVER")
    res_rej = orch_rej.decide_approval(
        db_session,
        op_ctx,
        approval_id=approval_id,
        decision="REJECTED",
        reason="缺少凭证",
    )
    assert res_rej["ticket_status"] == TicketStatus.IN_PROGRESS.value
    # CRITICAL REVISION #3: last bind_tools call during operator resume MUST be empty [].
    assert llm_rej.bind_tools_history[-1] == []

    order_rej = db_session.get(Order, "ORD-REJ-1")
    assert order_rej is not None and order_rej.pending_refund_amount == Decimal("0.00")
    msgs = list(
        db_session.scalars(select(TicketMessage).where(TicketMessage.ticket_id == ticket_id)).all()
    )
    assert any("缺少凭证" in m.content for m in msgs)

    # Scenario B: APPROVED after state drift (order became DELIVERED before address change).
    _seed_order(db_session, order_id="ORD-DRIFT", status=OrderStatus.SHIPPED)
    llm_drift = ScriptedToolCallingLLM(
        [
            AIMessage(
                content="",
                tool_calls=[
                    {
                        "id": "d1",
                        "name": "create_after_sales_ticket",
                        "args": {
                            "order_id": "ORD-DRIFT",
                            "action_type": "MODIFY_ADDRESS",
                            "summary": "Intercept addr",
                        },
                    }
                ],
            ),
            AIMessage(
                content="",
                tool_calls=[
                    {
                        "id": "d2",
                        "name": "modify_shipping_address",
                        "args": {
                            "ticket_id": "__AUTO_DRIFT__",
                            "order_id": "ORD-DRIFT",
                            "recipient_name": "Bob",
                            "phone": "13900001111",
                            "province": "ZJ",
                            "city": "Hangzhou",
                            "district": "Xihu",
                            "detail_address": "Rd 9",
                        },
                    }
                ],
            ),
            AIMessage(content="订单已签收，无法继续修改收货地址，如需退换请告知。"),
        ]
    )
    orig_drift = llm_drift.invoke

    def _dyn_drift(messages: list[BaseMessage]) -> AIMessage:
        msg = orig_drift(messages)
        if msg.tool_calls and msg.tool_calls[0]["args"].get("ticket_id") == "__AUTO_DRIFT__":
            tkt = db_session.scalar(select(Ticket).where(Ticket.order_id == "ORD-DRIFT"))
            assert tkt is not None
            msg.tool_calls[0]["args"]["ticket_id"] = tkt.ticket_id
        return msg

    llm_drift.invoke = _dyn_drift  # type: ignore[method-assign]

    orch_drift = SupportOrchestrator(llm=llm_drift, checkpointer=pg_checkpointer)
    d_init = orch_drift.handle_user_message(
        db_session, user_ctx, thread_id="thread-drift-1", user_message="已发货改地址"
    )
    drift_approval_id = d_init["approval_id"]

    # Simulate external state drift: order becomes DELIVERED before operator clicks approve!
    order_drift = db_session.get(Order, "ORD-DRIFT")
    assert order_drift is not None
    order_drift.order_status = OrderStatus.DELIVERED.value
    order_drift.version += 1
    db_session.commit()

    res_drift = orch_drift.decide_approval(
        db_session,
        op_ctx,
        approval_id=drift_approval_id,
        decision="APPROVED",
        reason="Approve intercept",
    )
    assert res_drift["ticket_status"] == TicketStatus.IN_PROGRESS.value
    assert res_drift["approval_status"] == ApprovalStatus.DRIFT_ABORTED.value
    assert llm_drift.bind_tools_history[-1] == []
    app_row = db_session.get(ApprovalRequest, drift_approval_id)
    assert app_row is not None and app_row.status == ApprovalStatus.DRIFT_ABORTED.value


def test_invalid_tool_arguments_return_structured_error_and_self_correct_req_res_04(
    db_session: Session,
    pg_checkpointer: PostgresSaver,
) -> None:
    _seed_order(db_session, order_id="ORD-VAL-1", status=OrderStatus.UNSHIPPED)
    user_ctx = UserAuthContext(tenant_id="tenant-a", user_id="user-1", session_id="sess-val")

    # Case 1: LLM hallucinates action_type="URGENT_SHIPMENT", receives INVALID_TOOL_ARGUMENTS,
    # then self-corrects to GENERAL_AFTER_SALES without raising HTTP 500.
    llm_recover = ScriptedToolCallingLLM(
        [
            AIMessage(
                content="",
                tool_calls=[
                    {
                        "id": "bad-1",
                        "name": "create_after_sales_ticket",
                        "args": {
                            "order_id": "ORD-VAL-1",
                            "action_type": "URGENT_SHIPMENT",
                            "summary": "催发货",
                        },
                    }
                ],
            ),
            AIMessage(
                content="",
                tool_calls=[
                    {
                        "id": "good-2",
                        "name": "create_after_sales_ticket",
                        "args": {
                            "order_id": "ORD-VAL-1",
                            "action_type": "GENERAL_AFTER_SALES",
                            "summary": "未发货订单催发货",
                        },
                    }
                ],
            ),
            AIMessage(content="已为您创建催发货售后工单，我们会尽快安排仓库发货。"),
        ]
    )
    orch = SupportOrchestrator(llm=llm_recover, checkpointer=pg_checkpointer)
    res = orch.handle_user_message(
        db_session, user_ctx, thread_id="thread-val-recover", user_message="催发货"
    )
    assert res["ticket_id"] is not None
    assert res["tool_trace"][0]["ok"] is False
    assert res["tool_trace"][0]["error_code"] == "INVALID_TOOL_ARGUMENTS"
    assert res["tool_trace"][1]["ok"] is True

    # Case 2: Repeated invalid tool args (>= 3 times) cleanly escalates instead of looping.
    bad_calls = [
        AIMessage(
            content="",
            tool_calls=[
                {
                    "id": f"bad-loop-{i}",
                    "name": "create_after_sales_ticket",
                    "args": {
                        "order_id": "ORD-VAL-1",
                        "action_type": "INVALID_ENUM",
                        "summary": "bad",
                    },
                }
            ],
        )
        for i in range(3)
    ]
    llm_loop = ScriptedToolCallingLLM(bad_calls)
    orch_loop = SupportOrchestrator(llm=llm_loop, checkpointer=pg_checkpointer)
    res_loop = orch_loop.handle_user_message(
        db_session, user_ctx, thread_id="thread-val-loop", user_message="再催发货"
    )
    assert res_loop["status"] == TicketStatus.ESCALATED.value

