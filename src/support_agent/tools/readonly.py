"""L0 read-only LLM tools with server-side auth injection and anti-enumeration (INV-01, INV-09)."""

from __future__ import annotations

from typing import Any

from langchain_core.runnables import RunnableConfig
from langchain_core.tools import BaseTool, tool
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from support_agent.audit.logger import write_audit_log
from support_agent.auth.context import AuthError, UserAuthContext
from support_agent.downstream.mock_adapter import DeterministicDownstreamAdapter
from support_agent.models.enums import ActorType, ApprovalStatus, DecisionResult, RiskLevel
from support_agent.models.tables import ApprovalRequest, Ticket, TicketMessage
from support_agent.schemas.tools import (
    LogisticsDTO,
    OrderDetailDTO,
    OrderSearchResultDTO,
    OrderSummaryDTO,
    PolicyDTO,
    PolicyTopic,
    TicketDetailDTO,
    TicketMessageDTO,
    TicketSummaryDTO,
    ToolResult,
    resource_not_found_result,
)


class OrderIdInput(BaseModel):
    order_id: str = Field(..., description="Order ID to query")


class TicketIdInput(BaseModel):
    ticket_id: str = Field(..., description="Ticket ID to query")


class ListTicketsInput(BaseModel):
    order_id: str | None = Field(default=None, description="Optional order ID filter")


class PolicyInput(BaseModel):
    topic: PolicyTopic = Field(..., description="After-sales policy topic")


class ListMyOrdersInput(BaseModel):
    order_status: str | None = Field(
        default=None,
        description="Optional status filter: UNSHIPPED, SHIPPED, DELIVERED, CANCELLED, REFUNDED",
    )
    limit: int = Field(default=20, ge=1, le=50, description="Max number of recent orders to return")


class SearchMyOrdersInput(BaseModel):
    keyword: str = Field(
        ...,
        min_length=1,
        description="Product name, category, spec, SKU, or order ID keyword (e.g. 羽绒服/蓝牙耳机)",
    )
    order_status: str | None = Field(
        default=None,
        description="Optional order status filter",
    )
    limit: int = Field(default=10, ge=1, le=50, description="Max matching orders to return")


def extract_runtime_context(
    config: RunnableConfig,
) -> tuple[Session, UserAuthContext, DeterministicDownstreamAdapter]:
    configurable = config.get("configurable") or {}
    db = configurable.get("db")
    auth_ctx = configurable.get("auth_ctx")
    if not isinstance(db, Session):
        raise AuthError("Database session missing from runtime config")
    if not isinstance(auth_ctx, UserAuthContext):
        raise AuthError("Authenticated UserAuthContext missing from runtime config")
    adapter = configurable.get("downstream")
    if not isinstance(adapter, DeterministicDownstreamAdapter):
        adapter = DeterministicDownstreamAdapter()
    return db, auth_ctx, adapter


@tool("get_order_detail", args_schema=OrderIdInput)
def get_order_detail(order_id: str, config: RunnableConfig) -> dict[str, Any]:
    """Query details of an order belonging to the authenticated user."""
    db, auth_ctx, adapter = extract_runtime_context(config)
    dto = adapter.get_order_detail(db, auth_ctx, order_id)
    if dto is None:
        return resource_not_found_result()
    return ToolResult[OrderDetailDTO](
        ok=True,
        message="查询订单成功",
        data=dto,
    ).model_dump(mode="json")


@tool("get_logistics_tracking", args_schema=OrderIdInput)
def get_logistics_tracking(order_id: str, config: RunnableConfig) -> dict[str, Any]:
    """Query logistics tracking events for an order belonging to the authenticated user."""
    db, auth_ctx, adapter = extract_runtime_context(config)
    dto = adapter.get_logistics_tracking(db, auth_ctx, order_id)
    if dto is None:
        return resource_not_found_result()
    return ToolResult[LogisticsDTO](
        ok=True,
        message="查询物流成功",
        data=dto,
    ).model_dump(mode="json")


