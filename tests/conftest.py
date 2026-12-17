"""Shared pytest fixtures backed by PostgreSQL 16 and table-level TRUNCATE isolation."""

from __future__ import annotations

import os
from collections.abc import Generator
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import Engine, create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session, sessionmaker

from support_agent.config import get_settings
from support_agent.db.base import Base
import support_agent.models.tables  # noqa: F401  # ensure metadata registration

BUSINESS_TABLES: tuple[str, ...] = (
    "chat_messages",
    "chat_sessions",
    "revoked_tokens",
    "accounts",
    "audit_logs",
    "refund_ledger",
    "idempotency_records",
    "approval_requests",
    "ticket_messages",
    "tickets",
    "orders",
    "tenant_risk_policies",
)

CHECKPOINT_TABLES: tuple[str, ...] = (
    "checkpoint_writes",
    "checkpoint_blobs",
    "checkpoints",
)


def _resolve_test_database_url() -> str:
    url_str = os.environ.get("TEST_DATABASE_URL") or get_settings().test_database_url
    parsed = make_url(url_str)
    db_name = parsed.database or ""
    if "test" not in db_name.lower():
        raise RuntimeError(
            f"Refusing to run tests against non-test database {db_name!r}; "
            "database name must contain 'test'."
        )
    return url_str


@pytest.fixture(scope="session")
def test_database_url() -> str:
    return _resolve_test_database_url()


@pytest.fixture(scope="session")
def db_engine(test_database_url: str) -> Generator[Engine, None, None]:
    engine = create_engine(test_database_url, pool_pre_ping=True, future=True)
    alembic_ini = Path(__file__).resolve().parent.parent / "alembic.ini"
    if alembic_ini.exists():
        cfg = Config(str(alembic_ini))
        cfg.set_main_option("sqlalchemy.url", test_database_url)
        command.upgrade(cfg, "head")
    else:
        Base.metadata.create_all(bind=engine)
    yield engine
    engine.dispose()


@pytest.fixture(scope="session")
def db_session_factory(db_engine: Engine) -> sessionmaker[Session]:
    return sessionmaker(bind=db_engine, autoflush=False, autocommit=False, expire_on_commit=False)


def truncate_all_tables(engine: Engine) -> None:
    with engine.begin() as conn:
        existing_rows = conn.execute(
            text("SELECT tablename FROM pg_tables WHERE schemaname = 'public'")
        ).scalars()
        existing = set(existing_rows)
        targets = [t for t in (*BUSINESS_TABLES, *CHECKPOINT_TABLES) if t in existing]
        if targets:
            joined = ", ".join(targets)
            conn.execute(text(f"TRUNCATE TABLE {joined} RESTART IDENTITY CASCADE"))


@pytest.fixture()
def db_session(
    db_engine: Engine, db_session_factory: sessionmaker[Session]
) -> Generator[Session, None, None]:
    truncate_all_tables(db_engine)
    session = db_session_factory()
    try:
        yield session
    finally:
        session.close()
