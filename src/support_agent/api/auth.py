"""Formal password authentication & server-side token revocation endpoints (REQ-UI-AUTH-01~03)."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any, Literal, cast
from uuid import uuid4

from fastapi import APIRouter, Depends, Header, HTTPException, status
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from support_agent.audit.logger import write_audit_log
from support_agent.auth.context import (
    AuthError,
    OperatorAuthContext,
    UserAuthContext,
    sign_operator_token,
    sign_user_token,
    verify_operator_token,
    verify_user_token,
)
from support_agent.auth.dependencies import extract_bearer
from support_agent.auth.passwords import verify_password
from support_agent.config import get_settings
from support_agent.db.session import get_db
from support_agent.models.enums import ActorType, DecisionResult, RiskLevel
from support_agent.models.tables import Account, RevokedToken

auth_router = APIRouter(prefix="/api/v1/auth", tags=["auth"])


class LoginRequest(BaseModel):
    tenant_id: str = Field(..., min_length=1)
    username: str = Field(..., min_length=1)
    password: str = Field(..., min_length=1)
    channel: Literal["USER", "OPERATOR"]


def _resolve_any_token(
    token: str, db: Session
) -> tuple[Literal["USER", "OPERATOR"], UserAuthContext | OperatorAuthContext]:
    secret = get_settings().auth_signing_secret
    ctx: UserAuthContext | OperatorAuthContext | None = None
    channel: Literal["USER", "OPERATOR"] | None = None
    try:
        ctx = verify_user_token(token, secret=secret)
        channel = "USER"
    except AuthError:
        try:
            ctx = verify_operator_token(token, secret=secret)
            channel = "OPERATOR"
        except AuthError as exc:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid or expired token",
            ) from exc

    assert ctx is not None and channel is not None
    if db.get(RevokedToken, ctx.jti) is not None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Token has been revoked",
        )
    return channel, ctx


@auth_router.post("/login")
def login(body: LoginRequest, db: Session = Depends(get_db)) -> dict[str, Any]:
    account = db.scalar(
        select(Account).where(
            Account.tenant_id == body.tenant_id,
            Account.username == body.username,
            Account.channel == body.channel,
            Account.is_active.is_(True),
        )
    )
    if account is None or not verify_password(body.password, account.password_hash):
        write_audit_log(
            db,
            tenant_id=body.tenant_id,
            actor_type=(
                ActorType.HUMAN_OPERATOR if body.channel == "OPERATOR" else ActorType.USER
            ),
            actor_id=body.username,
            action_type="AUTH_LOGIN",
            risk_level=RiskLevel.NONE,
            decision_result=DecisionResult.DENIED,
            reason=f"Login failed for username={body.username} on channel={body.channel}",
        )
        db.commit()
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="用户名、密码或登录通道错误",
        )

    secret = get_settings().auth_signing_secret
    try:
        if body.channel == "USER":
            u_ctx = UserAuthContext(
                tenant_id=account.tenant_id,
                user_id=account.actor_id,
                session_id=f"sess-{uuid4().hex[:12]}",
            )
            token = sign_user_token(u_ctx, secret=secret)
        else:
            op_role = cast(
                Literal["APPROVER", "HUMAN_AGENT", "SUPERVISOR"],
                account.role,
            )
            op_ctx = OperatorAuthContext(
                tenant_id=account.tenant_id,
                operator_id=account.actor_id,
                role=op_role,
            )
            token = sign_operator_token(op_ctx, secret=secret)
    except AuthError as exc:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=str(exc)
        ) from exc

    write_audit_log(
        db,
        tenant_id=account.tenant_id,
        actor_type=(
            ActorType.HUMAN_OPERATOR if body.channel == "OPERATOR" else ActorType.USER
        ),
        actor_id=account.actor_id,
        action_type="AUTH_LOGIN",
        risk_level=RiskLevel.NONE,
        decision_result=DecisionResult.ALLOWED,
        reason=f"Authenticated on channel={body.channel} with role={account.role}",
    )
    db.commit()
    return {
        "token": token,
        "channel": account.channel,
        "tenant_id": account.tenant_id,
        "actor_id": account.actor_id,
        "username": account.username,
        "role": account.role,
        "display_name": account.display_name,
    }


@auth_router.post("/logout")
def logout(
    authorization: str | None = Header(default=None),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    token = extract_bearer(authorization)
    channel, ctx = _resolve_any_token(token, db)
    actor_id = ctx.user_id if isinstance(ctx, UserAuthContext) else ctx.operator_id
    if db.get(RevokedToken, ctx.jti) is None:
        db.add(
            RevokedToken(
                jti=ctx.jti,
                tenant_id=ctx.tenant_id,
                actor_id=actor_id,
                revoked_at=datetime.now(UTC),
            )
        )
    write_audit_log(
        db,
        tenant_id=ctx.tenant_id,
        actor_type=ActorType.HUMAN_OPERATOR if channel == "OPERATOR" else ActorType.USER,
        actor_id=actor_id,
        action_type="AUTH_LOGOUT",
        risk_level=RiskLevel.NONE,
        decision_result=DecisionResult.EXECUTED,
        reason="Token revoked on explicit logout",
    )
    db.commit()
    return {"ok": True}


@auth_router.get("/me")
def get_me(
    authorization: str | None = Header(default=None),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    token = extract_bearer(authorization)
    channel, ctx = _resolve_any_token(token, db)
    actor_id = ctx.user_id if isinstance(ctx, UserAuthContext) else ctx.operator_id
    account = db.scalar(
        select(Account).where(
            Account.tenant_id == ctx.tenant_id,
            Account.actor_id == actor_id,
            Account.channel == channel,
        )
    )
    return {
        "channel": channel,
        "tenant_id": ctx.tenant_id,
        "actor_id": actor_id,
        "role": ctx.role,
        "display_name": account.display_name if account is not None else actor_id,
        "username": account.username if account is not None else actor_id,
    }
