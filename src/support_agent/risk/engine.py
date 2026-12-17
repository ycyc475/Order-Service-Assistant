"""Deterministic L1/L2 risk rule engine backed by tenant_risk_policies and refund_ledger."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from support_agent.models.enums import (
    OrderStatus,
    RefundExecutionMode,
    RefundLedgerStatus,
    RiskLevel,
)
from support_agent.models.tables import Order, RefundLedger, TenantRiskPolicy


@dataclass(frozen=True)
class RiskEvaluation:
    risk_level: RiskLevel
    reasons: list[str] = field(default_factory=list)
    rejected_code: str | None = None
    rejected_message: str | None = None

    @property
    def is_rejected(self) -> bool:
        return self.rejected_code is not None


class RiskRuleEngine:
    """Deterministic tenant-configurable risk grading engine (REQ-ACT-02/05, INV-10)."""

    def get_policy(self, db: Session, tenant_id: str) -> TenantRiskPolicy:
        policy = db.get(TenantRiskPolicy, tenant_id)
        if policy is not None:
            return policy
        return TenantRiskPolicy(
            tenant_id=tenant_id,
            l1_refund_amount_limit=Decimal("50.00"),
            l1_refund_count_30d_limit=2,
            waiting_user_timeout_hours=72,
            approval_timeout_hours=24,
            resolved_auto_close_hours=48,
            max_stalled_turns=3,
        )

    def count_auto_refunds_30d(self, db: Session, tenant_id: str, owner_user_id: str) -> int:
        cutoff = datetime.now(UTC) - timedelta(days=30)
        count = db.scalar(
            select(func.count(RefundLedger.refund_id)).where(
                RefundLedger.tenant_id == tenant_id,
                RefundLedger.owner_user_id == owner_user_id,
                RefundLedger.execution_mode == RefundExecutionMode.AUTO_L1.value,
                RefundLedger.status.in_(
                    [RefundLedgerStatus.SUCCEEDED.value, RefundLedgerStatus.PENDING.value]
                ),
                RefundLedger.created_at >= cutoff,
            )
        )
        return int(count or 0)

    def evaluate_refund(
        self,
        db: Session,
        order: Order,
        amount: Decimal,
    ) -> RiskEvaluation:
        if amount <= Decimal("0"):
            return RiskEvaluation(
                risk_level=RiskLevel.NONE,
                rejected_code="INVALID_REFUND_AMOUNT",
                rejected_message="退款金额必须大于 0",
            )
        if order.order_status in {OrderStatus.CANCELLED.value, OrderStatus.REFUNDED.value}:
            return RiskEvaluation(
                risk_level=RiskLevel.NONE,
                rejected_code="ORDER_STATUS_CONFLICT",
                rejected_message=f"订单当前状态（{order.order_status}）不支持退款",
            )
        if order.refunded_amount + order.pending_refund_amount + amount > order.paid_amount:
            return RiskEvaluation(
                risk_level=RiskLevel.NONE,
                rejected_code="REFUND_EXCEEDS_PAID_AMOUNT",
                rejected_message="申请退款金额与已退/在途退款额之和超过订单实付金额",
            )

        policy = self.get_policy(db, order.tenant_id)
        l2_reasons: list[str] = []

        if order.risk_flagged:
            l2_reasons.append("ORDER_RISK_FLAGGED")
        if order.order_status == OrderStatus.DELIVERED.value:
            l2_reasons.append("DELIVERED_DISPUTE_REFUND")
        if amount > policy.l1_refund_amount_limit:
            l2_reasons.append(
                f"REFUND_AMOUNT_EXCEEDS_L1_LIMIT({amount}>{policy.l1_refund_amount_limit})"
            )
        recent_count = self.count_auto_refunds_30d(db, order.tenant_id, order.owner_user_id)
        if recent_count >= policy.l1_refund_count_30d_limit:
            l2_reasons.append(
                f"REFUND_FREQUENCY_EXCEEDS_L1_LIMIT({recent_count}>={policy.l1_refund_count_30d_limit})"
            )

        if l2_reasons:
            return RiskEvaluation(risk_level=RiskLevel.L2, reasons=l2_reasons)
        return RiskEvaluation(risk_level=RiskLevel.L1, reasons=["L1_AUTO_REFUND_ELIGIBLE"])

    def evaluate_modify_address(self, db: Session, order: Order) -> RiskEvaluation:
        _ = self.get_policy(db, order.tenant_id)
        if order.order_status in {
            OrderStatus.DELIVERED.value,
            OrderStatus.CANCELLED.value,
            OrderStatus.REFUNDED.value,
        }:
            return RiskEvaluation(
                risk_level=RiskLevel.NONE,
                rejected_code="ORDER_STATUS_CONFLICT",
                rejected_message=f"订单当前状态（{order.order_status}）不可修改收货地址",
            )

        l2_reasons: list[str] = []
        if order.risk_flagged:
            l2_reasons.append("ORDER_RISK_FLAGGED")
        if order.order_status == OrderStatus.SHIPPED.value:
            l2_reasons.append("SHIPPED_ADDRESS_CHANGE_REQUIRES_APPROVAL")

        if l2_reasons:
            return RiskEvaluation(risk_level=RiskLevel.L2, reasons=l2_reasons)
        return RiskEvaluation(risk_level=RiskLevel.L1, reasons=["L1_UNSHIPPED_ADDRESS_CHANGE"])

    def evaluate_expedite_logistics(self, db: Session, order: Order) -> RiskEvaluation:
        _ = self.get_policy(db, order.tenant_id)
        if order.order_status != OrderStatus.SHIPPED.value:
            return RiskEvaluation(
                risk_level=RiskLevel.NONE,
                rejected_code="ORDER_STATUS_CONFLICT",
                rejected_message=f"订单当前状态（{order.order_status}）不支持物流催单",
            )
        if order.risk_flagged:
            return RiskEvaluation(risk_level=RiskLevel.L2, reasons=["ORDER_RISK_FLAGGED"])
        return RiskEvaluation(risk_level=RiskLevel.L1, reasons=["L1_SHIPPED_EXPEDITE_LOGISTICS"])
