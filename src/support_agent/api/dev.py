"""Development-only seed endpoint gated strictly by ENABLE_DEV_SEED=true (no dev/token bypass)."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.orm import Session

from support_agent.agent.sessions import push_order_notification_to_user
from support_agent.audit.logger import write_audit_log
from support_agent.auth.context import OperatorAuthContext
from support_agent.auth.dependencies import get_operator_auth_context
from support_agent.auth.passwords import hash_password
from support_agent.db.session import get_db
from support_agent.models.enums import (
    ActionType,
    ActorType,
    DecisionResult,
    OrderStatus,
    RiskLevel,
    TicketStatus,
)
from support_agent.models.tables import Account, Order, TenantRiskPolicy, Ticket
from support_agent.state_machine.engine import TicketStateMachine

dev_router = APIRouter(prefix="/api/v1/dev", tags=["dev"])

_DEMO_SEED_PASSWORD = "demo-password-123"


@dev_router.post("/seed")
def seed_demo_data(db: Session = Depends(get_db)) -> dict[str, Any]:
    """Seed deterministic demo accounts and orders (requires ENABLE_DEV_SEED=true)."""
    tenant_id = "tenant-demo"
    if db.get(TenantRiskPolicy, tenant_id) is None:
        db.add(
            TenantRiskPolicy(
                tenant_id=tenant_id,
                l1_refund_amount_limit=Decimal("50.00"),
                l1_refund_count_30d_limit=2,
            )
        )

    demo_accounts = [
        ("user-demo-1", "user-demo-1", "USER", "USER", "张三（演示用户1）"),
        ("user-demo-2", "user-demo-2", "USER", "USER", "李四（演示用户2）"),
        ("op-demo-1", "op-demo-1", "OPERATOR", "SUPERVISOR", "王主管（SUPERVISOR）"),
        ("op-demo-2", "op-demo-2", "OPERATOR", "APPROVER", "赵审核（APPROVER）"),
        ("agent-demo-1", "agent-demo-1", "OPERATOR", "HUMAN_AGENT", "陈客服（HUMAN_AGENT）"),
        (
            "self-approver",
            "user-demo-1",
            "OPERATOR",
            "APPROVER",
            "张三审批账号（用于验证自提自批403）",
        ),
    ]
    demo_default_addresses: dict[str, dict[str, str]] = {
        "user-demo-1": {
            "recipient_name": "张三",
            "phone": "13800138000",
            "province": "上海市",
            "city": "上海市",
            "district": "浦东新区",
            "detail_address": "世纪大道 100 号",
        },
        "user-demo-2": {
            "recipient_name": "李四",
            "phone": "13900139000",
            "province": "广东省",
            "city": "深圳市",
            "district": "南山区",
            "detail_address": "科技园南区 18 号",
        },
    }
    seeded_accounts: list[dict[str, str]] = []
    for username, actor_id, channel, role, display_name in demo_accounts:
        existing_acc = db.scalar(
            select(Account).where(
                Account.tenant_id == tenant_id,
                Account.username == username,
                Account.channel == channel,
            )
        )
        default_addr = demo_default_addresses.get(actor_id, {}) if channel == "USER" else {}
        if existing_acc is None:
            db.add(
                Account(
                    tenant_id=tenant_id,
                    username=username,
                    actor_id=actor_id,
                    channel=channel,
                    role=role,
                    display_name=display_name,
                    password_hash=hash_password(_DEMO_SEED_PASSWORD),
                    default_shipping_address=default_addr,
                    is_active=True,
                )
            )
        elif channel == "USER" and not existing_acc.default_shipping_address and default_addr:
            existing_acc.default_shipping_address = default_addr
        seeded_accounts.append(
            {
                "tenant_id": tenant_id,
                "username": username,
                "channel": channel,
                "role": role,
                "display_name": display_name,
            }
        )

    demo_orders = [
        Order(
            order_id="ORD-DEMO-L1",
            tenant_id=tenant_id,
            owner_user_id="user-demo-1",
            order_status=OrderStatus.UNSHIPPED.value,
            paid_amount=Decimal("80.00"),
            shipping_address={
                "recipient_name": "张三",
                "phone": "13800138000",
                "province": "上海市",
                "city": "上海市",
                "district": "浦东新区",
                "detail_address": "世纪大道 100 号",
            },
            logistics_info={"carrier": "SF", "tracking_no": "SF-DEMO-L1", "events": []},
            items=[
                {
                    "sku": "SKU-DEMO-CUP",
                    "name": "316不锈钢保温杯",
                    "category": "家居水具",
                    "spec": "奶白色 / 500ml",
                    "quantity": 1,
                    "unit_price": "80.00",
                }
            ],
        ),
        Order(
            order_id="ORD-DEMO-L2",
            tenant_id=tenant_id,
            owner_user_id="user-demo-1",
            order_status=OrderStatus.UNSHIPPED.value,
            paid_amount=Decimal("300.00"),
            shipping_address={
                "recipient_name": "张三",
                "phone": "13800138000",
                "province": "北京市",
                "city": "北京市",
                "district": "海淀区",
                "detail_address": "中关村大街 88 号",
            },
            logistics_info={"carrier": "JD", "tracking_no": "JD-DEMO-L2", "events": []},
            items=[
                {
                    "sku": "SKU-DEMO-DOWN",
                    "name": "防风保暖白鸭绒羽绒服",
                    "category": "冬装外套",
                    "spec": "曜石黑 / L码",
                    "quantity": 1,
                    "unit_price": "300.00",
                }
            ],
        ),
        Order(
            order_id="ORD-DEMO-SHIP",
            tenant_id=tenant_id,
            owner_user_id="user-demo-1",
            order_status=OrderStatus.SHIPPED.value,
            paid_amount=Decimal("120.00"),
            shipping_address={
                "recipient_name": "张三",
                "phone": "13800138000",
                "province": "浙江省",
                "city": "杭州市",
                "district": "西湖区",
                "detail_address": "文三路 50 号",
            },
            logistics_info={
                "carrier": "SF",
                "tracking_no": "SF-DEMO-SHIP",
                "expedited": False,
                "events": [{"time": "2026-12-15T09:00:00Z", "desc": "杭州转运中心已发出"}],
            },
            items=[
                {
                    "sku": "SKU-DEMO-EAR",
                    "name": "主动降噪无线蓝牙耳机",
                    "category": "数码配件",
                    "spec": "云岩白",
                    "quantity": 1,
                    "unit_price": "120.00",
                }
            ],
        ),
        Order(
            order_id="ORD-DEMO-OTHER",
            tenant_id=tenant_id,
            owner_user_id="user-demo-2",
            order_status=OrderStatus.UNSHIPPED.value,
            paid_amount=Decimal("500.00"),
            shipping_address={"recipient_name": "李四", "city": "深圳市", "detail": "隐私地址"},
            logistics_info={"carrier": "YTO", "tracking_no": "YTO-OTHER", "events": []},
            items=[
                {
                    "sku": "SKU-DEMO-KB",
                    "name": "三模客制化机械键盘",
                    "category": "外设数码",
                    "spec": "雾灰 / 静音轴",
                    "quantity": 1,
                    "unit_price": "500.00",
                }
            ],
        ),
    ]

    seeded_ids: list[str] = []
    for order in demo_orders:
        existing_ord = db.get(Order, order.order_id)
        if existing_ord is None:
            db.add(order)
        elif not existing_ord.items:
            existing_ord.items = order.items
        seeded_ids.append(order.order_id)
    db.commit()
    return {
        "tenant_id": tenant_id,
        "seeded_orders": seeded_ids,
        "seeded_accounts": seeded_accounts,
    }


class SimulateOrderRequest(BaseModel):
    action: Literal["SHIP", "DELIVER", "TOGGLE_RISK"]
    carrier: str | None = None
    tracking_no: str | None = None


def _format_address_text(addr: dict[str, Any]) -> str:
    recipient = str(addr.get("recipient_name") or "收货人未登记")
    phone = str(addr.get("phone") or "")
    parts: list[str] = []
    for k in ("province", "city", "district", "detail_address", "detail"):
        val = str(addr.get(k, "")).strip()
        if val and (not parts or parts[-1] != val):
            parts.append(val)
    loc = "".join(parts) or "暂无详细地址"
    phone_part = f"（{phone}）" if phone else ""
    return f"{recipient}{phone_part}，{loc}"


def _format_items_names(items: list[dict[str, Any]] | None) -> str:
    names = [str(it.get("name")) for it in (items or []) if isinstance(it, dict) and it.get("name")]
    return "、".join(names) if names else "商品"


@dev_router.post("/orders/{order_id}/simulate")
def simulate_order_state(
    order_id: str,
    body: SimulateOrderRequest,
    db: Session = Depends(get_db),
    op_ctx: OperatorAuthContext = Depends(get_operator_auth_context),
) -> dict[str, Any]:
    """Dev-only endpoint to simulate shipment/delivery/risk with proactive user notification."""
    order = db.scalar(
        select(Order)
        .where(Order.order_id == order_id, Order.tenant_id == op_ctx.tenant_id)
        .with_for_update()
    )
    if order is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Order not found")

    prev_status = order.order_status
    now = datetime.now(UTC)

    # Ensure order has shipping_address (fallback to owner's Account.default_shipping_address).
    effective_addr = dict(order.shipping_address or {})
    if not effective_addr:
        owner_acc = db.scalar(
            select(Account).where(
                Account.tenant_id == order.tenant_id,
                Account.actor_id == order.owner_user_id,
                Account.channel == "USER",
            )
        )
        if owner_acc is not None and owner_acc.default_shipping_address:
            effective_addr = dict(owner_acc.default_shipping_address)
            order.shipping_address = effective_addr

    info = dict(order.logistics_info or {})
    events = list(info.get("events", [])) if isinstance(info.get("events"), list) else []
    notified_thread_id: str | None = None
    resolved_ticket_ids: list[str] = []

    if body.action == "SHIP":
        carrier = (body.carrier or "").strip() or str(info.get("carrier") or "顺丰速运")
        tracking_no = (
            (body.tracking_no or "").strip()
            or str(info.get("tracking_no") or f"SF-{order.order_id}")
        )
        addr_text = _format_address_text(effective_addr)
        item_names = _format_items_names(order.items)

        order.order_status = OrderStatus.SHIPPED.value
        info["carrier"] = carrier
        info["tracking_no"] = tracking_no
        events.append(
            {
                "time": now.isoformat(),
                "desc": f"{carrier} 已打包揽收发货（运单号：{tracking_no}），发往：{addr_text}",
            }
        )
        info["events"] = events
        order.logistics_info = info

        # Auto-resolve active rush/expedite tickets bound to this order on shipment.
        active_order_tickets = list(
            db.scalars(
                select(Ticket)
                .where(
                    Ticket.tenant_id == order.tenant_id,
                    Ticket.order_id == order.order_id,
                    Ticket.status.in_([TicketStatus.OPEN.value, TicketStatus.IN_PROGRESS.value]),
                )
                .with_for_update()
            ).all()
        )
        stm = TicketStateMachine()
        for tkt in active_order_tickets:
            is_rush = tkt.action_type == ActionType.EXPEDITE_LOGISTICS.value or (
                tkt.action_type == ActionType.GENERAL_AFTER_SALES.value
                and "催" in (tkt.summary or "")
            )
            if not is_rush:
                continue
            if TicketStatus(tkt.status) == TicketStatus.OPEN:
                stm.transition(
                    db,
                    tkt,
                    TicketStatus.IN_PROGRESS,
                    actor_type=ActorType.HUMAN_OPERATOR,
                    actor_id=op_ctx.operator_id,
                    reason=f"管理员处理发货（{carrier} {tracking_no}）",
                    action_type="SHIP_RESOLVE_EXPEDITE",
                    risk_level=RiskLevel.L1,
                    decision_result=DecisionResult.EXECUTED,
                )
            stm.transition(
                db,
                tkt,
                TicketStatus.RESOLVED,
                actor_type=ActorType.HUMAN_OPERATOR,
                actor_id=op_ctx.operator_id,
                reason=f"管理员已执行发货（{carrier} {tracking_no}），催货工单自动完结",
                action_type="SHIP_RESOLVE_EXPEDITE",
                risk_level=RiskLevel.L1,
                decision_result=DecisionResult.EXECUTED,
            )
            resolved_ticket_ids.append(tkt.ticket_id)

        resolved_ids_text = ", ".join(resolved_ticket_ids)
        resolved_line = (
            f"• 关联催货工单已同步完结：{resolved_ids_text}"
            "（如确认无误可点击「确认已解决」）\n"
            if resolved_ticket_ids
            else ""
        )
        push_text = (
            f"【发货通知】您购买的「{item_names}」（订单号：{order.order_id}）现已发货！\n"
            f"• 承运商：{carrier} | 运单号：{tracking_no}\n"
            f"• 收货信息：{addr_text}\n"
            f"{resolved_line}"
            "您可以随时向我查询最新物流轨迹或发起售后服务。"
        )
        notified_thread_id = push_order_notification_to_user(
            db, order, content=push_text, fallback_title=f"发货通知：{item_names[:16]}"
        )

    elif body.action == "DELIVER":
        carrier = str(info.get("carrier") or "顺丰速运")
        tracking_no = str(info.get("tracking_no") or f"SF-{order.order_id}")
        addr_text = _format_address_text(effective_addr)
        item_names = _format_items_names(order.items)

        order.order_status = OrderStatus.DELIVERED.value
        events.append(
            {
                "time": now.isoformat(),
                "desc": f"快件已由 {addr_text} 签收，感谢您的购买",
            }
        )
        info["events"] = events
        order.logistics_info = info

        push_text = (
            f"【签收通知】您购买的「{item_names}」（订单号：{order.order_id}）已完成签收。\n"
            f"• 承运商：{carrier} | 运单号：{tracking_no}\n"
            "如商品有任何问题，欢迎随时联系我为您处理售后。"
        )
        notified_thread_id = push_order_notification_to_user(
            db, order, content=push_text, fallback_title=f"签收通知：{item_names[:16]}"
        )

    elif body.action == "TOGGLE_RISK":
        order.risk_flagged = not order.risk_flagged
        order.risk_flag_reason = "开发台手动注入风控标记" if order.risk_flagged else None

    order.version += 1
    order.updated_at = now

    write_audit_log(
        db,
        tenant_id=op_ctx.tenant_id,
        actor_type=ActorType.HUMAN_OPERATOR,
        actor_id=op_ctx.operator_id,
        order_id=order.order_id,
        action_type="DEV_SIMULATE_ORDER_STATE",
        from_state=prev_status,
        to_state=order.order_status,
        risk_level=RiskLevel.L2,
        decision_result=DecisionResult.EXECUTED,
        reason=f"Dev simulated {body.action} on {order.order_id} (version={order.version})",
        metadata={
            "risk_flagged": order.risk_flagged,
            "version": order.version,
            "notified_thread_id": notified_thread_id,
            "resolved_ticket_ids": resolved_ticket_ids,
        },
    )
    db.commit()
    return {
        "order_id": order.order_id,
        "order_status": order.order_status,
        "risk_flagged": order.risk_flagged,
        "version": order.version,
        "shipping_address": effective_addr,
        "logistics_info": order.logistics_info,
        "notified_thread_id": notified_thread_id,
        "resolved_ticket_ids": resolved_ticket_ids,
    }
