"""Tool result DTOs and anti-enumeration response builders."""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Any, Generic, Literal, TypeVar

from pydantic import BaseModel

T = TypeVar("T")

RESOURCE_NOT_FOUND_CODE = "RESOURCE_NOT_FOUND"
RESOURCE_NOT_FOUND_MESSAGE = "未查到当前账号名下的对应记录"


class ToolResult(BaseModel, Generic[T]):
    ok: bool
    error_code: str | None = None
    message: str
    data: T | None = None


def resource_not_found_result() -> dict[str, Any]:
    """Byte-identical anti-enumeration error payload (REQ-AUTH-03, INV-09)."""
    return ToolResult[None](
        ok=False,
        error_code=RESOURCE_NOT_FOUND_CODE,
        message=RESOURCE_NOT_FOUND_MESSAGE,
        data=None,
    ).model_dump(mode="json")


class OrderItemDTO(BaseModel):
    sku: str = ""
    name: str
    category: str = ""
    spec: str = ""
    quantity: int = 1
    unit_price: Decimal = Decimal("0.00")


class OrderSummaryDTO(BaseModel):
    order_id: str
    order_status: str
    paid_amount: Decimal
    refunded_amount: Decimal
    pending_refund_amount: Decimal
    refundable_balance: Decimal
    risk_flagged: bool
    items: list[OrderItemDTO] = []
    created_at: datetime


class OrderSearchResultDTO(BaseModel):
    keyword: str
    match_count: int
    orders: list[OrderSummaryDTO]


class OrderDetailDTO(BaseModel):
    order_id: str
    order_status: str
    paid_amount: Decimal
    refunded_amount: Decimal
    pending_refund_amount: Decimal
    refundable_balance: Decimal
    risk_flagged: bool
    items: list[OrderItemDTO] = []
    shipping_address: dict[str, Any]
    version: int


class LogisticsDTO(BaseModel):
    order_id: str
    order_status: str
    carrier: str | None = None
    tracking_no: str | None = None
    expedited: bool = False
    events: list[dict[str, Any]]


class TicketMessageDTO(BaseModel):
    message_id: str
    sender_type: str
    content: str
    created_at: datetime


class TicketSummaryDTO(BaseModel):
    ticket_id: str
    order_id: str
    action_type: str
    status: str
    summary: str
    parent_ticket_id: str | None = None
    created_at: datetime
    updated_at: datetime


class TicketDetailDTO(TicketSummaryDTO):
    pending_approval_id: str | None = None
    handoff_summary: dict[str, Any] | None = None
    messages: list[TicketMessageDTO]


PolicyTopic = Literal["refund", "address_change", "logistics", "general"]


class PolicyDTO(BaseModel):
    topic: PolicyTopic
    l1_refund_amount_limit: Decimal
    l1_refund_count_30d_limit: int
    waiting_user_timeout_hours: int
    approval_timeout_hours: int
    resolved_auto_close_hours: int
    summary: str
