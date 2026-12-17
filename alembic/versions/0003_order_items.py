"""Add structured items JSONB column to orders for product keyword search.

Revision ID: 0003_order_items
Revises: 0002_auth_accounts
Create Date: 2026-12-16 23:25:00
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0003_order_items"
down_revision = "0002_auth_accounts"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "orders",
        sa.Column(
            "items",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'[]'::jsonb"),
            nullable=False,
        ),
    )


def downgrade() -> None:
    op.drop_column("orders", "items")
