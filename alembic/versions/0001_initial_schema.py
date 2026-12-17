"""Initial schema with core business tables and invariant constraints.

Revision ID: 0001_initial_schema
Revises:
Create Date: 2026-12-16 15:00:00
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0001_initial_schema"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "tenant_risk_policies",
        sa.Column("tenant_id", sa.String(length=64), nullable=False),
        sa.Column(
            "l1_refund_amount_limit",
            sa.Numeric(precision=12, scale=2),
            server_default=sa.text("50.00"),
            nullable=False,
        ),
        sa.Column(
            "l1_refund_count_30d_limit",
            sa.Integer(),
            server_default=sa.text("2"),
            nullable=False,
        ),
        sa.Column(
            "waiting_user_timeout_hours",
            sa.Integer(),
            server_default=sa.text("72"),
            nullable=False,
        ),
        sa.Column(
            "approval_timeout_hours",
            sa.Integer(),
            server_default=sa.text("24"),
            nullable=False,
        ),
        sa.Column(
            "resolved_auto_close_hours",
            sa.Integer(),
            server_default=sa.text("48"),
            nullable=False,
        ),
        sa.Column(
            "max_stalled_turns",
            sa.Integer(),
            server_default=sa.text("3"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.CheckConstraint("l1_refund_amount_limit >= 0", name="ck_policy_refund_amount_nonneg"),
        sa.CheckConstraint("l1_refund_count_30d_limit >= 0", name="ck_policy_refund_count_nonneg"),
        sa.PrimaryKeyConstraint("tenant_id"),
    )

    op.create_table(
        "orders",
        sa.Column("order_id", sa.String(length=64), nullable=False),
        sa.Column("tenant_id", sa.String(length=64), nullable=False),
        sa.Column("owner_user_id", sa.String(length=64), nullable=False),
        sa.Column("order_status", sa.String(length=32), nullable=False),
        sa.Column("paid_amount", sa.Numeric(precision=12, scale=2), nullable=False),
        sa.Column(
            "refunded_amount",
            sa.Numeric(precision=12, scale=2),
            server_default=sa.text("0.00"),
            nullable=False,
        ),
        sa.Column(
            "pending_refund_amount",
            sa.Numeric(precision=12, scale=2),
            server_default=sa.text("0.00"),
            nullable=False,
        ),
        sa.Column("risk_flagged", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("risk_flag_reason", sa.Text(), nullable=True),
        sa.Column("shipping_address", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("logistics_info", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("version", sa.Integer(), server_default=sa.text("1"), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.CheckConstraint("paid_amount >= 0", name="ck_orders_paid_amount_nonneg"),
        sa.CheckConstraint("refunded_amount >= 0", name="ck_orders_refunded_amount_nonneg"),
        sa.CheckConstraint(
            "pending_refund_amount >= 0", name="ck_orders_pending_refund_amount_nonneg"
        ),
        sa.CheckConstraint(
            "refunded_amount + pending_refund_amount <= paid_amount",
            name="ck_orders_refund_cap",
        ),
        sa.PrimaryKeyConstraint("order_id"),
    )
    op.create_index(
        "ix_orders_tenant_owner_order",
        "orders",
        ["tenant_id", "owner_user_id", "order_id"],
        unique=False,
    )

    op.create_table(
        "tickets",
        sa.Column("ticket_id", sa.String(length=64), nullable=False),
        sa.Column("tenant_id", sa.String(length=64), nullable=False),
        sa.Column("owner_user_id", sa.String(length=64), nullable=False),
        sa.Column("order_id", sa.String(length=64), nullable=False),
        sa.Column("parent_ticket_id", sa.String(length=64), nullable=True),
        sa.Column("thread_id", sa.String(length=128), nullable=False),
        sa.Column("action_type", sa.String(length=32), nullable=False),
        sa.Column("status", sa.String(length=32), nullable=False),
        sa.Column("summary", sa.Text(), nullable=False),
        sa.Column("handoff_summary", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("stalled_turns", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column(
            "state_entered_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column("closed_at", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(["order_id"], ["orders.order_id"]),
        sa.ForeignKeyConstraint(["parent_ticket_id"], ["tickets.ticket_id"]),
        sa.PrimaryKeyConstraint("ticket_id"),
    )
    op.create_index(
        "uq_active_ticket_per_order_action",
        "tickets",
        ["tenant_id", "order_id", "action_type"],
        unique=True,
        postgresql_where=sa.text(
            "status NOT IN ('CLOSED', 'CANCELLED') "
            "AND action_type IN ('REFUND', 'MODIFY_ADDRESS', 'EXPEDITE_LOGISTICS')"
        ),
    )
    op.create_index(
        "ix_tickets_owner_status",
        "tickets",
        ["tenant_id", "owner_user_id", "status"],
        unique=False,
    )
    op.create_index(
        "ix_tickets_timeout_scan",
        "tickets",
        ["status", "state_entered_at"],
        unique=False,
    )

    op.create_table(
        "ticket_messages",
        sa.Column("message_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("tenant_id", sa.String(length=64), nullable=False),
        sa.Column("ticket_id", sa.String(length=64), nullable=False),
        sa.Column("sender_type", sa.String(length=32), nullable=False),
        sa.Column("sender_id", sa.String(length=64), nullable=False),
        sa.Column("content", sa.Text(), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.ForeignKeyConstraint(["ticket_id"], ["tickets.ticket_id"]),
        sa.PrimaryKeyConstraint("message_id"),
    )
    op.create_index(
        "ix_ticket_messages_ticket_created",
        "ticket_messages",
        ["tenant_id", "ticket_id", "created_at"],
        unique=False,
    )

    op.create_table(
        "approval_requests",
        sa.Column("approval_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("tenant_id", sa.String(length=64), nullable=False),
        sa.Column("ticket_id", sa.String(length=64), nullable=False),
        sa.Column("order_id", sa.String(length=64), nullable=False),
        sa.Column("thread_id", sa.String(length=128), nullable=False),
        sa.Column("action_type", sa.String(length=32), nullable=False),
        sa.Column(
            "action_payload_snapshot", postgresql.JSONB(astext_type=sa.Text()), nullable=False
        ),
        sa.Column("order_state_snapshot", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("risk_reasons", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("idempotency_key", sa.String(length=128), nullable=False),
        sa.Column("status", sa.String(length=32), nullable=False),
        sa.Column("approver_id", sa.String(length=64), nullable=True),
        sa.Column("decision_reason", sa.Text(), nullable=True),
        sa.Column("decided_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.ForeignKeyConstraint(["order_id"], ["orders.order_id"]),
        sa.ForeignKeyConstraint(["ticket_id"], ["tickets.ticket_id"]),
        sa.PrimaryKeyConstraint("approval_id"),
        sa.UniqueConstraint("idempotency_key"),
    )
    op.create_index(
        "uq_pending_approval_per_ticket",
        "approval_requests",
        ["ticket_id"],
        unique=True,
        postgresql_where=sa.text("status = 'PENDING'"),
    )
    op.create_index(
        "ix_approval_requests_tenant_status",
        "approval_requests",
        ["tenant_id", "status", "created_at"],
        unique=False,
    )

    op.create_table(
        "idempotency_records",
        sa.Column("idempotency_key", sa.String(length=128), nullable=False),
        sa.Column("tenant_id", sa.String(length=64), nullable=False),
        sa.Column("ticket_id", sa.String(length=64), nullable=True),
        sa.Column("action_type", sa.String(length=32), nullable=False),
        sa.Column("request_hash", sa.String(length=64), nullable=False),
        sa.Column("status", sa.String(length=32), nullable=False),
        sa.Column("attempt_count", sa.Integer(), server_default=sa.text("1"), nullable=False),
        sa.Column("downstream_ref_id", sa.String(length=128), nullable=True),
        sa.Column("response_payload", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("error_code", sa.String(length=64), nullable=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.PrimaryKeyConstraint("idempotency_key"),
    )

    op.create_table(
        "refund_ledger",
        sa.Column("refund_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("tenant_id", sa.String(length=64), nullable=False),
        sa.Column("owner_user_id", sa.String(length=64), nullable=False),
        sa.Column("order_id", sa.String(length=64), nullable=False),
        sa.Column("ticket_id", sa.String(length=64), nullable=False),
        sa.Column("idempotency_key", sa.String(length=128), nullable=False),
        sa.Column("amount", sa.Numeric(precision=12, scale=2), nullable=False),
        sa.Column("execution_mode", sa.String(length=16), nullable=False),
        sa.Column("status", sa.String(length=32), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint("amount > 0", name="ck_refund_ledger_amount_pos"),
        sa.ForeignKeyConstraint(["order_id"], ["orders.order_id"]),
        sa.ForeignKeyConstraint(["ticket_id"], ["tickets.ticket_id"]),
        sa.PrimaryKeyConstraint("refund_id"),
        sa.UniqueConstraint("idempotency_key"),
    )
    op.create_index(
        "ix_refund_ledger_30d",
        "refund_ledger",
        ["tenant_id", "owner_user_id", "execution_mode", "status", "created_at"],
        unique=False,
    )

    op.create_table(
        "audit_logs",
        sa.Column("audit_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column(
            "timestamp", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column("tenant_id", sa.String(length=64), nullable=False),
        sa.Column("actor_type", sa.String(length=32), nullable=False),
        sa.Column("actor_id", sa.String(length=64), nullable=False),
        sa.Column("ticket_id", sa.String(length=64), nullable=True),
        sa.Column("order_id", sa.String(length=64), nullable=True),
        sa.Column("action_type", sa.String(length=64), nullable=False),
        sa.Column("idempotency_key", sa.String(length=128), nullable=True),
        sa.Column("from_state", sa.String(length=32), nullable=True),
        sa.Column("to_state", sa.String(length=32), nullable=True),
        sa.Column("risk_level", sa.String(length=8), nullable=True),
        sa.Column("decision_result", sa.String(length=32), nullable=False),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column(
            "metadata",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("audit_id"),
    )
    op.create_index(
        "ix_audit_logs_tenant_ticket_ts",
        "audit_logs",
        ["tenant_id", "ticket_id", "timestamp"],
        unique=False,
    )
    op.create_index(
        "ix_audit_logs_tenant_order_ts",
        "audit_logs",
        ["tenant_id", "order_id", "timestamp"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index("ix_audit_logs_tenant_order_ts", table_name="audit_logs")
    op.drop_index("ix_audit_logs_tenant_ticket_ts", table_name="audit_logs")
    op.drop_table("audit_logs")
    op.drop_index("ix_refund_ledger_30d", table_name="refund_ledger")
    op.drop_table("refund_ledger")
    op.drop_table("idempotency_records")
    op.drop_index("ix_approval_requests_tenant_status", table_name="approval_requests")
    op.drop_index("uq_pending_approval_per_ticket", table_name="approval_requests")
    op.drop_table("approval_requests")
    op.drop_index("ix_ticket_messages_ticket_created", table_name="ticket_messages")
    op.drop_table("ticket_messages")
    op.drop_index("ix_tickets_timeout_scan", table_name="tickets")
    op.drop_index("ix_tickets_owner_status", table_name="tickets")
    op.drop_index("uq_active_ticket_per_order_action", table_name="tickets")
    op.drop_table("tickets")
    op.drop_index("ix_orders_tenant_owner_order", table_name="orders")
    op.drop_table("orders")
    op.drop_table("tenant_risk_policies")