@tool("get_ticket_detail", args_schema=TicketIdInput)
def get_ticket_detail(ticket_id: str, config: RunnableConfig) -> dict[str, Any]:
    """Query full status and history of a ticket belonging to the authenticated user."""
    db, auth_ctx, _ = extract_runtime_context(config)
    ticket = db.scalar(
        select(Ticket).where(
            Ticket.ticket_id == ticket_id,
            Ticket.tenant_id == auth_ctx.tenant_id,
            Ticket.owner_user_id == auth_ctx.user_id,
        )
    )
    if ticket is None:
        exists_other = db.scalar(select(Ticket.ticket_id).where(Ticket.ticket_id == ticket_id))
        if exists_other is not None:
            write_audit_log(
                db,
                tenant_id=auth_ctx.tenant_id,
                actor_type=ActorType.USER,
                actor_id=auth_ctx.user_id,
                ticket_id=ticket_id,
                action_type="QUERY_TICKET_DETAIL",
                risk_level=RiskLevel.L0,
                decision_result=DecisionResult.DENIED,
                reason="Cross-owner or cross-tenant ticket access denied (anti-enumeration)",
                metadata={"resource_type": "ticket"},
            )
            db.commit()
        return resource_not_found_result()

    pending_approval = db.scalar(
        select(ApprovalRequest).where(
            ApprovalRequest.ticket_id == ticket.ticket_id,
            ApprovalRequest.status == ApprovalStatus.PENDING.value,
        )
    )
    msgs = list(
        db.scalars(
            select(TicketMessage)
            .where(
                TicketMessage.tenant_id == auth_ctx.tenant_id,
                TicketMessage.ticket_id == ticket.ticket_id,
            )
            .order_by(TicketMessage.created_at.asc())
        ).all()
    )
    detail = TicketDetailDTO(
        ticket_id=ticket.ticket_id,
        order_id=ticket.order_id,
        action_type=ticket.action_type,
        status=ticket.status,
        summary=ticket.summary,
        parent_ticket_id=ticket.parent_ticket_id,
        created_at=ticket.created_at,
        updated_at=ticket.updated_at,
        pending_approval_id=str(pending_approval.approval_id) if pending_approval else None,
        handoff_summary=ticket.handoff_summary,
        messages=[
            TicketMessageDTO(
                message_id=str(m.message_id),
                sender_type=m.sender_type,
                content=m.content,
                created_at=m.created_at,
            )
            for m in msgs
        ],
    )
    return ToolResult[TicketDetailDTO](
        ok=True,
        message="查询工单成功",
        data=detail,
    ).model_dump(mode="json")


@tool("list_my_tickets", args_schema=ListTicketsInput)
def list_my_tickets(
    config: RunnableConfig,
    order_id: str | None = None,
) -> dict[str, Any]:
    """List after-sales tickets belonging to the authenticated user."""
    db, auth_ctx, _ = extract_runtime_context(config)
    stmt = (
        select(Ticket)
        .where(
            Ticket.tenant_id == auth_ctx.tenant_id,
            Ticket.owner_user_id == auth_ctx.user_id,
        )
        .order_by(Ticket.created_at.desc())
    )
    if order_id is not None:
        stmt = stmt.where(Ticket.order_id == order_id)
    tickets = list(db.scalars(stmt).all())
    summaries = [
        TicketSummaryDTO(
            ticket_id=t.ticket_id,
            order_id=t.order_id,
            action_type=t.action_type,
            status=t.status,
            summary=t.summary,
            parent_ticket_id=t.parent_ticket_id,
            created_at=t.created_at,
            updated_at=t.updated_at,
        )
        for t in tickets
    ]
    return ToolResult[list[TicketSummaryDTO]](
        ok=True,
        message="查询工单列表成功",
        data=summaries,
    ).model_dump(mode="json")


@tool("get_after_sales_policy", args_schema=PolicyInput)
def get_after_sales_policy(topic: PolicyTopic, config: RunnableConfig) -> dict[str, Any]:
    """Query after-sales policy rules for the authenticated user's tenant."""
    db, auth_ctx, adapter = extract_runtime_context(config)
    dto = adapter.get_after_sales_policy(db, auth_ctx, topic)
    return ToolResult[PolicyDTO](
        ok=True,
        message="查询售后政策成功",
        data=dto,
    ).model_dump(mode="json")


@tool("list_my_orders", args_schema=ListMyOrdersInput)
def list_my_orders(
    config: RunnableConfig,
    order_status: str | None = None,
    limit: int = 20,
) -> dict[str, Any]:
    """List recent orders belonging to the authenticated user, including product items."""
    db, auth_ctx, adapter = extract_runtime_context(config)
    orders = adapter.list_my_orders(db, auth_ctx, order_status=order_status, limit=limit)
    return ToolResult[list[OrderSummaryDTO]](
        ok=True,
        message=f"共查询到 {len(orders)} 笔本人名下订单",
        data=orders,
    ).model_dump(mode="json")


@tool("search_my_orders", args_schema=SearchMyOrdersInput)
def search_my_orders(
    keyword: str,
    config: RunnableConfig,
    order_status: str | None = None,
    limit: int = 10,
) -> dict[str, Any]:
    """Search the authenticated user's own orders by product name, category, spec, or keyword."""
    db, auth_ctx, adapter = extract_runtime_context(config)
    result = adapter.search_my_orders(
        db, auth_ctx, keyword=keyword, order_status=order_status, limit=limit
    )
    return ToolResult[OrderSearchResultDTO](
        ok=True,
        message=f"按关键词“{result.keyword}”共匹配到 {result.match_count} 笔订单",
        data=result,
    ).model_dump(mode="json")


READONLY_TOOLS: tuple[BaseTool, ...] = (
    list_my_orders,
    search_my_orders,
    get_order_detail,
    get_logistics_tracking,
    get_ticket_detail,
    list_my_tickets,
    get_after_sales_policy,
)
