"""Synchronous downstream read/write protocols."""

from __future__ import annotations

from typing import Protocol

from sqlalchemy.orm import Session

from support_agent.auth.context import UserAuthContext
from support_agent.schemas.tools import (
    LogisticsDTO,
    OrderDetailDTO,
    OrderSearchResultDTO,
    OrderSummaryDTO,
    PolicyDTO,
    PolicyTopic,
)


class DownstreamReadGateway(Protocol):
    """Protocol for tenant+owner isolated read-only downstream queries."""

    def list_my_orders(
        self,
        db: Session,
        ctx: UserAuthContext,
        *,
        order_status: str | None = None,
        limit: int = 20,
    ) -> list[OrderSummaryDTO]: ...

    def search_my_orders(
        self,
        db: Session,
        ctx: UserAuthContext,
        *,
        keyword: str,
        order_status: str | None = None,
        limit: int = 10,
    ) -> OrderSearchResultDTO: ...

    def get_order_detail(
        self, db: Session, ctx: UserAuthContext, order_id: str
    ) -> OrderDetailDTO | None: ...

    def get_logistics_tracking(
        self, db: Session, ctx: UserAuthContext, order_id: str
    ) -> LogisticsDTO | None: ...

    def get_after_sales_policy(
        self, db: Session, ctx: UserAuthContext, topic: PolicyTopic
    ) -> PolicyDTO: ...
