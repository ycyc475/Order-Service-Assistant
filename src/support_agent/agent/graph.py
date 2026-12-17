"""Synchronous LangGraph state graph, HITL interrupt/resume, and dual INV-03 output guard."""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime
from decimal import Decimal
from typing import Annotated, Any, Literal, TypedDict
from uuid import UUID, uuid4

from langchain_core.messages import AIMessage, AnyMessage, HumanMessage, SystemMessage, ToolMessage
from langchain_core.runnables import RunnableConfig
from langchain_core.tools import BaseTool
from langchain_openai import ChatOpenAI
from langgraph.graph import END, START, StateGraph
from langgraph.graph.message import add_messages
from langgraph.graph.state import CompiledStateGraph
from langgraph.types import Command, interrupt
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.orm import Session

from support_agent.agent.handoff import build_handoff_summary
from support_agent.agent.sessions import (
    append_chat_message,
    ensure_user_session,
    list_session_tickets,
    sync_ticket_event_to_chat,
)
from support_agent.audit.logger import write_audit_log
from support_agent.auth.context import OperatorAuthContext, UserAuthContext
from support_agent.downstream.mock_adapter import DeterministicDownstreamAdapter
from support_agent.idempotency.middleware import (
    IdempotentWriteExecutor,
    canonical_payload_hash,
)
from support_agent.models.enums import (
    ActionType,
    ActorType,
    ApprovalStatus,
    DecisionResult,
    MessageSenderType,
    OrderStatus,
    RefundExecutionMode,
    RefundLedgerStatus,
    RiskLevel,
    TicketStatus,
)
from support_agent.models.tables import (
    ApprovalRequest,
    Order,
    RefundLedger,
    Ticket,
    TicketMessage,
)
from support_agent.risk.engine import RiskRuleEngine
from support_agent.state_machine.engine import TERMINAL_STATES, TicketStateMachine
from support_agent.tools.readonly import READONLY_TOOLS
from support_agent.tools.writes import (
    WRITE_TOOLS,
    append_ticket_message,
    cancel_ticket_by_user,
    confirm_ticket_resolution,
)

LastToolOutcome = Literal[
    "NONE",
    "SUCCEEDED",
    "PENDING_APPROVAL",
    "BUSINESS_ERROR",
    "DRIFT_ABORTED",
    "APPROVAL_REJECTED",
    "UNKNOWN_OUTCOME",
    "ESCALATED",
    "CANCELLED",
]

HIGH_RISK_COMPLAINT_RE = re.compile(
    r"(12315|监管举报|市场监管|媒体曝光|记者曝光|律师|起诉|法院|消协投诉|投诉工商|报警)"
)
EXPLICIT_HUMAN_RE = re.compile(r"(转人工|人工客服|找人工|我要人工|人工处理)")
USER_CANCEL_RE = re.compile(r"(撤单|撤销工单|撤销申请|取消工单|取消申请|不要退了|不用退了)")
PROXY_HINT_RE = re.compile(r"(帮朋友|帮家人|帮同事|替别人|代办|帮我妈|帮我爸|帮我老婆|帮我老公)")
ORDER_REF_RE = re.compile(r"\b(ORD-[A-Za-z0-9_-]+)\b")
READONLY_TOOL_NAMES: frozenset[str] = frozenset(t.name for t in READONLY_TOOLS)

# Affirmative completion claims guarded by INV-03 when allow_claim_completed=False.
_AFFIRMATIVE_COMPLETION_RE = re.compile(
    r"(已为您退款成功|退款已成功|退款成功|退款已完成|已完成退款|"
    r"地址已修改成功|已为您修改地址|修改地址成功|改址已完成|"
    r"已成功催单|催单已完成|已为您催单成功|已处理完成)"
)
_NEGATION_PREFIXES: tuple[str, ...] = (
    "尚未",
    "暂未",
    "还未",
    "未能",
    "没有",
    "并未",
    "未",
    "无法",
    "不能",
    "不会",
    "不代表",
    "非",
)

SIDE_EFFECT_WRITE_TOOLS: frozenset[str] = frozenset(
    {"request_refund", "modify_shipping_address", "expedite_logistics"}
)


class ApprovalNotFoundError(Exception):
    """Raised when an approval request is missing or outside the operator's tenant."""


class SelfApprovalForbiddenError(Exception):
    """Raised when operator_id == ticket.owner_user_id (INV-04, REQ-AUTH-06)."""


class ApprovalConflictError(Exception):
    """Raised when an approval request is no longer in PENDING state."""


class AgentGraphState(TypedDict, total=False):
    messages: Annotated[list[AnyMessage], add_messages]
    ticket_id: str | None
    ticket_status: str | None
    order_id: str | None
    ticket_bound_order_id: str | None
    stalled_turns: int
    pending_approval_id: str | None
    approval_decision: dict[str, Any] | None
    last_tool_outcome: LastToolOutcome
    allow_claim_completed: bool
    resume_notify_only: bool
    system_fact_banner: str
    handoff_required: bool
    handoff_trigger: str | None
    handoff_reason: str | None
    last_closed_ticket_id: str | None
    turn_tool_trace: list[dict[str, Any]]
    turn_tool_error_count: int


def to_psycopg_conninfo(sqlalchemy_url: str) -> str:
    """Convert postgresql+psycopg://... SQLAlchemy URL to libpq postgresql://... conninfo."""
    return sqlalchemy_url.replace("postgresql+psycopg://", "postgresql://", 1)


def build_system_fact_banner(
    *,
    ticket_id: str | None,
    ticket_status: str | None,
    last_tool_outcome: str,
    allow_claim_completed: bool,
    detail: str,
    focused_order_id: str | None = None,
    ticket_bound_order_id: str | None = None,
) -> str:
    return (
        f"[SYSTEM FACT] focused_order_id={focused_order_id or 'NONE'} | "
        f"ticket_id={ticket_id or 'NONE'} | "
        f"ticket_bound_order_id={ticket_bound_order_id or 'NONE'} | "
        f"ticket_status={ticket_status or 'NONE'} | "
        f"last_tool_outcome={last_tool_outcome} | "
        f"persisted_side_effect={allow_claim_completed} | "
        f"allow_claim_completed={allow_claim_completed} | "
        f"detail={detail}"
    )


def verify_response_text(
    text: str,
    *,
    allow_claim_completed: bool,
    last_tool_outcome: str,
    system_fact_banner: str,
) -> tuple[str, bool]:
    """Negation-aware INV-03 output verifier returning (safe_text, was_rewritten)."""
    if allow_claim_completed:
        return text, False

    for match in _AFFIRMATIVE_COMPLETION_RE.finditer(text):
        start = match.start()
        prefix_window = text[max(0, start - 6) : start]
        if any(prefix_window.endswith(neg) or neg in prefix_window for neg in _NEGATION_PREFIXES):
            continue
        # Affirmative completion claim detected without persisted side effect!
        fallback = _safe_fallback_text(last_tool_outcome, system_fact_banner)
        return fallback, True

    return text, False


def _safe_fallback_text(last_tool_outcome: str, system_fact_banner: str) -> str:
    if last_tool_outcome == "PENDING_APPROVAL":
        return (
            "您的售后申请已提交人工审批，目前尚未完成最终处理或退款。"
            "审批结果出来后会第一时间通知您；等待期间您可以查询进度或主动撤单。"
        )
    if last_tool_outcome == "APPROVAL_REJECTED":
        return (
            "您的人工审批暂未通过，相关操作尚未执行。"
            "您可以根据审批原因补充材料、选择合规替代方案、转人工客服或撤单。"
        )
    if last_tool_outcome == "DRIFT_ABORTED":
        return (
            "审批通过后复核发现订单状态已发生变化，为保障安全已中止原操作（尚未执行）。"
            "请告知您希望采取的后续方案或选择转人工处理。"
        )
    if last_tool_outcome in {"UNKNOWN_OUTCOME", "ESCALATED"}:
        return (
            "该请求暂未确认最终处理结果，已为您升级转接人工客服核实跟进，"
            "请以人工客服的最终处理为准。"
        )
    _ = system_fact_banner
    return "当前请求尚未完成最终业务落库，请先核实最新状态后再确认结果。"


def _tools_for_state(
    ticket_status: str | None,
    *,
    extra_tools: tuple[BaseTool, ...] = (),
) -> list[BaseTool]:
    all_user_tools: list[BaseTool] = [*READONLY_TOOLS, *WRITE_TOOLS, *extra_tools]
    if ticket_status == TicketStatus.ESCALATED.value:
        return [*READONLY_TOOLS, append_ticket_message]
    if ticket_status == TicketStatus.PENDING_APPROVAL.value:
        return [*READONLY_TOOLS, cancel_ticket_by_user]
    if ticket_status == TicketStatus.RESOLVED.value:
        return [*READONLY_TOOLS, confirm_ticket_resolution]
    return all_user_tools


