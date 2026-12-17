"""Slice P2-1 black-box TDD tests: formal login, scrypt hashing, logout revocation, no dev/token."""

from __future__ import annotations

from collections.abc import Generator

import pytest
from fastapi.testclient import TestClient
from langgraph.checkpoint.postgres import PostgresSaver
from psycopg_pool import ConnectionPool
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from support_agent.agent import to_psycopg_conninfo
from support_agent.auth.passwords import hash_password, verify_password
from support_agent.config import get_settings
from support_agent.main import create_app
from support_agent.models import AuditLog

TEST_SECRET = "p2-slice1-test-ephemeral-signing-secret"


@pytest.fixture()
def pg_checkpointer(test_database_url: str) -> Generator[PostgresSaver, None, None]:
    conninfo = to_psycopg_conninfo(test_database_url)
    with ConnectionPool(
        conninfo=conninfo,
        min_size=1,
        max_size=4,
        kwargs={"autocommit": True, "prepare_threshold": 0},
    ) as pool:
        saver = PostgresSaver(pool)
        saver.setup()
        yield saver


def test_scrypt_password_hashing_and_verification() -> None:
    raw = "StrongPass!2026"
    h1 = hash_password(raw)
    h2 = hash_password(raw)
    assert h1 != raw
    assert h1 != h2  # unique random salt per hash
    assert verify_password(raw, h1) is True
    assert verify_password("WrongPass", h1) is False


def test_formal_login_logout_revocation_and_dev_token_removed(
    db_session: Session,
    db_session_factory: sessionmaker[Session],
    pg_checkpointer: PostgresSaver,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _ = db_session
    monkeypatch.setenv("AUTH_SIGNING_SECRET", TEST_SECRET)
    monkeypatch.setenv("ENABLE_DEV_SEED", "true")
    monkeypatch.delenv("LLM_API_KEY", raising=False)
    monkeypatch.delenv("DASHSCOPE_API_KEY", raising=False)
    get_settings.cache_clear()

    app = create_app(checkpointer=pg_checkpointer, session_factory=db_session_factory)
    client = TestClient(app)

    # 1. /api/v1/dev/token MUST be completely removed (404 even when ENABLE_DEV_SEED=true).
    old_dev_tok = client.post(
        "/api/v1/dev/token",
        json={"channel": "USER", "tenant_id": "tenant-demo", "actor_id": "user-demo-1"},
    )
    assert old_dev_tok.status_code == 404

    # 2. Seed demo accounts + orders.
    seed = client.post("/api/v1/dev/seed")
    assert seed.status_code == 200
    assert "seeded_accounts" in seed.json()

    # 3. Wrong password returns 401 and NEVER logs password in audit_logs.
    bad = client.post(
        "/api/v1/auth/login",
        json={
            "tenant_id": "tenant-demo",
            "username": "op-demo-1",
            "password": "SuperSecretWrongPassword999",
            "channel": "OPERATOR",
        },
    )
    assert bad.status_code == 401
    with db_session_factory() as s:
        audits = list(s.scalars(select(AuditLog)).all())
        for a in audits:
            assert "SuperSecretWrongPassword999" not in a.reason

    # 4. Cross-channel login (operator account trying USER channel) returns 401.
    cross = client.post(
        "/api/v1/auth/login",
        json={
            "tenant_id": "tenant-demo",
            "username": "op-demo-1",
            "password": "demo-password-123",
            "channel": "USER",
        },
    )
    assert cross.status_code == 401

    # 5. Valid operator login succeeds and /me returns profile.
    ok = client.post(
        "/api/v1/auth/login",
        json={
            "tenant_id": "tenant-demo",
            "username": "op-demo-1",
            "password": "demo-password-123",
            "channel": "OPERATOR",
        },
    )
    assert ok.status_code == 200
    token = ok.json()["token"]
    assert ok.json()["role"] == "SUPERVISOR"

    me = client.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {token}"})
    assert me.status_code == 200
    assert me.json()["actor_id"] == "op-demo-1"
    assert me.json()["channel"] == "OPERATOR"

    # 6. Logout revokes token immediately -> subsequent /me and operator API return 401!
    out = client.post("/api/v1/auth/logout", headers={"Authorization": f"Bearer {token}"})
    assert out.status_code == 200
    assert (
        client.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {token}"}).status_code
        == 401
    )
    assert (
        client.get(
            "/api/v1/operator/approvals", headers={"Authorization": f"Bearer {token}"}
        ).status_code
        == 401
    )
