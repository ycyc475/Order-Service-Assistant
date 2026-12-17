"""Synchronous LLM factory with rich local rule-based fallback when LLM_API_KEY is unset."""

from __future__ import annotations

import json
import re
from typing import Any
from uuid import uuid4

from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, SystemMessage, ToolMessage
from langchain_openai import ChatOpenAI
from pydantic import SecretStr

from support_agent.config import get_settings

_ORDER_ID_RE = re.compile(r"\b(ORD-[A-Za-z0-9_-]+)\b")
_AMOUNT_RE = re.compile(r"(\d+(?:\.\d{1,2})?)\s*元")
_LIST_ORDERS_RE = re.compile(r"(所有订单|全部订单|我的订单|订单列表|查一下订单|有哪些订单)")
_WRITE_INTENT_RE = re.compile(r"(退款|退货|退了|退掉|改地址|改址|修改地址|催单|催一下)")
_PRODUCT_PHRASE_RE = re.compile(
    r"(?:我买的|买的|把|那件|那个|这件|这个|我的)([\u4e00-\u9fa5A-Za-z0-9]{2,12}?)"
    r"(?:现在|目前|发货|到了|到哪|退|改|催|怎么样|什么情况|状态|物流|吗|了|$)"
)

_ORDER_STATUS_ZH: dict[str, str] = {
    "UNSHIPPED": "未发货",
    "SHIPPED": "已发货（运输中）",
    "DELIVERED": "已签收",
    "CANCELLED": "已取消",
    "REFUNDED": "已全额退款",
}


def _format_items_brief(items: list[dict[str, Any]] | None) -> str:
    if not items:
        return "（未登记商品明细）"
    parts = []
    for item in items:
        name = str(item.get("name", ""))
        spec = str(item.get("spec", ""))
        qty = item.get("quantity", 1)
        if spec:
            parts.append(f"{name}（{spec}）×{qty}")
        else:
            parts.append(f"{name}×{qty}")
    return "、".join(parts)