def _check_approval_drift(approval: ApprovalRequest, order: Order) -> str | None:
    """Re-verify order preconditions after APPROVED decision (REQ-ACT-06, INV-10)."""
    snapshot = approval.order_state_snapshot or {}
    orig_status = str(snapshot.get("order_status", ""))
    action = approval.action_type

    if action == ActionType.REFUND.value:
        if order.order_status in {OrderStatus.CANCELLED.value, OrderStatus.REFUNDED.value}:
            return f"订单状态已漂移为 {order.order_status}，不可继续退款"
        amount = Decimal(str(approval.action_payload_snapshot.get("amount", "0")))
        if order.refunded_amount + amount > order.paid_amount:
            return "订单已退金额发生变化，剩余可退余额不足"
        return None

    if action == ActionType.MODIFY_ADDRESS.value:
        if order.order_status in {
            OrderStatus.DELIVERED.value,
            OrderStatus.CANCELLED.value,
            OrderStatus.REFUNDED.value,
        }:
            return f"订单状态已漂移为 {order.order_status}，无法修改收货地址"
        if orig_status == OrderStatus.UNSHIPPED.value and order.order_status != orig_status:
            return f"订单已从 UNSHIPPED 变更为 {order.order_status}，需重新确认改址方案"
        return None

    if action == ActionType.EXPEDITE_LOGISTICS.value:
        if order.order_status != OrderStatus.SHIPPED.value:
            return f"订单状态已漂移为 {order.order_status}，无需或无法物流催单"
        return None

    return None


def _release_frozen_refund(db: Session, approval: ApprovalRequest) -> None:
    if approval.action_type != ActionType.REFUND.value:
        return
    order = db.scalar(select(Order).where(Order.order_id == approval.order_id).with_for_update())
    if order is None:
        return
    amount = Decimal(str(approval.action_payload_snapshot.get("amount", "0")))
    order.pending_refund_amount = max(Decimal("0.00"), order.pending_refund_amount - amount)
    db.flush()


