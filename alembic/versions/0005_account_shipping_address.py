"""Add default_shipping_address JSONB column to accounts table.

Revision ID: 0005_account_shipping_address
Revises: 0004_chat_sessions
Create Date: 2026-12-17 14:45:00
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0005_account_shipping_address"
down_revision = "0004_chat_sessions"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "accounts",
        sa.Column(
            "default_shipping_address",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
    )


def downgrade() -> None:
    op.drop_column("accounts", "default_shipping_address")