def _format_tool_response(
    tool_name: str, payload: dict[str, Any], user_text: str = ""
) -> str:
    """Turn structured tool JSON into a rich, factual user-facing summary."""
    ok = bool(payload.get("ok"))
    error_code = payload.get("error_code")
    message = str(payload.get("message") or "")
    data = payload.get("data")

    if not ok:
        if error_code == "RESOURCE_NOT_FOUND":
            return (
                "当前账号名下未查到该订单或工单记录（为保护隐私不展示任何非本人订单信息）。\n"
                "如果是替他人代办，请由订单本人登录发起，或回复“转人工”进行线下身份核验。"
            )
        return f"未能完成操作（原因：{message or error_code}）。如需协助可更换诉求或回复“转人工”。"

    if tool_name == "list_my_orders" and isinstance(data, list):
        if not data:
            return "当前账号名下暂无订单记录。"
        lines = []
        for o in data:
            raw_status = str(o.get("order_status"))
            status_zh = _ORDER_STATUS_ZH.get(raw_status, raw_status)
            items_txt = _format_items_brief(o.get("items"))
            lines.append(
                f"• {o.get('order_id')} | {items_txt} | {status_zh} | "
                f"实付 ¥{o.get('paid_amount')}（可退 ¥{o.get('refundable_balance')}）"
            )
        return f"为您查到本人名下共 {len(data)} 笔订单：\n" + "\n".join(lines)

    if tool_name == "search_my_orders" and isinstance(data, dict):
        keyword = str(data.get("keyword", ""))
        match_count = int(data.get("match_count", 0))
        orders = data.get("orders") or []
        if match_count == 0:
            return (
                f"在您本人名下未检索到包含“{keyword}”的订单。"
                "您可以回复“查看我的所有订单”核对完整订单列表。"
            )
        if match_count > 1:
            lines = []
            for o in orders:
                raw_status = str(o.get("order_status"))
                status_zh = _ORDER_STATUS_ZH.get(raw_status, raw_status)
                items_txt = _format_items_brief(o.get("items"))
                oid = o.get("order_id")
                paid_amt = o.get("paid_amount")
                lines.append(f"• {oid} | {items_txt} | {status_zh} | 实付 ¥{paid_amt}")
            return (
                f"按关键词“{keyword}”匹配到 {match_count} 笔订单，"
                "请确认您要处理或查询哪一笔（请回复具体订单号）：\n"
                + "\n".join(lines)
            )
        # Unique match (match_count == 1).
        o = orders[0]
        raw_status = str(o.get("order_status"))
        status_zh = _ORDER_STATUS_ZH.get(raw_status, raw_status)
        items_txt = _format_items_brief(o.get("items"))
        oid = o.get("order_id")
        paid_amt = o.get("paid_amount")
        bal_amt = o.get("refundable_balance")
        if _WRITE_INTENT_RE.search(user_text):
            return (
                f"为您检索到 1 笔匹配“{keyword}”的订单：\n"
                f"• 订单号：{oid}\n"
                f"• 商品：{items_txt}\n"
                f"• 状态：{status_zh} | 实付：¥{paid_amt} | 可退余额：¥{bal_amt}\n"
                f"为防止误操作，请确认是否针对订单 {oid} 执行该售后操作"
                "（确认请回复订单号及具体诉求）。"
            )
        return (
            f"为您查到“{keyword}”对应订单 {o.get('order_id')} 的实时情况：\n"
            f"• 商品：{items_txt}\n"
            f"• 订单状态：{status_zh}\n"
            f"• 实付金额：¥{o.get('paid_amount')} | 可退余额：¥{o.get('refundable_balance')}"
        )

    if tool_name == "get_order_detail" and isinstance(data, dict):
        raw_status = str(data.get("order_status"))
        status_zh = _ORDER_STATUS_ZH.get(raw_status, raw_status)
        addr = data.get("shipping_address") or {}
        addr_str = " ".join(
            str(addr.get(k, "")).strip()
            for k in ("province", "city", "district", "detail_address", "detail")
            if addr.get(k)
        )
        recipient = addr.get("recipient_name") or "未登记"
        risk_str = "是（存在风控标记）" if data.get("risk_flagged") else "否（正常）"
        pending_amt = data.get("pending_refund_amount")
        balance_amt = data.get("refundable_balance")
        items_txt = _format_items_brief(data.get("items"))
        return (
            f"已为您查到订单 {data.get('order_id')} 的实时详情：\n"
            f"• 商品明细：{items_txt}\n"
            f"• 订单状态：{status_zh}\n"
            f"• 实付金额：¥{data.get('paid_amount')} | 已退：¥{data.get('refunded_amount')} | "
            f"审批冻结中：¥{pending_amt} | 可退余额：¥{balance_amt}\n"
            f"• 风控标记：{risk_str}\n"
            f"• 收货信息：{recipient} · {addr_str or '暂无地址'}"
        )

    if tool_name == "get_logistics_tracking" and isinstance(data, dict):
        raw_status = str(data.get("order_status"))
        status_zh = _ORDER_STATUS_ZH.get(raw_status, raw_status)
        events = data.get("events") or []
        events_lines = (
            "\n".join(f"  - [{e.get('time', '')}] {e.get('desc', '')}" for e in events)
            if events
            else "  - 暂无物流轨迹记录"
        )
        exp_zh = "已催单" if data.get("expedited") else "未催单"
        return (
            f"订单 {data.get('order_id')} 物流信息如下：\n"
            f"• 订单状态：{status_zh} | 承运商：{data.get('carrier') or '未知'} | "
            f"运单号：{data.get('tracking_no') or '暂无'} | 催单状态：{exp_zh}\n"
            f"• 物流轨迹：\n{events_lines}"
        )

    if tool_name == "list_my_tickets" and isinstance(data, list):
        if not data:
            return "当前账号名下暂无售后工单记录。"
        lines = [
            f"• {t.get('ticket_id')} | 订单 {t.get('order_id')} | "
            f"{t.get('action_type')} | 状态：{t.get('status')} | {t.get('summary')}"
            for t in data[:10]
        ]
        return "您名下的售后工单如下：\n" + "\n".join(lines)

    if tool_name == "get_after_sales_policy" and isinstance(data, dict):
        wait_h = data.get("waiting_user_timeout_hours")
        app_h = data.get("approval_timeout_hours")
        close_h = data.get("resolved_auto_close_hours")
        return (
            f"售后政策说明（主题：{data.get('topic')}）：\n"
            f"• {data.get('summary')}\n"
            f"• L1 自动退款限额：单笔 ≤ ¥{data.get('l1_refund_amount_limit')}，"
            f"近 30 天 ≤ {data.get('l1_refund_count_30d_limit')} 次\n"
            f"• 超时规则：等待补充 {wait_h}h / 审批 {app_h}h / 自动归档 {close_h}h"
        )

    if tool_name == "request_refund" and isinstance(data, dict):
        replay_note = "（命中跨轮次幂等重放，未重复扣款）" if data.get("replayed") else ""
        ref_amt = data.get("refunded_amount")
        tot_amt = data.get("total_refunded")
        return (
            f"小额退款已按 {data.get('risk_level')} 自动执行并落库{replay_note}：\n"
            f"• 工单号：{data.get('ticket_id')} | 订单号：{data.get('order_id')}\n"
            f"• 本次退款：¥{ref_amt} | 累计已退：¥{tot_amt}\n"
            f"• 下游流水号：{data.get('downstream_ref_id')}\n"
            "工单已进入 RESOLVED 状态，请在 48 小时内点击“确认已解决”或提出异议。"
        )

    if tool_name == "expedite_logistics" and isinstance(data, dict):
        return (
            f"物流催单已按 {data.get('risk_level')} 自动执行并落库：\n"
            f"• 工单号：{data.get('ticket_id')} | 订单号：{data.get('order_id')}\n"
            f"• 催单流水号：{data.get('downstream_ref_id')}\n"
            "工单已进入 RESOLVED 状态，请在 48 小时内确认解决。"
        )

    if tool_name == "modify_shipping_address" and isinstance(data, dict):
        addr = data.get("shipping_address") or {}
        return (
            f"收货地址已按 {data.get('risk_level')} 自动修改并落库：\n"
            f"• 工单号：{data.get('ticket_id')} | 订单号：{data.get('order_id')}\n"
            f"• 新收货人：{addr.get('recipient_name', '')} | 新地址：{addr.get('city', '')} "
            f"{addr.get('detail_address', '')}\n"
            f"• 改址流水号：{data.get('downstream_ref_id')}"
        )

    return message or "已完成处理，请查看最新工单状态。"