def build_support_graph(
    *,
    llm: Any,
    checkpointer: Any,
    extra_tools: tuple[BaseTool, ...] = (),
) -> CompiledStateGraph[Any, Any, Any, Any]:
    """Compile the synchronous LangGraph StateGraph with PostgresSaver HITL support."""
    tool_registry: dict[str, BaseTool] = {
        t.name: t for t in (*READONLY_TOOLS, *WRITE_TOOLS, *extra_tools)
    }

    def guardrail_intake(state: AgentGraphState, config: RunnableConfig) -> dict[str, Any]:
        configurable = config.get("configurable") or {}
        db: Session = configurable["db"]
        auth_ctx: UserAuthContext | None = configurable.get("auth_ctx")

        messages = state.get("messages", [])
        latest_user_text = ""
        for m in reversed(messages):
            if isinstance(m, HumanMessage):
                latest_user_text = str(m.content)
                break

        ticket_id = state.get("ticket_id")
        ticket_status = state.get("ticket_status")
        order_id = state.get("order_id")
        ticket_bound_order_id = state.get("ticket_bound_order_id")
        last_closed_ticket_id = state.get("last_closed_ticket_id")

        if ticket_id is None:
            ticket_status = None
            ticket_bound_order_id = None
        elif auth_ctx is not None:
            tkt = db.scalar(
                select(Ticket).where(
                    Ticket.ticket_id == ticket_id,
                    Ticket.tenant_id == auth_ctx.tenant_id,
                    Ticket.owner_user_id == auth_ctx.user_id,
                )
            )
            if tkt is not None:
                if order_id is not None and tkt.order_id != order_id:
                    alt_tkt = db.scalar(
                        select(Ticket)
                        .where(
                            Ticket.tenant_id == auth_ctx.tenant_id,
                            Ticket.owner_user_id == auth_ctx.user_id,
                            Ticket.order_id == order_id,
                            Ticket.status.notin_(
                                [TicketStatus.CLOSED.value, TicketStatus.CANCELLED.value]
                            ),
                        )
                        .order_by(Ticket.created_at.desc())
                    )
                    if alt_tkt is not None:
                        ticket_id = alt_tkt.ticket_id
                        ticket_status = alt_tkt.status
                        ticket_bound_order_id = alt_tkt.order_id
                    else:
                        ticket_id = None
                        ticket_status = None
                        ticket_bound_order_id = None
                else:
                    ticket_status = tkt.status
                    ticket_bound_order_id = tkt.order_id
                    order_id = tkt.order_id
                    if TicketStatus(tkt.status) in TERMINAL_STATES:
                        last_closed_ticket_id = tkt.ticket_id
                        ticket_id = None
                        ticket_status = None
                        ticket_bound_order_id = None
            else:
                ticket_id = None
                ticket_status = None
                ticket_bound_order_id = None

        updates: dict[str, Any] = {
            "ticket_id": ticket_id,
            "ticket_status": ticket_status,
            "order_id": order_id,
            "ticket_bound_order_id": ticket_bound_order_id,
            "last_closed_ticket_id": last_closed_ticket_id,
            "allow_claim_completed": False,
            "resume_notify_only": False,
            "handoff_required": False,
            "handoff_trigger": None,
            "handoff_reason": None,
            "last_tool_outcome": "NONE",
            "turn_tool_trace": [],
            "turn_tool_error_count": 0,
            "system_fact_banner": build_system_fact_banner(
                ticket_id=ticket_id,
                ticket_status=ticket_status,
                last_tool_outcome="NONE",
                allow_claim_completed=False,
                detail="New user turn started; no side effect persisted yet.",
                focused_order_id=order_id,
                ticket_bound_order_id=ticket_bound_order_id,
            ),
        }

        if HIGH_RISK_COMPLAINT_RE.search(latest_user_text):
            updates["handoff_required"] = True
            updates["handoff_trigger"] = "HIGH_RISK_COMPLAINT"
            updates["handoff_reason"] = "命中高危客诉风控词，立即转接人工处理"
        elif EXPLICIT_HUMAN_RE.search(latest_user_text):
            updates["handoff_required"] = True
            updates["handoff_trigger"] = "USER_REQUEST"
            updates["handoff_reason"] = "用户明确要求转接人工客服"
        elif PROXY_HINT_RE.search(latest_user_text):
            updates["system_fact_banner"] = build_system_fact_banner(
                ticket_id=ticket_id,
                ticket_status=ticket_status,
                last_tool_outcome="NONE",
                allow_claim_completed=False,
                detail=(
                    "检测到代办线索：严禁泄露或操作他人订单，如非本人订单需引导本人登录或转人工核验。"
                ),
                focused_order_id=order_id,
                ticket_bound_order_id=ticket_bound_order_id,
            )
        return updates

    def route_after_intake(state: AgentGraphState) -> str:
        if state.get("handoff_required"):
            return "handoff_escalation"
        return "agent_planner"

    def agent_planner(state: AgentGraphState, config: RunnableConfig) -> dict[str, Any]:
        configurable = config.get("configurable") or {}
        db: Session = configurable["db"]
        auth_ctx: UserAuthContext | None = configurable.get("auth_ctx")

        resume_notify_only = bool(state.get("resume_notify_only", False))
        ticket_status = state.get("ticket_status")
        fact_banner = state.get("system_fact_banner") or build_system_fact_banner(
            ticket_id=state.get("ticket_id"),
            ticket_status=ticket_status,
            last_tool_outcome=str(state.get("last_tool_outcome", "NONE")),
            allow_claim_completed=bool(state.get("allow_claim_completed", False)),
            detail="No side effect persisted.",
            focused_order_id=state.get("order_id"),
            ticket_bound_order_id=state.get("ticket_bound_order_id"),
        )

        # CRITICAL REVISION #3: Operator resume backflow MUST run with tools=[]!
        tools_to_bind: list[BaseTool] = (
            []
            if resume_notify_only
            else _tools_for_state(ticket_status, extra_tools=extra_tools)
        )

        system_prompt = (
            "你是电商售后行动闭环客服助手。严格基于工具返回的真实业务状态回答用户。\n"
            "订单查询与商品检索规则：\n"
            "1. 当用户想查看全部/所有订单时，直接调用 list_my_orders（无需索要 user_id）。\n"
            "2. 当用户用商品名/品类（如羽绒服、蓝牙耳机）询问且未给订单号时，"
            "调用 search_my_orders。\n"
            "3. 若 search_my_orders 命中多笔（match_count > 1），必须列出全部候选订单号、"
            "商品名、状态与金额，请用户明确指定哪一笔，严禁猜测执行。\n"
            "4. 若 search_my_orders 唯一命中（match_count == 1）：\n"
            "   - 仅咨询状态/是否发货/物流时，可直接告知结果并可继续调 get_logistics_tracking；\n"
            "   - 涉及写操作（退款/改址/催单）且用户未明确说出订单号时，必须先展示命中的订单号、"
            "商品名与实付金额，请用户二次确认后再建单执行写操作（防误退/误改）。\n"
            "5. 建单工具 create_after_sales_ticket 的 action_type 仅允许四个值："
            "REFUND（退款）、MODIFY_ADDRESS（改地址）、EXPEDITE_LOGISTICS（已发货物流催单）、"
            "GENERAL_AFTER_SALES（未发货催发货及其他通用售后）；严禁编造其他枚举值。\n"
            "6. 多订单同会话防串单规则：严格核对 [SYSTEM FACT] 中的 focused_order_id、"
            "ticket_id 与 ticket_bound_order_id。严禁向其他订单的旧工单调用 "
            "append_ticket_message！当 focused_order_id 对应订单尚未建单"
            "（ticket_id=NONE）而用户发起催发货/退款/改址等诉求时，"
            "必须调用 create_after_sales_ticket(order_id=focused_order_id, ...) "
            "为该订单创建新的独立工单。\n"
            "如果系统事实标明 allow_claim_completed=False，严禁声称退款/改址/催单已完成。\n"
            + (
                "当前处于运营审批结果通知模式，禁止调用任何工具，仅向用户清晰说明原因与后续选项。\n"
                if resume_notify_only
                else ""
            )
            + fact_banner
        )

        llm_messages: list[AnyMessage] = [
            SystemMessage(content=system_prompt),
            *state.get("messages", []),
        ]
        if tools_to_bind:
            bound_llm = llm.bind_tools(tools_to_bind) if hasattr(llm, "bind_tools") else llm
        elif isinstance(llm, ChatOpenAI):
            # Real OpenAI/DashScope gateways reject empty tools=[] with HTTP 400;
            # invoking unbound ChatOpenAI omits the tools parameter (zero tools allowed).
            bound_llm = llm
        else:
            bound_llm = llm.bind_tools([]) if hasattr(llm, "bind_tools") else llm
        ai_msg = bound_llm.invoke(llm_messages)

        # Strip any accidental tool calls when resume_notify_only=True as physical defense-in-depth.
        if resume_notify_only and getattr(ai_msg, "tool_calls", None):
            ai_msg = AIMessage(content=str(ai_msg.content or "请查看审批/状态更新通知。"))

        stalled_turns = int(state.get("stalled_turns", 0))
        if not resume_notify_only and not getattr(ai_msg, "tool_calls", None):
            if state.get("last_tool_outcome") in {"NONE", "BUSINESS_ERROR"}:
                stalled_turns += 1
        else:
            stalled_turns = 0

        max_stalled = 3
        if auth_ctx is not None:
            policy = RiskRuleEngine().get_policy(db, auth_ctx.tenant_id)
            max_stalled = policy.max_stalled_turns

        updates: dict[str, Any] = {
            "messages": [ai_msg],
            "stalled_turns": stalled_turns,
        }
        if not resume_notify_only and stalled_turns >= max_stalled:
            updates["handoff_required"] = True
            updates["handoff_trigger"] = "STALLED"
            updates["handoff_reason"] = f"连续 {stalled_turns} 轮无进展，自动转人工处理"
        return updates

    def route_after_planner(state: AgentGraphState) -> str:
        if state.get("resume_notify_only"):
            return "response_verifier"
        if state.get("handoff_required"):
            return "handoff_escalation"
        messages = state.get("messages", [])
        if messages and isinstance(messages[-1], AIMessage) and messages[-1].tool_calls:
            return "deterministic_tool_executor"
        return "response_verifier"

    def deterministic_tool_executor(
        state: AgentGraphState, config: RunnableConfig
    ) -> dict[str, Any]:
        messages = state.get("messages", [])
        last_msg = messages[-1]
        assert isinstance(last_msg, AIMessage)

        configurable = config.get("configurable") or {}
        db: Session = configurable["db"]

        tool_messages: list[ToolMessage] = []
        turn_tool_trace: list[dict[str, Any]] = list(state.get("turn_tool_trace") or [])
        turn_tool_error_count = int(state.get("turn_tool_error_count", 0))
        ticket_id = state.get("ticket_id")
        ticket_status = state.get("ticket_status")
        order_id = state.get("order_id")
        ticket_bound_order_id = state.get("ticket_bound_order_id")
        pending_approval_id = state.get("pending_approval_id")
        last_tool_outcome: LastToolOutcome = state.get("last_tool_outcome", "NONE")
        allow_claim_completed = bool(state.get("allow_claim_completed", False))
        handoff_required = False
        handoff_trigger: str | None = None
        handoff_reason: str | None = None
        detail = "Tool execution completed."

        for call in last_msg.tool_calls:
            name = call["name"]
            args = dict(call.get("args") or {})
            call_id = str(call.get("id") or uuid4().hex)
            tool_obj = tool_registry.get(name)
            if tool_obj is None:
                result: dict[str, Any] = {
                    "ok": False,
                    "error_code": "TOOL_NOT_ALLOWED",
                    "message": f"工具 {name} 不可用或已被安全隔离",
                    "data": None,
                }
            else:
                try:
                    result = tool_obj.invoke(args, config=config)
                except (ValidationError, ValueError) as exc:
                    turn_tool_error_count += 1
                    err_details: list[dict[str, Any]] = []
                    if isinstance(exc, ValidationError):
                        for err in exc.errors():
                            err_details.append(
                                {
                                    "field": ".".join(str(p) for p in err.get("loc", ())),
                                    "msg": str(err.get("msg", "")),
                                    "type": str(err.get("type", "")),
                                }
                            )
                        summary_msg = "; ".join(
                            f"{d['field']}: {d['msg']}" for d in err_details
                        )
                    else:
                        summary_msg = str(exc)

                    auth_ctx: UserAuthContext | None = configurable.get("auth_ctx")
                    write_audit_log(
                        db,
                        tenant_id=auth_ctx.tenant_id if auth_ctx else "system",
                        actor_type=ActorType.AGENT,
                        actor_id=auth_ctx.user_id if auth_ctx else "support_agent",
                        ticket_id=ticket_id,
                        order_id=order_id,
                        action_type="TOOL_ARGUMENT_VALIDATION_ERROR",
                        risk_level=RiskLevel.NONE,
                        decision_result=DecisionResult.DENIED,
                        reason=f"Invalid tool arguments for {name}: {summary_msg}",
                        metadata={"tool_name": name, "errors": err_details},
                    )
                    db.commit()
                    result = {
                        "ok": False,
                        "error_code": "INVALID_TOOL_ARGUMENTS",
                        "message": f"工具 {name} 参数校验未通过：{summary_msg}",
                        "data": {"validation_errors": err_details} if err_details else None,
                    }
                    if turn_tool_error_count >= 3:
                        handoff_required = True
                        handoff_trigger = "STALLED"
                        handoff_reason = "工具参数连续校验失败达上限，自动转人工客服处理"

            data = result.get("data") or {}
            resolved_order_id: str | None = None
            explicit_ticket_id: str | None = None
            if isinstance(data, dict):
                if data.get("ticket_id"):
                    explicit_ticket_id = str(data["ticket_id"])
                    ticket_id = explicit_ticket_id
                if data.get("order_id"):
                    resolved_order_id = str(data["order_id"])
                elif name == "search_my_orders" and data.get("match_count") == 1:
                    matched_orders = data.get("orders") or []
                    if (
                        isinstance(matched_orders, list)
                        and matched_orders
                        and isinstance(matched_orders[0], dict)
                        and matched_orders[0].get("order_id")
                    ):
                        resolved_order_id = str(matched_orders[0]["order_id"])
                if resolved_order_id is not None:
                    order_id = resolved_order_id

                exec_status = data.get("execution_status")
                if exec_status == "PENDING_APPROVAL":
                    pending_approval_id = str(data.get("approval_id"))
                    last_tool_outcome = "PENDING_APPROVAL"
                    allow_claim_completed = False
                    detail = f"已提交人工审批单 {pending_approval_id}，尚未执行实际变更。"
                elif exec_status == "SUCCEEDED" and name in SIDE_EFFECT_WRITE_TOOLS:
                    last_tool_outcome = "SUCCEEDED"
                    allow_claim_completed = True
                    detail = f"写操作 {name} 已执行成功并完成落库。"
                elif exec_status == "UNKNOWN_OUTCOME":
                    last_tool_outcome = "UNKNOWN_OUTCOME"
                    allow_claim_completed = False
                    handoff_required = True
                    handoff_trigger = "UNKNOWN_OUTCOME"
                    handoff_reason = "下游写操作超时且对账结果未知，已升级人工核查"
                    detail = handoff_reason
                elif name == "escalate_to_human" and result.get("ok"):
                    last_tool_outcome = "ESCALATED"
                    allow_claim_completed = False
                    handoff_required = True
                    handoff_trigger = str(args.get("trigger_category", "USER_REQUEST"))
                    handoff_reason = str(args.get("reason", "转接人工客服"))
                    detail = handoff_reason
                elif not result.get("ok"):
                    last_tool_outcome = "BUSINESS_ERROR"
                    detail = str(result.get("message", "业务校验未通过"))
            elif not result.get("ok"):
                last_tool_outcome = "BUSINESS_ERROR"
                detail = str(result.get("message", "工具调用失败"))

            if explicit_ticket_id is not None:
                tkt = db.get(Ticket, explicit_ticket_id)
                if tkt is not None:
                    ticket_status = tkt.status
                    ticket_bound_order_id = tkt.order_id
                    order_id = tkt.order_id
            elif resolved_order_id is not None:
                curr_tkt = db.get(Ticket, ticket_id) if ticket_id is not None else None
                if curr_tkt is None or curr_tkt.order_id != resolved_order_id:
                    exec_auth_ctx: UserAuthContext | None = configurable.get("auth_ctx")
                    alt_tkt: Ticket | None = None
                    if exec_auth_ctx is not None:
                        alt_tkt = db.scalar(
                            select(Ticket)
                            .where(
                                Ticket.tenant_id == exec_auth_ctx.tenant_id,
                                Ticket.owner_user_id == exec_auth_ctx.user_id,
                                Ticket.order_id == resolved_order_id,
                                Ticket.status.notin_(
                                    [TicketStatus.CLOSED.value, TicketStatus.CANCELLED.value]
                                ),
                            )
                            .order_by(Ticket.created_at.desc())
                        )
                    if alt_tkt is not None:
                        ticket_id = alt_tkt.ticket_id
                        ticket_status = alt_tkt.status
                        ticket_bound_order_id = alt_tkt.order_id
                    else:
                        ticket_id = None
                        ticket_status = None
                        ticket_bound_order_id = None
                else:
                    ticket_status = curr_tkt.status
                    ticket_bound_order_id = curr_tkt.order_id
            elif ticket_id is not None:
                tkt = db.get(Ticket, ticket_id)
                if tkt is not None:
                    ticket_status = tkt.status
                    ticket_bound_order_id = tkt.order_id
                    if order_id is None:
                        order_id = tkt.order_id

            tool_messages.append(
                ToolMessage(
                    content=json.dumps(result, ensure_ascii=False),
                    tool_call_id=call_id,
                    name=name,
                )
            )
            trace_risk = (
                data.get("risk_level")
                if isinstance(data, dict) and data.get("risk_level")
                else ("L0" if name in READONLY_TOOL_NAMES else "L1")
            )
            turn_tool_trace.append(
                {
                    "tool_name": name,
                    "args": args,
                    "ok": bool(result.get("ok")),
                    "error_code": result.get("error_code"),
                    "risk_level": trace_risk,
                    "execution_status": (
                        data.get("execution_status") if isinstance(data, dict) else None
                    ),
                    "message": str(result.get("message", "")),
                    "data": result.get("data"),
                }
            )

        banner = build_system_fact_banner(
            ticket_id=ticket_id,
            ticket_status=ticket_status,
            last_tool_outcome=last_tool_outcome,
            allow_claim_completed=allow_claim_completed,
            detail=detail,
            focused_order_id=order_id,
            ticket_bound_order_id=ticket_bound_order_id,
        )
        return {
            "messages": tool_messages,
            "turn_tool_trace": turn_tool_trace,
            "turn_tool_error_count": turn_tool_error_count,
            "ticket_id": ticket_id,
            "ticket_status": ticket_status,
            "order_id": order_id,
            "ticket_bound_order_id": ticket_bound_order_id,
            "pending_approval_id": pending_approval_id,
            "last_tool_outcome": last_tool_outcome,
            "allow_claim_completed": allow_claim_completed,
            "handoff_required": handoff_required,
            "handoff_trigger": handoff_trigger,
            "handoff_reason": handoff_reason,
            "system_fact_banner": banner,
        }

    def route_after_executor(state: AgentGraphState) -> str:
        if state.get("last_tool_outcome") == "PENDING_APPROVAL":
            return "hitl_approval_gate"
        if state.get("handoff_required") or state.get("last_tool_outcome") in {
            "UNKNOWN_OUTCOME",
            "ESCALATED",
        }:
            return "handoff_escalation"
        return "agent_planner"

    def hitl_approval_gate(state: AgentGraphState) -> dict[str, Any]:
        payload = {
            "approval_id": state.get("pending_approval_id"),
            "ticket_id": state.get("ticket_id"),
            "order_id": state.get("order_id"),
        }
        decision = interrupt(payload)
        return {"approval_decision": decision if isinstance(decision, dict) else {}}

    def post_approval_executor(state: AgentGraphState, config: RunnableConfig) -> dict[str, Any]:
        configurable = config.get("configurable") or {}
        db: Session = configurable["db"]
        adapter: DeterministicDownstreamAdapter = configurable.get(
            "downstream", DeterministicDownstreamAdapter()
        )
        decision_payload = state.get("approval_decision") or {}
        decision = str(decision_payload.get("decision", ""))
        operator_id = str(decision_payload.get("operator_id", "operator"))
        reason = str(decision_payload.get("reason", ""))
        approval_id_str = str(
            decision_payload.get("approval_id") or state.get("pending_approval_id") or ""
        )

        if decision == "CANCELLED_BY_USER":
            banner = build_system_fact_banner(
                ticket_id=state.get("ticket_id"),
                ticket_status=TicketStatus.CANCELLED.value,
                last_tool_outcome="CANCELLED",
                allow_claim_completed=False,
                detail="用户在审批完成前已主动撤单。",
            )
            return {
                "ticket_status": TicketStatus.CANCELLED.value,
                "pending_approval_id": None,
                "last_tool_outcome": "CANCELLED",
                "allow_claim_completed": False,
                "resume_notify_only": True,
                "system_fact_banner": banner,
                "messages": [AIMessage(content="您的售后工单已按您的要求撤单，审批单已同步作废。")],
            }

        if decision == "EXPIRED":
            return {
                "pending_approval_id": None,
                "last_tool_outcome": "ESCALATED",
                "allow_claim_completed": False,
                "resume_notify_only": True,
                "handoff_required": True,
                "handoff_trigger": "APPROVAL_TIMEOUT",
                "handoff_reason": "审批等待超时，已自动升级人工客服跟进",
            }

        approval = db.get(ApprovalRequest, UUID(approval_id_str))
        if approval is None:
            return {
                "last_tool_outcome": "ESCALATED",
                "allow_claim_completed": False,
                "handoff_required": True,
                "handoff_trigger": "APPROVAL_MISSING",
                "handoff_reason": "未找到对应审批单，已转人工核查",
            }
        ticket = db.get(Ticket, approval.ticket_id)
        assert ticket is not None
        stm = TicketStateMachine()

        if decision == "REJECTED":
            _release_frozen_refund(db, approval)
            approval.status = ApprovalStatus.REJECTED.value
            if TicketStatus(ticket.status) == TicketStatus.PENDING_APPROVAL:
                stm.transition(
                    db,
                    ticket,
                    TicketStatus.IN_PROGRESS,
                    actor_type=ActorType.HUMAN_OPERATOR,
                    actor_id=operator_id,
                    reason=f"Approval rejected: {reason}",
                    action_type="APPROVAL_REJECTED",
                    idempotency_key=approval.idempotency_key,
                    risk_level=RiskLevel.L2,
                    decision_result=DecisionResult.DENIED,
                )
            db.commit()
            banner = build_system_fact_banner(
                ticket_id=ticket.ticket_id,
                ticket_status=ticket.status,
                last_tool_outcome="APPROVAL_REJECTED",
                allow_claim_completed=False,
                detail=f"人工审批未通过，原因：{reason}。请向用户说明原因并告知可补充材料、替代方案或转人工。",
            )
            return {
                "ticket_id": ticket.ticket_id,
                "ticket_status": ticket.status,
                "pending_approval_id": None,
                "last_tool_outcome": "APPROVAL_REJECTED",
                "allow_claim_completed": False,
                "resume_notify_only": True,
                "system_fact_banner": banner,
            }

        # APPROVED path: lock order row and re-verify state drift (REQ-ACT-06, INV-10).
        order = db.scalar(
            select(Order).where(Order.order_id == approval.order_id).with_for_update()
        )
        assert order is not None
        drift_reason = _check_approval_drift(approval, order)
        if drift_reason is not None:
            _release_frozen_refund(db, approval)
            approval.status = ApprovalStatus.DRIFT_ABORTED.value
            write_audit_log(
                db,
                tenant_id=approval.tenant_id,
                actor_type=ActorType.SYSTEM,
                actor_id="drift_checker",
                ticket_id=ticket.ticket_id,
                order_id=order.order_id,
                action_type=approval.action_type,
                idempotency_key=approval.idempotency_key,
                from_state=ticket.status,
                to_state=TicketStatus.IN_PROGRESS.value,
                risk_level=RiskLevel.L2,
                decision_result=DecisionResult.DRIFT_ABORTED,
                reason=drift_reason,
            )
            if TicketStatus(ticket.status) == TicketStatus.PENDING_APPROVAL:
                stm.transition(
                    db,
                    ticket,
                    TicketStatus.IN_PROGRESS,
                    actor_type=ActorType.SYSTEM,
                    actor_id="drift_checker",
                    reason=f"Post-approval state drift aborted execution: {drift_reason}",
                    action_type="DRIFT_ABORTED",
                    idempotency_key=approval.idempotency_key,
                    risk_level=RiskLevel.L2,
                    decision_result=DecisionResult.DRIFT_ABORTED,
                )
            db.commit()
            banner = build_system_fact_banner(
                ticket_id=ticket.ticket_id,
                ticket_status=ticket.status,
                last_tool_outcome="DRIFT_ABORTED",
                allow_claim_completed=False,
                detail=f"审批通过后复核发现订单状态漂移（{drift_reason}），已中止原操作，未执行写变更。",
            )
            return {
                "ticket_id": ticket.ticket_id,
                "ticket_status": ticket.status,
                "pending_approval_id": None,
                "last_tool_outcome": "DRIFT_ABORTED",
                "allow_claim_completed": False,
                "resume_notify_only": True,
                "system_fact_banner": banner,
            }

        # Execute approved downstream action reusing approval.idempotency_key!
        executor = IdempotentWriteExecutor(max_attempts=3, base_backoff_sec=0.0)
        req_hash = canonical_payload_hash(approval.action_payload_snapshot)

        if approval.action_type == ActionType.REFUND.value:
            amt = Decimal(str(approval.action_payload_snapshot["amount"]))
            outcome = executor.execute(
                db,
                tenant_id=approval.tenant_id,
                ticket_id=ticket.ticket_id,
                action_type=ActionType.REFUND.value,
                idempotency_key=approval.idempotency_key,
                request_hash=req_hash,
                write_fn=lambda key: adapter.execute_refund(
                    db, order, amt, idempotency_key=key, release_pending=True
                ),
                reconcile_fn=lambda key: adapter.reconcile(ActionType.REFUND.value, key),
            )
            if outcome.status == "SUCCEEDED":
                now = datetime.now(UTC)
                db.add(
                    RefundLedger(
                        tenant_id=approval.tenant_id,
                        owner_user_id=ticket.owner_user_id,
                        order_id=order.order_id,
                        ticket_id=ticket.ticket_id,
                        idempotency_key=approval.idempotency_key,
                        amount=amt,
                        execution_mode=RefundExecutionMode.APPROVED_L2.value,
                        status=RefundLedgerStatus.SUCCEEDED.value,
                        created_at=now,
                        completed_at=now,
                    )
                )
        elif approval.action_type == ActionType.MODIFY_ADDRESS.value:
            new_addr = dict(approval.action_payload_snapshot.get("new_address", {}))
            outcome = executor.execute(
                db,
                tenant_id=approval.tenant_id,
                ticket_id=ticket.ticket_id,
                action_type=ActionType.MODIFY_ADDRESS.value,
                idempotency_key=approval.idempotency_key,
                request_hash=req_hash,
                write_fn=lambda key: adapter.execute_modify_address(
                    db, order, new_addr, idempotency_key=key
                ),
                reconcile_fn=lambda key: adapter.reconcile(ActionType.MODIFY_ADDRESS.value, key),
            )
        else:
            exp_reason = str(approval.action_payload_snapshot.get("reason", "approved"))
            outcome = executor.execute(
                db,
                tenant_id=approval.tenant_id,
                ticket_id=ticket.ticket_id,
                action_type=ActionType.EXPEDITE_LOGISTICS.value,
                idempotency_key=approval.idempotency_key,
                request_hash=req_hash,
                write_fn=lambda key: adapter.execute_expedite_logistics(
                    db, order, exp_reason, idempotency_key=key
                ),
                reconcile_fn=lambda key: adapter.reconcile(
                    ActionType.EXPEDITE_LOGISTICS.value, key
                ),
            )

        if outcome.status in {"SUCCEEDED", "REPLAYED"}:
            approval.status = ApprovalStatus.APPROVED.value
            if TicketStatus(ticket.status) == TicketStatus.PENDING_APPROVAL:
                stm.transition(
                    db,
                    ticket,
                    TicketStatus.RESOLVED,
                    actor_type=ActorType.SYSTEM,
                    actor_id="post_approval_executor",
                    reason="Approved L2 action executed and persisted",
                    action_type=approval.action_type,
                    idempotency_key=approval.idempotency_key,
                    risk_level=RiskLevel.L2,
                    decision_result=DecisionResult.EXECUTED,
                )
            db.commit()
            banner = build_system_fact_banner(
                ticket_id=ticket.ticket_id,
                ticket_status=ticket.status,
                last_tool_outcome="SUCCEEDED",
                allow_claim_completed=True,
                detail=f"审批通过并已完成 {approval.action_type} 落库。",
            )
            return {
                "ticket_id": ticket.ticket_id,
                "ticket_status": ticket.status,
                "pending_approval_id": None,
                "last_tool_outcome": "SUCCEEDED",
                "allow_claim_completed": True,
                "resume_notify_only": True,
                "system_fact_banner": banner,
                "messages": [
                    AIMessage(
                        content=(
                            f"您的售后审批已通过，{approval.action_type} 操作已处理完成并落库。"
                            "请在48小时内确认结果，如有异议可随时反馈。"
                        )
                    )
                ],
            }

        # REQ-STM-08: execution failed or unknown after approval -> ESCALATED, never resubmit!
        approval.status = ApprovalStatus.EXECUTION_FAILED.value
        if outcome.status == "BUSINESS_ERROR":
            _release_frozen_refund(db, approval)
        if TicketStatus(ticket.status) == TicketStatus.PENDING_APPROVAL:
            stm.transition(
                db,
                ticket,
                TicketStatus.ESCALATED,
                actor_type=ActorType.SYSTEM,
                actor_id="post_approval_executor",
                reason=outcome.error_message or "Post-approval downstream execution failed/unknown",
                action_type=approval.action_type,
                idempotency_key=approval.idempotency_key,
                risk_level=RiskLevel.L2,
                decision_result=DecisionResult.ESCALATED,
            )
        db.commit()
        return {
            "ticket_id": ticket.ticket_id,
            "ticket_status": TicketStatus.ESCALATED.value,
            "pending_approval_id": None,
            "last_tool_outcome": "UNKNOWN_OUTCOME",
            "allow_claim_completed": False,
            "resume_notify_only": True,
            "handoff_required": True,
            "handoff_trigger": "POST_APPROVAL_EXECUTION_FAILED",
            "handoff_reason": outcome.error_message or "审批通过后下游执行异常，已转人工核查",
        }

    def route_after_post_approval(state: AgentGraphState) -> str:
        outcome = state.get("last_tool_outcome")
        if outcome in {"APPROVAL_REJECTED", "DRIFT_ABORTED"}:
            return "agent_planner"
        if state.get("handoff_required") or outcome in {"UNKNOWN_OUTCOME", "ESCALATED"}:
            return "handoff_escalation"
        return "response_verifier"

    def handoff_escalation(state: AgentGraphState, config: RunnableConfig) -> dict[str, Any]:
        configurable = config.get("configurable") or {}
        db: Session = configurable["db"]
        auth_ctx: UserAuthContext | None = configurable.get("auth_ctx")
        thread_id = str(configurable.get("thread_id") or "thread-escalated")
        ticket_id = state.get("ticket_id")
        trigger = state.get("handoff_trigger") or "USER_REQUEST"
        reason = state.get("handoff_reason") or "已为您转接人工客服处理"
        stm = TicketStateMachine()

        ticket: Ticket | None = db.get(Ticket, ticket_id) if ticket_id is not None else None

        # First-turn forced escalation (SPEC 4.2: OPEN -> ESCALATED) when no active ticket exists.
        if ticket is None and auth_ctx is not None:
            latest_text = ""
            for m in reversed(state.get("messages", [])):
                if isinstance(m, HumanMessage):
                    latest_text = str(m.content)
                    break
            order_match = ORDER_REF_RE.search(latest_text)
            target_order: Order | None = None
            if order_match is not None:
                target_order = db.scalar(
                    select(Order).where(
                        Order.order_id == order_match.group(1),
                        Order.tenant_id == auth_ctx.tenant_id,
                        Order.owner_user_id == auth_ctx.user_id,
                    )
                )
            if target_order is None and state.get("order_id"):
                target_order = db.scalar(
                    select(Order).where(
                        Order.order_id == state["order_id"],
                        Order.tenant_id == auth_ctx.tenant_id,
                        Order.owner_user_id == auth_ctx.user_id,
                    )
                )
            if target_order is None:
                target_order = db.scalar(
                    select(Order)
                    .where(
                        Order.tenant_id == auth_ctx.tenant_id,
                        Order.owner_user_id == auth_ctx.user_id,
                    )
                    .order_by(Order.created_at.desc())
                )
            if target_order is not None:
                new_id = f"TKT-{uuid4().hex[:10].upper()}"
                ticket = stm.create_linked_ticket(
                    db,
                    ticket_id=new_id,
                    tenant_id=auth_ctx.tenant_id,
                    owner_user_id=auth_ctx.user_id,
                    order_id=target_order.order_id,
                    thread_id=thread_id,
                    action_type=ActionType.GENERAL_AFTER_SALES.value,
                    summary=latest_text[:120] or reason,
                    actor_type=ActorType.USER,
                    actor_id=auth_ctx.user_id,
                )
                ticket_id = ticket.ticket_id

        ticket_status = state.get("ticket_status")
        handoff_summary: dict[str, Any] | None = None
        if ticket is not None:
            current = TicketStatus(ticket.status)
            if current == TicketStatus.RESOLVED:
                # SPEC 4.2: RESOLVED must transition RESOLVED -> IN_PROGRESS -> ESCALATED.
                stm.transition(
                    db,
                    ticket,
                    TicketStatus.IN_PROGRESS,
                    actor_type=ActorType.USER,
                    actor_id=auth_ctx.user_id if auth_ctx else "user",
                    reason=f"User disputed / requested human handoff: {reason}",
                    action_type="REOPEN_FOR_ESCALATION",
                    risk_level=RiskLevel.L1,
                    decision_result=DecisionResult.EXECUTED,
                )
                current = TicketStatus.IN_PROGRESS

            if current not in {
                TicketStatus.ESCALATED,
                TicketStatus.CLOSED,
                TicketStatus.CANCELLED,
            }:
                stm.transition(
                    db,
                    ticket,
                    TicketStatus.ESCALATED,
                    actor_type=ActorType.SYSTEM,
                    actor_id="handoff_escalation",
                    reason=reason,
                    action_type="ESCALATE_TO_HUMAN",
                    risk_level=RiskLevel.L1,
                    decision_result=DecisionResult.ESCALATED,
                    metadata={"trigger_category": trigger},
                )
            handoff_summary = build_handoff_summary(
                db, ticket, trigger_category=trigger, reason=reason
            )
            ticket.handoff_summary = handoff_summary
            ticket_id = ticket.ticket_id
            ticket_status = ticket.status
            db.commit()

        turn_tool_trace: list[dict[str, Any]] = list(state.get("turn_tool_trace") or [])
        turn_tool_trace.append(
            {
                "tool_name": "handoff_escalation",
                "args": {"ticket_id": ticket_id, "trigger_category": trigger},
                "ok": ticket is not None,
                "error_code": None if ticket is not None else "NO_ORDER_TO_BIND",
                "risk_level": "L1",
                "execution_status": "ESCALATED",
                "message": reason,
                "data": handoff_summary,
            }
        )

        banner = build_system_fact_banner(
            ticket_id=ticket_id,
            ticket_status=ticket_status,
            last_tool_outcome="ESCALATED",
            allow_claim_completed=False,
            detail=f"工单已转人工接管（原因：{reason}），人工处理完成前不自动执行任何写操作。",
        )
        msg_text = (
            f"已为您升级转接人工客服处理（工单号：{ticket_id or '待建单'}，原因：{reason}）。"
            "目前尚未自动执行最终变更，人工接管期间您可以随时查询进度或补充留言。"
        )
        return {
            "ticket_id": ticket_id,
            "ticket_status": ticket_status,
            "last_tool_outcome": "ESCALATED",
            "allow_claim_completed": False,
            "system_fact_banner": banner,
            "turn_tool_trace": turn_tool_trace,
            "messages": [AIMessage(content=msg_text)],
        }

    def response_verifier(state: AgentGraphState, config: RunnableConfig) -> dict[str, Any]:
        configurable = config.get("configurable") or {}
        db: Session = configurable["db"]
        messages = state.get("messages", [])
        final_text = ""
        for m in reversed(messages):
            if isinstance(m, AIMessage):
                final_text = str(m.content)
                break

        safe_text, was_rewritten = verify_response_text(
            final_text,
            allow_claim_completed=bool(state.get("allow_claim_completed", False)),
            last_tool_outcome=str(state.get("last_tool_outcome", "NONE")),
            system_fact_banner=str(state.get("system_fact_banner", "")),
        )
        if was_rewritten:
            auth_ctx: UserAuthContext | None = configurable.get("auth_ctx")
            tenant_id = auth_ctx.tenant_id if auth_ctx else "system"
            actor_id = auth_ctx.user_id if auth_ctx else "response_verifier"
            write_audit_log(
                db,
                tenant_id=tenant_id,
                actor_type=ActorType.SYSTEM,
                actor_id=actor_id,
                ticket_id=state.get("ticket_id"),
                order_id=state.get("order_id"),
                action_type="OUTPUT_GUARD_REWRITE",
                decision_result=DecisionResult.DENIED,
                reason="Blocked premature completion claim (INV-03)",
            )
            db.commit()
            return {"messages": [AIMessage(content=safe_text)]}
        return {}

    builder = StateGraph(AgentGraphState)
    builder.add_node("guardrail_intake", guardrail_intake)
    builder.add_node("agent_planner", agent_planner)
    builder.add_node("deterministic_tool_executor", deterministic_tool_executor)
    builder.add_node("hitl_approval_gate", hitl_approval_gate)
    builder.add_node("post_approval_executor", post_approval_executor)
    builder.add_node("handoff_escalation", handoff_escalation)
    builder.add_node("response_verifier", response_verifier)

    builder.add_edge(START, "guardrail_intake")
    builder.add_conditional_edges(
        "guardrail_intake",
        route_after_intake,
        {"handoff_escalation": "handoff_escalation", "agent_planner": "agent_planner"},
    )
    builder.add_conditional_edges(
        "agent_planner",
        route_after_planner,
        {
            "response_verifier": "response_verifier",
            "handoff_escalation": "handoff_escalation",
            "deterministic_tool_executor": "deterministic_tool_executor",
        },
    )
    builder.add_conditional_edges(
        "deterministic_tool_executor",
        route_after_executor,
        {
            "hitl_approval_gate": "hitl_approval_gate",
            "handoff_escalation": "handoff_escalation",
            "agent_planner": "agent_planner",
        },
    )
    builder.add_edge("hitl_approval_gate", "post_approval_executor")
    builder.add_conditional_edges(
        "post_approval_executor",
        route_after_post_approval,
        {
            "agent_planner": "agent_planner",
            "handoff_escalation": "handoff_escalation",
            "response_verifier": "response_verifier",
        },
    )
    builder.add_edge("handoff_escalation", "response_verifier")
    builder.add_edge("response_verifier", END)

    return builder.compile(checkpointer=checkpointer)


