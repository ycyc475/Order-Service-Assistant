"""Deterministic PostgreSQL-backed downstream adapter with read isolation and write simulation."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from support_agent.audit.logger import write_audit_log
from support_agent.auth.context import UserAuthContext
from support_agent.idempotency.middleware import (
    DownstreamTransientError,
    DownstreamUnknownOutcomeError,
    ReconcileResult,
)
from support_agent.models.enums import ActorType, DecisionResult, OrderStatus, RiskLevel
from support_agent.models.tables import Order, TenantRiskPolicy
from support_agent.schemas.tools import (
    LogisticsDTO,
    OrderDetailDTO,
    OrderItemDTO,
    OrderSearchResultDTO,
    OrderSummaryDTO,
    PolicyDTO,
    PolicyTopic,
)

_POLICY_SUMMARIES: dict[PolicyTopic, str] = {
    "refund": (
        "未发货常规小额退款在租户金额与近30天频次上限内可自动原路退回；"
        "超限、风控或已签收争议需人工审批。"
    ),
    "address_change": (
        "未发货且无风控订单可自动修改收货地址；已发货拦截改址需人工审批；"
        "已签收或已取消订单不可改址。"
    ),
    "logistics": "已发货未签收订单支持发起物流催单；存在风控标记的订单需人工复核。",
    "general": (
        "所有售后工单均支持全程进度查询；审批中可随时撤单，"
        "已解决工单支持48小时内确认或提出异议。"
    ),
}


class DeterministicDownstreamAdapter:
    """Deterministic simulated downstream adapter backed by PostgreSQL."""

    def __init__(self) -> None:
        self._transient_failures_remaining: dict[str, int] = {}
        self._unknown_outcome_mode: dict[str, ReconcileResult] = {}
        self._receipts: dict[str, dict[str, Any]] = {}
        self.write_call_counts: dict[str, int] = {}

    def inject_transient_failures(self, action_key: str, count: int) -> None:
        """Inject N retryable transient failures for the given action_type or idempotency_key."""
        self._transient_failures_remaining[action_key] = count

    def inject_unknown_outcome(self, action_key: str, reconcile_result: ReconcileResult) -> None:
        """Inject timeout with unknown outcome and deterministic reconcile response."""
        self._unknown_outcome_mode[action_key] = reconcile_result

    def _maybe_inject_fault(self, action_type: str, idempotency_key: str) -> None:
        self.write_call_counts[idempotency_key] = self.write_call_counts.get(idempotency_key, 0) + 1
        for lookup in (idempotency_key, action_type):
            remaining = self._transient_failures_remaining.get(lookup, 0)
            if remaining > 0:
                self._transient_failures_remaining[lookup] = remaining - 1
                raise DownstreamTransientError(f"Injected transient 503 for {lookup}")
            if lookup in self._unknown_outcome_mode:
                raise DownstreamUnknownOutcomeError(f"Injected unknown timeout for {lookup}")

    def reconcile(self, action_type: str, idempotency_key: str) -> ReconcileResult:
        if idempotency_key in self._receipts:
            receipt = self._receipts[idempotency_key]
            return ReconcileResult(
                status="SUCCEEDED",
                downstream_ref_id=str(receipt.get("downstream_ref_id", "")),
                payload=receipt,
            )
        for lookup in (idempotency_key, action_type):
            if lookup in self._unknown_outcome_mode:
                return self._unknown_outcome_mode[lookup]
        return ReconcileResult(status="NOT_FOUND")

    def _load_owned_order(
        self,
        db: Session,
        ctx: UserAuthContext,
        order_id: str,
        *,
        action_type: str,
    ) -> Order | None:
        owned = db.scalar(
            select(Order).where(
                Order.order_id == order_id,
                Order.tenant_id == ctx.tenant_id,
                Order.owner_user_id == ctx.user_id,
            )
        )
        if owned is not None:
            return owned

        exists_other = db.scalar(select(Order.order_id).where(Order.order_id == order_id))
        if exists_other is not None:
            write_audit_log(
                db,
                tenant_id=ctx.tenant_id,
                actor_type=ActorType.USER,
                actor_id=ctx.user_id,
                order_id=order_id,
                action_type=action_type,
                risk_level=RiskLevel.L0,
                decision_result=DecisionResult.DENIED,
                reason="Cross-owner or cross-tenant order access denied (anti-enumeration)",
                metadata={"resource_type": "order"},
            )
            db.commit()
        return None

    @staticmethod
    def _parse_items(raw_items: list[dict[str, Any]] | None) -> list[OrderItemDTO]:
        parsed: list[OrderItemDTO] = []
        for item in raw_items or []:
            if isinstance(item, dict) and item.get("name"):
                parsed.append(
                    OrderItemDTO(
                        sku=str(item.get("sku", "")),
                        name=str(item.get("name", "")),
                        category=str(item.get("category", "")),
                        spec=str(item.get("spec", "")),
                        quantity=int(item.get("quantity", 1)),
                        unit_price=Decimal(str(item.get("unit_price", "0.00"))),
                    )
                )
        return parsed

    def _to_order_summary(self, order: Order) -> OrderSummaryDTO:
        balance = order.paid_amount - order.refunded_amount - order.pending_refund_amount
        return OrderSummaryDTO(
            order_id=order.order_id,
            order_status=order.order_status,
            paid_amount=order.paid_amount,
            refunded_amount=order.refunded_amount,
            pending_refund_amount=order.pending_refund_amount,
            refundable_balance=balance,
            risk_flagged=order.risk_flagged,
            items=self._parse_items(order.items),
            created_at=order.created_at,
        )

    def list_my_orders(
        self,
        db: Session,
        ctx: UserAuthContext,
        *,
        order_status: str | None = None,
        limit: int = 20,
    ) -> list[OrderSummaryDTO]:
        stmt = (
            select(Order)
            .where(
                Order.tenant_id == ctx.tenant_id,
                Order.owner_user_id == ctx.user_id,
            )
            .order_by(Order.created_at.desc(), Order.order_id.asc())
            .limit(limit)
        )
        if order_status:
            stmt = stmt.where(Order.order_status == order_status.strip().upper())
        orders = list(db.scalars(stmt).all())
        return [self._to_order_summary(o) for o in orders]

    def search_my_orders(
        self,
        db: Session,
        ctx: UserAuthContext,
        *,
        keyword: str,
        order_status: str | None = None,
        limit: int = 10,
    ) -> OrderSearchResultDTO:
        normalized_kw = keyword.replace(",", " ").replace("，", " ")
        tokens = [tok.lower() for tok in normalized_kw.split() if tok]
        stmt = (
            select(Order)
            .where(
                Order.tenant_id == ctx.tenant_id,
                Order.owner_user_id == ctx.user_id,
            )
            .order_by(Order.created_at.desc(), Order.order_id.asc())
        )
        if order_status:
            stmt = stmt.where(Order.order_status == order_status.strip().upper())
        orders = list(db.scalars(stmt).all())

        matched: list[OrderSummaryDTO] = []
        for order in orders:
            parts: list[str] = [order.order_id.lower()]
            for item in order.items or []:
                if isinstance(item, dict):
                    for field in ("name", "category", "spec", "sku"):
                        val = item.get(field)
                        if val:
                            parts.append(str(val).lower())
            haystack = " ".join(parts)
            if tokens and all(tok in haystack for tok in tokens):
                matched.append(self._to_order_summary(order))
                if len(matched) >= limit:
                    break

        return OrderSearchResultDTO(
            keyword=keyword.strip(),
            match_count=len(matched),
            orders=matched,
        )

    def get_order_detail(
        self, db: Session, ctx: UserAuthContext, order_id: str
    ) -> OrderDetailDTO | None:
        order = self._load_owned_order(db, ctx, order_id, action_type="QUERY_ORDER_DETAIL")
        if order is None:
            return None
        balance = order.paid_amount - order.refunded_amount - order.pending_refund_amount
        return OrderDetailDTO(
            order_id=order.order_id,
            order_status=order.order_status,
            paid_amount=order.paid_amount,
            refunded_amount=order.refunded_amount,
            pending_refund_amount=order.pending_refund_amount,
            refundable_balance=balance,
            risk_flagged=order.risk_flagged,
            items=self._parse_items(order.items),
            shipping_address=dict(order.shipping_address),
            version=order.version,
        )

    def get_logistics_tracking(
        self, db: Session, ctx: UserAuthContext, order_id: str
    ) -> LogisticsDTO | None:
        order = self._load_owned_order(db, ctx, order_id, action_type="QUERY_LOGISTICS")
        if order is None:
            return None
        info: dict[str, Any] = dict(order.logistics_info or {})
        raw_events = info.get("events", [])
        events = list(raw_events) if isinstance(raw_events, list) else []
        return LogisticsDTO(
            order_id=order.order_id,
            order_status=order.order_status,
            carrier=info.get("carrier"),
            tracking_no=info.get("tracking_no"),
            expedited=bool(info.get("expedited", False)),
            events=events,
        )

    def get_after_sales_policy(
        self, db: Session, ctx: UserAuthContext, topic: PolicyTopic
    ) -> PolicyDTO:
        policy = db.get(TenantRiskPolicy, ctx.tenant_id)
        if policy is None:
            return PolicyDTO(
                topic=topic,
                l1_refund_amount_limit=Decimal("50.00"),
                l1_refund_count_30d_limit=2,
                waiting_user_timeout_hours=72,
                approval_timeout_hours=24,
                resolved_auto_close_hours=48,
                summary=_POLICY_SUMMARIES[topic],
            )
        return PolicyDTO(
            topic=topic,
            l1_refund_amount_limit=policy.l1_refund_amount_limit,
            l1_refund_count_30d_limit=policy.l1_refund_count_30d_limit,
            waiting_user_timeout_hours=policy.waiting_user_timeout_hours,
            approval_timeout_hours=policy.approval_timeout_hours,
            resolved_auto_close_hours=policy.resolved_auto_close_hours,
            summary=_POLICY_SUMMARIES[topic],
        )

    def execute_refund(
        self,
        db: Session,
        order: Order,
        amount: Decimal,
        *,
        idempotency_key: str,
        release_pending: bool = False,
    ) -> dict[str, Any]:
        self._maybe_inject_fault("REFUND", idempotency_key)
        if release_pending:
            order.pending_refund_amount = max(
                Decimal("0.00"), order.pending_refund_amount - amount
            )
        order.refunded_amount = order.refunded_amount + amount
        if order.refunded_amount >= order.paid_amount:
            order.order_status = OrderStatus.REFUNDED.value
        order.version += 1
        order.updated_at = datetime.now(UTC)
        db.flush()
        receipt = {
            "downstream_ref_id": f"RF-{idempotency_key[:12]}",
            "order_id": order.order_id,
            "refunded_amount": str(amount.quantize(Decimal("0.01"))),
            "total_refunded": str(order.refunded_amount.quantize(Decimal("0.01"))),
        }
        self._receipts[idempotency_key] = receipt
        return receipt

    def execute_modify_address(
        self,
        db: Session,
        order: Order,
        new_address: dict[str, Any],
        *,
        idempotency_key: str,
    ) -> dict[str, Any]:
        self._maybe_inject_fault("MODIFY_ADDRESS", idempotency_key)
        order.shipping_address = dict(new_address)
        order.version += 1
        order.updated_at = datetime.now(UTC)
        db.flush()
        receipt = {
            "downstream_ref_id": f"ADDR-{idempotency_key[:12]}",
            "order_id": order.order_id,
            "shipping_address": dict(new_address),
        }
        self._receipts[idempotency_key] = receipt
        return receipt

    def execute_expedite_logistics(
        self,
        db: Session,
        order: Order,
        reason: str,
        *,
        idempotency_key: str,
    ) -> dict[str, Any]:
        self._maybe_inject_fault("EXPEDITE_LOGISTICS", idempotency_key)
        info = dict(order.logistics_info or {})
        events = list(info.get("events", [])) if isinstance(info.get("events"), list) else []
        events.append(
            {
                "time": datetime.now(UTC).isoformat(),
                "desc": f"已发起物流催单（原因：{reason}）",
            }
        )
        info["expedited"] = True
        info["events"] = events
        order.logistics_info = info
        order.version += 1
        order.updated_at = datetime.now(UTC)
        db.flush()
        receipt = {
            "downstream_ref_id": f"EXP-{idempotency_key[:12]}",
            "order_id": order.order_id,
            "expedited": True,
        }
        self._receipts[idempotency_key] = receipt
        return receipt