def _extract_product_keyword(text: str) -> str | None:
    match = _PRODUCT_PHRASE_RE.search(text)
    if match:
        candidate = match.group(1).strip()
        if candidate and candidate not in {"订单", "东西", "商品", "快递", "物流"}:
            return candidate
    return None


class RuleBasedDemoLLM:
    """Zero-key deterministic fallback LLM for local interactive UI demos."""

    def __init__(self) -> None:
        self._bound_tools: set[str] = set()

    def bind_tools(self, tools: list[Any]) -> RuleBasedDemoLLM:
        clone = RuleBasedDemoLLM()
        clone._bound_tools = {getattr(t, "name", str(t)) for t in tools}
        return clone

    def invoke(self, messages: list[BaseMessage]) -> AIMessage:
        # Respect resume_notify_only (tools=[]): emit pure factual text without tool calls.
        if not self._bound_tools:
            fact = ""
            for m in messages:
                if isinstance(m, SystemMessage) and "[SYSTEM FACT]" in str(m.content):
                    fact = str(m.content)
            detail = fact.split("detail=")[-1] if "detail=" in fact else "请查看最新工单状态"
            return AIMessage(
                content=(
                    f"您好，审批/复核结果已更新（{detail}）。"
                    "当前尚未执行最终变更，您可以补充说明、选择其他合规方案、申请转人工或撤单。"
                )
            )

        user_text = self._latest_user_text(messages)
        last_msg = messages[-1]
        if isinstance(last_msg, ToolMessage):
            try:
                payload = json.loads(str(last_msg.content))
            except Exception:
                payload = {}
            data = payload.get("data") or {}
            # Multi-step chaining: after creating/reusing a ticket, invoke the actual write action.
            if last_msg.name == "create_after_sales_ticket" and payload.get("ok"):
                ticket_id = data.get("ticket_id")
                order_id = data.get("order_id")
                action_type = data.get("action_type")
                if action_type == "REFUND" and "request_refund" in self._bound_tools:
                    amt_match = _AMOUNT_RE.search(user_text)
                    amt = amt_match.group(1) if amt_match else "30.00"
                    return AIMessage(
                        content="",
                        tool_calls=[
                            {
                                "id": f"demo-{uuid4().hex[:8]}",
                                "name": "request_refund",
                                "args": {
                                    "ticket_id": ticket_id,
                                    "order_id": order_id,
                                    "amount": amt,
                                    "reason": user_text[:80],
                                },
                            }
                        ],
                    )
                if (
                    action_type == "EXPEDITE_LOGISTICS"
                    and "expedite_logistics" in self._bound_tools
                ):
                    return AIMessage(
                        content="",
                        tool_calls=[
                            {
                                "id": f"demo-{uuid4().hex[:8]}",
                                "name": "expedite_logistics",
                                "args": {
                                    "ticket_id": ticket_id,
                                    "order_id": order_id,
                                    "reason": user_text[:80],
                                },
                            }
                        ],
                    )
                if (
                    action_type == "MODIFY_ADDRESS"
                    and "modify_shipping_address" in self._bound_tools
                ):
                    return AIMessage(
                        content="",
                        tool_calls=[
                            {
                                "id": f"demo-{uuid4().hex[:8]}",
                                "name": "modify_shipping_address",
                                "args": {
                                    "ticket_id": ticket_id,
                                    "order_id": order_id,
                                    "recipient_name": "张三",
                                    "phone": "13800138000",
                                    "province": "上海市",
                                    "city": "上海市",
                                    "district": "徐汇区",
                                    "detail_address": "漕河泾新地址 66 号",
                                },
                            }
                        ],
                    )
            return AIMessage(
                content=_format_tool_response(str(last_msg.name or ""), payload, user_text)
            )

        order_match = _ORDER_ID_RE.search(user_text)
        order_id = order_match.group(1) if order_match else None

        if (
            not order_id
            and _LIST_ORDERS_RE.search(user_text)
            and "list_my_orders" in self._bound_tools
        ):
            return AIMessage(
                content="",
                tool_calls=[
                    {"id": f"demo-{uuid4().hex[:8]}", "name": "list_my_orders", "args": {}}
                ],
            )

        if not order_id and "search_my_orders" in self._bound_tools:
            kw = _extract_product_keyword(user_text)
            if kw:
                return AIMessage(
                    content="",
                    tool_calls=[
                        {
                            "id": f"demo-{uuid4().hex[:8]}",
                            "name": "search_my_orders",
                            "args": {"keyword": kw},
                        }
                    ],
                )

        if "政策" in user_text and "get_after_sales_policy" in self._bound_tools:
            topic = "refund" if "退" in user_text else "general"
            return AIMessage(
                content="",
                tool_calls=[
                    {
                        "id": f"demo-{uuid4().hex[:8]}",
                        "name": "get_after_sales_policy",
                        "args": {"topic": topic},
                    }
                ],
            )
        if (
            ("工单" in user_text or "进度" in user_text)
            and not order_id
            and "list_my_tickets" in self._bound_tools
        ):
            return AIMessage(
                content="",
                tool_calls=[
                    {
                        "id": f"demo-{uuid4().hex[:8]}",
                        "name": "list_my_tickets",
                        "args": {},
                    }
                ],
            )
        if order_id and "退" in user_text and "create_after_sales_ticket" in self._bound_tools:
            return AIMessage(
                content="",
                tool_calls=[
                    {
                        "id": f"demo-{uuid4().hex[:8]}",
                        "name": "create_after_sales_ticket",
                        "args": {
                            "order_id": order_id,
                            "action_type": "REFUND",
                            "summary": user_text[:100],
                        },
                    }
                ],
            )
        if (
            order_id
            and ("改址" in user_text or "改地址" in user_text)
            and "create_after_sales_ticket" in self._bound_tools
        ):
            return AIMessage(
                content="",
                tool_calls=[
                    {
                        "id": f"demo-{uuid4().hex[:8]}",
                        "name": "create_after_sales_ticket",
                        "args": {
                            "order_id": order_id,
                            "action_type": "MODIFY_ADDRESS",
                            "summary": user_text[:100],
                        },
                    }
                ],
            )
        if order_id and "催" in user_text and "create_after_sales_ticket" in self._bound_tools:
            return AIMessage(
                content="",
                tool_calls=[
                    {
                        "id": f"demo-{uuid4().hex[:8]}",
                        "name": "create_after_sales_ticket",
                        "args": {
                            "order_id": order_id,
                            "action_type": "EXPEDITE_LOGISTICS",
                            "summary": user_text[:100],
                        },
                    }
                ],
            )
        if order_id and "物流" in user_text and "get_logistics_tracking" in self._bound_tools:
            return AIMessage(
                content="",
                tool_calls=[
                    {
                        "id": f"demo-{uuid4().hex[:8]}",
                        "name": "get_logistics_tracking",
                        "args": {"order_id": order_id},
                    }
                ],
            )
        if order_id and "get_order_detail" in self._bound_tools:
            return AIMessage(
                content="",
                tool_calls=[
                    {
                        "id": f"demo-{uuid4().hex[:8]}",
                        "name": "get_order_detail",
                        "args": {"order_id": order_id},
                    }
                ],
            )
        return AIMessage(
            content=(
                "您好！您可以直接说“查看我的所有订单”，或用商品名称查询（如“我买的羽绒服发货了吗？”），"
                "也可以直接提供订单号发起退款、改地址或物流催单。"
            )
        )

    @staticmethod
    def _latest_user_text(messages: list[BaseMessage]) -> str:
        for m in reversed(messages):
            if isinstance(m, HumanMessage):
                return str(m.content)
        return ""


def create_default_llm() -> Any:
    settings = get_settings()
    api_key = settings.llm_api_key or settings.dashscope_api_key
    if api_key:
        extra_body: dict[str, Any] | None = (
            {"enable_thinking": False} if "qwen" in settings.llm_model.lower() else None
        )
        return ChatOpenAI(
            model=settings.llm_model,
            api_key=SecretStr(api_key),
            base_url=settings.llm_api_base,
            temperature=0,
            extra_body=extra_body,
        )
    return RuleBasedDemoLLM()