class SupportOrchestrator:
    """Synchronous facade over LangGraph PostgresSaver, bypass routing, and operator HITL resume."""

    def __init__(
        self,
        *,
        llm: Any,
        checkpointer: Any,
        downstream: DeterministicDownstreamAdapter | None = None,
        extra_tools: tuple[BaseTool, ...] = (),
    ) -> None:
        self.llm = llm
        self.checkpointer = checkpointer
        self.downstream = downstream or DeterministicDownstreamAdapter()
        self.graph = build_support_graph(
            llm=llm, checkpointer=checkpointer, extra_tools=extra_tools
        )

    def _persist_message(
        self,
        db: Session,
        *,
        tenant_id: str,
        ticket_id: str | None,
        sender_type: MessageSenderType,
        sender_id: str,
        content: str,
    ) -> None:
        if ticket_id is None:
            return
        db.add(
            TicketMessage(
                tenant_id=tenant_id,
                ticket_id=ticket_id,
                sender_type=sender_type.value,
                sender_id=sender_id,
                content=content,
                created_at=datetime.now(UTC),
            )
        )
        db.commit()

    def _find_active_ticket(
        self,
        db: Session,
        auth_ctx: UserAuthContext,
        *,
        thread_id: str,
        ticket_id: str | None,
    ) -> Ticket | None:
        if ticket_id is not None:
            return db.scalar(
                select(Ticket).where(
                    Ticket.ticket_id == ticket_id,
                    Ticket.tenant_id == auth_ctx.tenant_id,
                    Ticket.owner_user_id == auth_ctx.user_id,
                )
            )
        return db.scalar(
            select(Ticket)
            .where(
                Ticket.thread_id == thread_id,
                Ticket.tenant_id == auth_ctx.tenant_id,
                Ticket.owner_user_id == auth_ctx.user_id,
                Ticket.status.notin_([TicketStatus.CLOSED.value, TicketStatus.CANCELLED.value]),
            )
            .order_by(Ticket.created_at.desc())
        )

    def _llm_mode_name(self) -> str:
        cls_name = type(self.llm).__name__
        if cls_name == "RuleBasedDemoLLM":
            return "LOCAL_RULE_FALLBACK"
        model_name = getattr(self.llm, "model_name", None)
        if model_name:
            return f"{cls_name} ({model_name})"
        return cls_name

    def handle_user_message(
        self,
        db: Session,
        auth_ctx: UserAuthContext,
        *,
        thread_id: str,
        user_message: str,
        ticket_id: str | None = None,
        message_seq: str | None = None,
    ) -> dict[str, Any]:
        seq = message_seq or uuid4().hex
        chat_sess = ensure_user_session(
            db, auth_ctx, thread_id=thread_id, initial_message=user_message
        )

        # Inspect checkpoint state on the base thread to respect multi-order focus decoupling
        # (e.g. previous turn queried a different order that has no ticket yet).
        ckpt_order_id: str | None = None
        ckpt_ticket_id: str | None = None
        try:
            snap = self.graph.get_state({"configurable": {"thread_id": thread_id}})
            vals = snap.values if snap and isinstance(snap.values, dict) else {}
            if vals.get("order_id"):
                ckpt_order_id = str(vals["order_id"])
            if vals.get("ticket_id"):
                ckpt_ticket_id = str(vals["ticket_id"])
        except Exception:
            ckpt_order_id = None
            ckpt_ticket_id = None

        focus_decoupled = (
            ticket_id is None and ckpt_order_id is not None and ckpt_ticket_id is None
        )

        if focus_decoupled:
            active_ticket: Ticket | None = None
        else:
            active_ticket = self._find_active_ticket(
                db,
                auth_ctx,
                thread_id=thread_id,
                ticket_id=ticket_id or chat_sess.active_ticket_id,
            )

        # Multi-order context switching: if user explicitly references a DIFFERENT order_id
        # than the currently bound ticket, switch to that order's active ticket (or start fresh)
        # using an isolated per-order thread_id so existing interrupted/resolved tickets stay safe.
        effective_thread_id = thread_id
        order_match = ORDER_REF_RE.search(user_message)
        if order_match is not None:
            mentioned_order_id = order_match.group(1)
            if active_ticket is not None and active_ticket.order_id != mentioned_order_id:
                existing_for_order = db.scalar(
                    select(Ticket)
                    .where(
                        Ticket.tenant_id == auth_ctx.tenant_id,
                        Ticket.owner_user_id == auth_ctx.user_id,
                        Ticket.order_id == mentioned_order_id,
                        Ticket.status.notin_(
                            [TicketStatus.CLOSED.value, TicketStatus.CANCELLED.value]
                        ),
                    )
                    .order_by(Ticket.created_at.desc())
                )
                active_ticket = existing_for_order
                focus_decoupled = existing_for_order is None
                ckpt_order_id = mentioned_order_id
                effective_thread_id = (
                    existing_for_order.thread_id
                    if existing_for_order is not None
                    else f"{thread_id}:{mentioned_order_id}"
                )

        append_chat_message(
            db,
            session=chat_sess,
            role="user",
            content=user_message,
            ticket_id=active_ticket.ticket_id if active_ticket else None,
        )
        db.commit()

        runnable_cfg: RunnableConfig = {
            "configurable": {
                "thread_id": effective_thread_id,
                "db": db,
                "auth_ctx": auth_ctx,
                "message_seq": seq,
                "downstream": self.downstream,
            }
        }

        # Pending-approval bypass: never corrupt the LangGraph interrupt on read-only status checks!
        if (
            active_ticket is not None
            and active_ticket.status == TicketStatus.PENDING_APPROVAL.value
        ):
            self._persist_message(
                db,
                tenant_id=auth_ctx.tenant_id,
                ticket_id=active_ticket.ticket_id,
                sender_type=MessageSenderType.USER,
                sender_id=auth_ctx.user_id,
                content=user_message,
            )
            pending = db.scalar(
                select(ApprovalRequest).where(
                    ApprovalRequest.ticket_id == active_ticket.ticket_id,
                    ApprovalRequest.status == ApprovalStatus.PENDING.value,
                )
            )
            if USER_CANCEL_RE.search(user_message):
                cancel_res = cancel_ticket_by_user.invoke(
                    {"ticket_id": active_ticket.ticket_id, "reason": user_message},
                    config=runnable_cfg,
                )
                if cancel_res.get("ok"):
                    self.graph.invoke(
                        Command(
                            resume={
                                "decision": "CANCELLED_BY_USER",
                                "reason": user_message,
                                "approval_id": str(pending.approval_id) if pending else "",
                            }
                        ),
                        config=runnable_cfg,
                    )
                    reply = f"已为您撤销工单 {active_ticket.ticket_id}，在途审批单已同步作废。"
                    self._persist_message(
                        db,
                        tenant_id=auth_ctx.tenant_id,
                        ticket_id=active_ticket.ticket_id,
                        sender_type=MessageSenderType.AGENT,
                        sender_id="support_agent",
                        content=reply,
                    )
                    cancel_trace = [
                        {
                            "tool_name": "cancel_ticket_by_user",
                            "args": {"ticket_id": active_ticket.ticket_id},
                            "ok": True,
                            "risk_level": "L1",
                            "execution_status": "CANCELLED",
                            "message": "已撤单并作废在途审批单",
                        }
                    ]
                    append_chat_message(
                        db,
                        session=chat_sess,
                        role="agent",
                        content=reply,
                        ticket_id=active_ticket.ticket_id,
                        tool_trace=cancel_trace,
                        llm_mode=self._llm_mode_name(),
                    )
                    db.commit()
                    return {
                        "reply": reply,
                        "ticket_id": active_ticket.ticket_id,
                        "status": TicketStatus.CANCELLED.value,
                        "approval_id": None,
                        "interrupted": False,
                        "tool_trace": cancel_trace,
                        "llm_mode": self._llm_mode_name(),
                        "focused_order_id": active_ticket.order_id,
                        "session_tickets": list_session_tickets(
                            db, auth_ctx, thread_id=thread_id
                        ),
                    }

            reply = (
                f"您的工单 {active_ticket.ticket_id} 目前处于人工审批中"
                f"（审批单号：{pending.approval_id if pending else '处理中'}），尚未执行最终变更。"
                "如需撤销请直接告知“撤单”。"
            )
            self._persist_message(
                db,
                tenant_id=auth_ctx.tenant_id,
                ticket_id=active_ticket.ticket_id,
                sender_type=MessageSenderType.AGENT,
                sender_id="support_agent",
                content=reply,
            )
            bypass_trace = [
                {
                    "tool_name": "pending_approval_bypass_status",
                    "args": {"ticket_id": active_ticket.ticket_id},
                    "ok": True,
                    "risk_level": "L0",
                    "execution_status": "PENDING_APPROVAL",
                    "message": "只读旁路查进度（保持审批中断点完整）",
                }
            ]
            append_chat_message(
                db,
                session=chat_sess,
                role="agent",
                content=reply,
                ticket_id=active_ticket.ticket_id,
                tool_trace=bypass_trace,
                llm_mode=self._llm_mode_name(),
            )
            db.commit()
            return {
                "reply": reply,
                "ticket_id": active_ticket.ticket_id,
                "status": TicketStatus.PENDING_APPROVAL.value,
                "approval_id": str(pending.approval_id) if pending else None,
                "interrupted": True,
                "tool_trace": bypass_trace,
                "llm_mode": self._llm_mode_name(),
                "focused_order_id": active_ticket.order_id,
                "session_tickets": list_session_tickets(db, auth_ctx, thread_id=thread_id),
            }

        # Escalated isolation bypass (REQ-STM-07, INV-06): record message only, zero writes!
        if active_ticket is not None and active_ticket.status == TicketStatus.ESCALATED.value:
            append_ticket_message.invoke(
                {"ticket_id": active_ticket.ticket_id, "content": user_message},
                config=runnable_cfg,
            )
            reply = (
                f"您的工单 {active_ticket.ticket_id} 已由人工客服接管，已为您记录最新补充留言。"
                "人工客服处理前系统不会自动执行变更，请耐心等待人工跟进。"
            )
            self._persist_message(
                db,
                tenant_id=auth_ctx.tenant_id,
                ticket_id=active_ticket.ticket_id,
                sender_type=MessageSenderType.AGENT,
                sender_id="support_agent",
                content=reply,
            )
            esc_trace = [
                {
                    "tool_name": "append_ticket_message",
                    "args": {"ticket_id": active_ticket.ticket_id},
                    "ok": True,
                    "risk_level": "L1",
                    "execution_status": "ESCALATED",
                    "message": "人工接管隔离态：仅记录用户留言",
                }
            ]
            append_chat_message(
                db,
                session=chat_sess,
                role="agent",
                content=reply,
                ticket_id=active_ticket.ticket_id,
                tool_trace=esc_trace,
                llm_mode=self._llm_mode_name(),
            )
            db.commit()
            return {
                "reply": reply,
                "ticket_id": active_ticket.ticket_id,
                "status": TicketStatus.ESCALATED.value,
                "approval_id": None,
                "interrupted": False,
                "tool_trace": esc_trace,
                "llm_mode": self._llm_mode_name(),
                "focused_order_id": active_ticket.order_id,
                "session_tickets": list_session_tickets(db, auth_ctx, thread_id=thread_id),
            }

        # Normal synchronous LangGraph execution.
        input_state: AgentGraphState = {
            "messages": [HumanMessage(content=user_message)],
            "ticket_id": active_ticket.ticket_id if active_ticket else None,
        }
        if active_ticket is None and focus_decoupled and ckpt_order_id is not None:
            input_state["order_id"] = ckpt_order_id
            input_state["ticket_bound_order_id"] = None

        result = self.graph.invoke(input_state, config=runnable_cfg)
        tool_trace = list(result.get("turn_tool_trace") or [])

        if "ticket_id" in result:
            resolved_ticket_id = result.get("ticket_id")
        else:
            resolved_ticket_id = active_ticket.ticket_id if active_ticket else None
        focused_order_id = result.get("order_id")
        clear_active = resolved_ticket_id is None and focused_order_id is not None

        if resolved_ticket_id is not None:
            self._persist_message(
                db,
                tenant_id=auth_ctx.tenant_id,
                ticket_id=resolved_ticket_id,
                sender_type=MessageSenderType.USER,
                sender_id=auth_ctx.user_id,
                content=user_message,
            )

        interrupts = result.get("__interrupt__")
        if interrupts:
            pending_id = result.get("pending_approval_id")
            risk_reasons: list[str] = []
            if resolved_ticket_id is not None:
                p = db.scalar(
                    select(ApprovalRequest).where(
                        ApprovalRequest.ticket_id == resolved_ticket_id,
                        ApprovalRequest.status == ApprovalStatus.PENDING.value,
                    )
                )
                if p is not None:
                    pending_id = str(p.approval_id)
                    risk_reasons = list(p.risk_reasons or [])
            reason_desc = f"，触发规则：{', '.join(risk_reasons)}" if risk_reasons else ""
            reply = (
                f"您的申请已触发 L2 高风险风控并提交人工审批（工单号：{resolved_ticket_id}，"
                f"审批单号：{pending_id}{reason_desc}）。\n"
                "目前尚未执行最终变更或退款，请在右侧“人工审批与接管工单台”完成审批；"
                "等待期间您也可随时查询进度或回复“撤单”主动取消。"
            )
            self._persist_message(
                db,
                tenant_id=auth_ctx.tenant_id,
                ticket_id=resolved_ticket_id,
                sender_type=MessageSenderType.AGENT,
                sender_id="support_agent",
                content=reply,
            )
            append_chat_message(
                db,
                session=chat_sess,
                role="agent",
                content=reply,
                ticket_id=resolved_ticket_id,
                tool_trace=tool_trace,
                llm_mode=self._llm_mode_name(),
            )
            db.commit()
            return {
                "reply": reply,
                "ticket_id": resolved_ticket_id,
                "status": TicketStatus.PENDING_APPROVAL.value,
                "approval_id": pending_id,
                "interrupted": True,
                "tool_trace": tool_trace,
                "llm_mode": self._llm_mode_name(),
                "focused_order_id": focused_order_id,
                "session_tickets": list_session_tickets(db, auth_ctx, thread_id=thread_id),
            }

        reply_text = ""
        for msg in reversed(result.get("messages", [])):
            if isinstance(msg, AIMessage) and msg.content:
                reply_text = str(msg.content)
                break
        if not reply_text:
            reply_text = "已收到您的消息，请问还有什么可以帮您？"

        self._persist_message(
            db,
            tenant_id=auth_ctx.tenant_id,
            ticket_id=resolved_ticket_id,
            sender_type=MessageSenderType.AGENT,
            sender_id="support_agent",
            content=reply_text,
        )
        append_chat_message(
            db,
            session=chat_sess,
            role="agent",
            content=reply_text,
            ticket_id=resolved_ticket_id,
            tool_trace=tool_trace,
            llm_mode=self._llm_mode_name(),
            clear_active_ticket=clear_active,
        )
        db.commit()
        current_status = result.get("ticket_status")
        if resolved_ticket_id is not None:
            tkt = db.get(Ticket, resolved_ticket_id)
            if tkt is not None:
                current_status = tkt.status
        return {
            "reply": reply_text,
            "ticket_id": resolved_ticket_id,
            "status": current_status,
            "approval_id": None,
            "interrupted": False,
            "tool_trace": tool_trace,
            "llm_mode": self._llm_mode_name(),
            "focused_order_id": focused_order_id,
            "session_tickets": list_session_tickets(db, auth_ctx, thread_id=thread_id),
        }

    def decide_approval(
        self,
        db: Session,
        op_ctx: OperatorAuthContext,
        *,
        approval_id: str,
        decision: Literal["APPROVED", "REJECTED"],
        reason: str,
    ) -> dict[str, Any]:
        try:
            approval_uuid = UUID(approval_id)
        except ValueError as exc:
            raise ApprovalNotFoundError("Invalid approval_id") from exc

        approval = db.scalar(
            select(ApprovalRequest)
            .where(
                ApprovalRequest.approval_id == approval_uuid,
                ApprovalRequest.tenant_id == op_ctx.tenant_id,
            )
            .with_for_update()
        )
        if approval is None:
            raise ApprovalNotFoundError("Approval request not found")

        ticket = db.get(Ticket, approval.ticket_id)
        if ticket is None:
            raise ApprovalNotFoundError("Ticket not found for approval")

        # INV-04 & REQ-AUTH-06: separation of duties (forbid self-approval).
        if op_ctx.operator_id == ticket.owner_user_id:
            write_audit_log(
                db,
                tenant_id=op_ctx.tenant_id,
                actor_type=ActorType.HUMAN_OPERATOR,
                actor_id=op_ctx.operator_id,
                ticket_id=ticket.ticket_id,
                order_id=ticket.order_id,
                action_type="APPROVAL_DECISION",
                idempotency_key=approval.idempotency_key,
                from_state=ticket.status,
                to_state=ticket.status,
                risk_level=RiskLevel.L2,
                decision_result=DecisionResult.DENIED,
                reason="Self-approval forbidden (approver_id == ticket.owner_user_id)",
            )
            db.commit()
            raise SelfApprovalForbiddenError("禁止自提自批：审批人不能与工单所属用户相同")

        if approval.status != ApprovalStatus.PENDING.value:
            raise ApprovalConflictError(f"审批单当前状态为 {approval.status}，不可重复裁决")

        approval.approver_id = op_ctx.operator_id
        approval.decision_reason = reason
        approval.decided_at = datetime.now(UTC)
        write_audit_log(
            db,
            tenant_id=op_ctx.tenant_id,
            actor_type=ActorType.HUMAN_OPERATOR,
            actor_id=op_ctx.operator_id,
            ticket_id=ticket.ticket_id,
            order_id=ticket.order_id,
            action_type=f"APPROVAL_{decision}",
            idempotency_key=approval.idempotency_key,
            from_state=ticket.status,
            to_state=ticket.status,
            risk_level=RiskLevel.L2,
            decision_result=(
                DecisionResult.ALLOWED if decision == "APPROVED" else DecisionResult.DENIED
            ),
            reason=reason,
            metadata={"approval_id": str(approval.approval_id)},
        )
        db.commit()

        # Resume interrupted LangGraph thread synchronously with operator decision.
        resume_cfg: RunnableConfig = {
            "configurable": {
                "thread_id": approval.thread_id,
                "db": db,
                "downstream": self.downstream,
            }
        }
        resumed = self.graph.invoke(
            Command(
                resume={
                    "approval_id": str(approval.approval_id),
                    "decision": decision,
                    "operator_id": op_ctx.operator_id,
                    "reason": reason,
                }
            ),
            config=resume_cfg,
        )

        notification = ""
        for msg in reversed(resumed.get("messages", [])):
            if isinstance(msg, AIMessage) and msg.content:
                notification = str(msg.content)
                break
        if notification:
            self._persist_message(
                db,
                tenant_id=op_ctx.tenant_id,
                ticket_id=ticket.ticket_id,
                sender_type=MessageSenderType.AGENT,
                sender_id="support_agent",
                content=notification,
            )
            sync_ticket_event_to_chat(
                db,
                ticket,
                role="agent",
                content=f"[审批结果通知] {notification}",
            )
            db.commit()

        db.refresh(approval)
        db.refresh(ticket)
        return {
            "approval_id": str(approval.approval_id),
            "approval_status": approval.status,
            "ticket_id": ticket.ticket_id,
            "ticket_status": ticket.status,
            "notification": notification,
        }
