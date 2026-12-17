"""Append-only audit logging and sensitive field sanitization (REQ-AUD-01/02, INV-07)."""

from __future__ import annotations

import re
from datetime import UTC, datetime
from typing import Any

from sqlalchemy.orm import Session

from support_agent.models.enums import ActorType, DecisionResult, RiskLevel
from support_agent.models.tables import AuditLog

_SENSITIVE_KEY_MARKERS: tuple[str, ...] = (
    "secret",
    "token",
    "password",
    "passwd",
    "api_key",
    "apikey",
    "authorization",
    "credential",
    "private_key",
)

_BEARER_RE = re.compile(r"(Bearer\s+)[A-Za-z0-9._\-+/=]+", re.IGNORECASE)
_API_KEY_RE = re.compile(r"\b(sk-[A-Za-z0-9]{8,}|ghp_[A-Za-z0-9]{10,})\b")
_PHONE_RE = re.compile(r"\b(1[3-9]\d)\d{4}(\d{4})\b")


def sanitize_text(text: str) -> str:
    """Redact credentials, bearer tokens, and phone numbers from audit reasons."""
    cleaned = _BEARER_RE.sub(r"\1[REDACTED]", text)
    cleaned = _API_KEY_RE.sub("[REDACTED_KEY]", cleaned)
    cleaned = _PHONE_RE.sub(r"\1****\2", cleaned)
    return cleaned


def sanitize_metadata(data: dict[str, Any] | None) -> dict[str, Any]:
    """Recursively redact sensitive keys and string values before audit persistence."""
    if not data:
        return {}
    return _sanitize_mapping(data)


def _sanitize_mapping(mapping: dict[str, Any]) -> dict[str, Any]:
    sanitized: dict[str, Any] = {}
    for key, value in mapping.items():
        lower_key = str(key).lower()
        if any(marker in lower_key for marker in _SENSITIVE_KEY_MARKERS):
            sanitized[key] = "[REDACTED]"
        else:
            sanitized[key] = _sanitize_value(value)
    return sanitized


def _sanitize_value(value: Any) -> Any:
    if isinstance(value, str):
        return sanitize_text(value)
    if isinstance(value, dict):
        return _sanitize_mapping(value)
    if isinstance(value, list):
        return [_sanitize_value(item) for item in value]
    return value


def write_audit_log(
    db: Session,
    *,
    tenant_id: str,
    actor_type: ActorType,
    actor_id: str,
    action_type: str,
    decision_result: DecisionResult,
    reason: str,
    ticket_id: str | None = None,
    order_id: str | None = None,
    idempotency_key: str | None = None,
    from_state: str | None = None,
    to_state: str | None = None,
    risk_level: RiskLevel = RiskLevel.NONE,
    metadata: dict[str, Any] | None = None,
) -> AuditLog:
    """Insert an append-only sanitized audit log entry within the caller's DB transaction."""
    entry = AuditLog(
        timestamp=datetime.now(UTC),
        tenant_id=tenant_id,
        actor_type=actor_type.value,
        actor_id=actor_id,
        ticket_id=ticket_id,
        order_id=order_id,
        action_type=action_type,
        idempotency_key=idempotency_key,
        from_state=from_state,
        to_state=to_state,
        risk_level=risk_level.value,
        decision_result=decision_result.value,
        reason=sanitize_text(reason),
        metadata_=sanitize_metadata(metadata),
    )
    db.add(entry)
    db.flush()
    return entry
