"""Server-side authentication contexts and channel-isolated HMAC token verification."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
from typing import Any, Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, ValidationError


class AuthError(Exception):
    """Raised when authentication credentials are missing, malformed, or invalid."""


class AuthorizationError(Exception):
    """Raised when an authenticated actor lacks permission for an action."""


class UserAuthContext(BaseModel):
    """Immutable server-injected end-user authentication context (INV-01)."""

    model_config = ConfigDict(frozen=True)

    tenant_id: str
    user_id: str
    session_id: str
    role: Literal["USER"] = "USER"
    jti: str = Field(default_factory=lambda: uuid4().hex)


class OperatorAuthContext(BaseModel):
    """Immutable server-injected operator authentication context (INV-04)."""

    model_config = ConfigDict(frozen=True)

    tenant_id: str
    operator_id: str
    role: Literal["APPROVER", "HUMAN_AGENT", "SUPERVISOR"]
    jti: str = Field(default_factory=lambda: uuid4().hex)


def _b64_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64_decode(encoded: str) -> bytes:
    padding = "=" * (-len(encoded) % 4)
    try:
        return base64.urlsafe_b64decode((encoded + padding).encode("ascii"))
    except Exception as exc:
        raise AuthError("Malformed token encoding") from exc


def _require_secret(secret: str) -> bytes:
    if not secret:
        raise AuthError("AUTH_SIGNING_SECRET is not configured")
    return secret.encode("utf-8")


def _sign_envelope(channel: str, payload: dict[str, Any], *, secret: str) -> str:
    key = _require_secret(secret)
    envelope = {"channel": channel, "payload": payload}
    body_bytes = json.dumps(envelope, sort_keys=True, separators=(",", ":")).encode("utf-8")
    body_b64 = _b64_encode(body_bytes)
    sig = hmac.new(key, body_b64.encode("ascii"), hashlib.sha256).digest()
    return f"{body_b64}.{_b64_encode(sig)}"


def _verify_envelope(token: str, *, expected_channel: str, secret: str) -> dict[str, Any]:
    key = _require_secret(secret)
    parts = token.split(".")
    if len(parts) != 2:
        raise AuthError("Invalid token format")
    body_b64, sig_b64 = parts
    expected_sig = _b64_encode(hmac.new(key, body_b64.encode("ascii"), hashlib.sha256).digest())
    if not hmac.compare_digest(sig_b64, expected_sig):
        raise AuthError("Invalid token signature")
    try:
        envelope = json.loads(_b64_decode(body_b64).decode("utf-8"))
    except Exception as exc:
        raise AuthError("Invalid token payload") from exc
    if not isinstance(envelope, dict) or envelope.get("channel") != expected_channel:
        raise AuthError("Token channel mismatch")
    payload = envelope.get("payload")
    if not isinstance(payload, dict):
        raise AuthError("Missing token claims")
    return payload


def sign_user_token(ctx: UserAuthContext, *, secret: str) -> str:
    return _sign_envelope("USER", ctx.model_dump(mode="json"), secret=secret)


def verify_user_token(token: str, *, secret: str) -> UserAuthContext:
    claims = _verify_envelope(token, expected_channel="USER", secret=secret)
    try:
        return UserAuthContext.model_validate(claims)
    except ValidationError as exc:
        raise AuthError("Invalid user token claims") from exc


def sign_operator_token(ctx: OperatorAuthContext, *, secret: str) -> str:
    return _sign_envelope("OPERATOR", ctx.model_dump(mode="json"), secret=secret)


def verify_operator_token(token: str, *, secret: str) -> OperatorAuthContext:
    claims = _verify_envelope(token, expected_channel="OPERATOR", secret=secret)
    try:
        return OperatorAuthContext.model_validate(claims)
    except ValidationError as exc:
        raise AuthError("Invalid operator token claims") from exc
