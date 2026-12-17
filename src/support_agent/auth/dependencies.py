"""FastAPI synchronous authentication dependencies with server-side token revocation checks."""

from __future__ import annotations

from collections.abc import Callable

from fastapi import Depends, Header, HTTPException, status
from sqlalchemy.orm import Session

from support_agent.auth.context import (
    AuthError,
    OperatorAuthContext,
    UserAuthContext,
    verify_operator_token,
    verify_user_token,
)
from support_agent.config import get_settings
from support_agent.db.session import get_db
from support_agent.models.tables import RevokedToken


def extract_bearer(authorization: str | None) -> str:
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing or invalid Authorization Bearer token",
        )
    return authorization.removeprefix("Bearer ").strip()


def get_user_auth_context(
    authorization: str | None = Header(default=None),
    db: Session = Depends(get_db),
) -> UserAuthContext:
    token = extract_bearer(authorization)
    try:
        ctx = verify_user_token(token, secret=get_settings().auth_signing_secret)
    except AuthError as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=str(exc),
        ) from exc
    if db.get(RevokedToken, ctx.jti) is not None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Token has been revoked",
        )
    return ctx


def get_operator_auth_context(
    authorization: str | None = Header(default=None),
    db: Session = Depends(get_db),
) -> OperatorAuthContext:
    token = extract_bearer(authorization)
    try:
        ctx = verify_operator_token(token, secret=get_settings().auth_signing_secret)
    except AuthError as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=str(exc),
        ) from exc
    if db.get(RevokedToken, ctx.jti) is not None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Token has been revoked",
        )
    return ctx


def require_operator_roles(
    *allowed_roles: str,
) -> Callable[[OperatorAuthContext], OperatorAuthContext]:
    allowed = frozenset(allowed_roles)

    def _checker(
        op_ctx: OperatorAuthContext = Depends(get_operator_auth_context),
    ) -> OperatorAuthContext:
        if op_ctx.role not in allowed:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Insufficient operator role",
            )
        return op_ctx

    return _checker
