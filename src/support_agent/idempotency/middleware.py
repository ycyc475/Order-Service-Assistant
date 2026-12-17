"""Deterministic cross-turn idempotency, bounded retry, and timeout reconciliation."""

from __future__ import annotations

import hashlib
import json
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any, Literal

from sqlalchemy import select
from sqlalchemy.orm import Session

from support_agent.models.enums import IdempotencyStatus
from support_agent.models.tables import IdempotencyRecord


class DownstreamTransientError(Exception):
    """Retryable transient error (network timeout, HTTP 5xx, HTTP 429)."""


class DownstreamUnknownOutcomeError(Exception):
    """Write call timed out with unknown downstream state; requires reconciliation."""


class DownstreamBusinessError(Exception):
    """Deterministic non-retryable business error (0 retries)."""

    def __init__(self, error_code: str, message: str) -> None:
        super().__init__(message)
        self.error_code = error_code
        self.message = message


ReconcileStatus = Literal["SUCCEEDED", "NOT_FOUND", "UNKNOWN"]


@dataclass(frozen=True)
class ReconcileResult:
    status: ReconcileStatus
    downstream_ref_id: str | None = None
    payload: dict[str, Any] | None = None


@dataclass(frozen=True)
class ExecutionOutcome:
    status: Literal["SUCCEEDED", "REPLAYED", "BUSINESS_ERROR", "UNKNOWN_OUTCOME"]
    idempotency_key: str
    attempts: int
    payload: dict[str, Any] | None = None
    downstream_ref_id: str | None = None
    error_code: str | None = None
    error_message: str | None = None


def _normalize_value(value: Any) -> Any:
    if isinstance(value, Decimal):
        return str(value.quantize(Decimal("0.01")))
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, dict):
        return {str(k): _normalize_value(v) for k, v in sorted(value.items())}
    if isinstance(value, (list, tuple)):
        return [_normalize_value(v) for v in value]
    return value


def canonical_payload_hash(payload: dict[str, Any]) -> str:
    """Deterministic SHA-256 of normalized JSON payload."""
    normalized = _normalize_value(payload)
    encoded = json.dumps(
        normalized, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def derive_action_idempotency_key(
    tenant_id: str,
    scope_id: str,
    action_type: str,
    payload: dict[str, Any],
) -> str:
    """Derive cross-turn deterministic idempotency key WITHOUT step_seq (INV-02, REQ-RES-01)."""
    payload_hash = canonical_payload_hash(payload)
    raw = f"{tenant_id}|{scope_id}|{action_type}|{payload_hash}".encode()
    return hashlib.sha256(raw).hexdigest()


def derive_message_idempotency_key(
    tenant_id: str,
    ticket_id: str,
    message_seq: str,
) -> str:
    """Derive message-scoped idempotency key solely for append_ticket_message."""
    raw = f"{tenant_id}|{ticket_id}|APPEND_MESSAGE|{message_seq.strip()}".encode()
    return hashlib.sha256(raw).hexdigest()


class IdempotentWriteExecutor:
    """Executes side-effectful downstream writes with idempotency, retry, and reconciliation."""

    def __init__(self, *, max_attempts: int = 3, base_backoff_sec: float = 0.0) -> None:
        self.max_attempts = max(1, max_attempts)
        self.base_backoff_sec = base_backoff_sec

    def execute(
        self,
        db: Session,
        *,
        tenant_id: str,
        ticket_id: str | None,
        action_type: str,
        idempotency_key: str,
        request_hash: str,
        write_fn: Callable[[str], dict[str, Any]],
        reconcile_fn: Callable[[str], ReconcileResult],
    ) -> ExecutionOutcome:
        record = db.scalar(
            select(IdempotencyRecord)
            .where(IdempotencyRecord.idempotency_key == idempotency_key)
            .with_for_update()
        )
        if record is not None:
            if record.request_hash != request_hash:
                return ExecutionOutcome(
                    status="BUSINESS_ERROR",
                    idempotency_key=idempotency_key,
                    attempts=record.attempt_count,
                    error_code="IDEMPOTENCY_KEY_PAYLOAD_CONFLICT",
                    error_message="幂等键与已有请求载荷不一致",
                )
            if record.status == IdempotencyStatus.SUCCEEDED.value:
                return ExecutionOutcome(
                    status="REPLAYED",
                    idempotency_key=idempotency_key,
                    attempts=record.attempt_count,
                    payload=record.response_payload,
                    downstream_ref_id=record.downstream_ref_id,
                )
            record.status = IdempotencyStatus.IN_PROGRESS.value
            record.updated_at = datetime.now(UTC)
        else:
            now = datetime.now(UTC)
            record = IdempotencyRecord(
                idempotency_key=idempotency_key,
                tenant_id=tenant_id,
                ticket_id=ticket_id,
                action_type=action_type,
                request_hash=request_hash,
                status=IdempotencyStatus.IN_PROGRESS.value,
                attempt_count=0,
                created_at=now,
                updated_at=now,
            )
            db.add(record)
        db.flush()

        for attempt in range(1, self.max_attempts + 1):
            record.attempt_count = attempt
            record.updated_at = datetime.now(UTC)
            try:
                response = write_fn(idempotency_key)
            except DownstreamBusinessError as exc:
                record.status = IdempotencyStatus.FAILED_TERMINAL.value
                record.error_code = exc.error_code
                record.updated_at = datetime.now(UTC)
                db.flush()
                return ExecutionOutcome(
                    status="BUSINESS_ERROR",
                    idempotency_key=idempotency_key,
                    attempts=attempt,
                    error_code=exc.error_code,
                    error_message=exc.message,
                )
            except DownstreamUnknownOutcomeError:
                try:
                    reconciled = reconcile_fn(idempotency_key)
                except Exception:
                    reconciled = ReconcileResult(status="UNKNOWN")

                if reconciled.status == "SUCCEEDED":
                    payload = reconciled.payload or {"reconciled": True}
                    record.status = IdempotencyStatus.SUCCEEDED.value
                    record.downstream_ref_id = reconciled.downstream_ref_id
                    record.response_payload = payload
                    record.updated_at = datetime.now(UTC)
                    db.flush()
                    return ExecutionOutcome(
                        status="SUCCEEDED",
                        idempotency_key=idempotency_key,
                        attempts=attempt,
                        payload=payload,
                        downstream_ref_id=reconciled.downstream_ref_id,
                    )
                if reconciled.status == "NOT_FOUND" and attempt < self.max_attempts:
                    record.status = IdempotencyStatus.FAILED_RETRYABLE.value
                    self._sleep_backoff(attempt)
                    continue
                record.status = IdempotencyStatus.UNKNOWN_OUTCOME.value
                record.error_code = "DOWNSTREAM_UNKNOWN_OUTCOME"
                record.updated_at = datetime.now(UTC)
                db.flush()
                return ExecutionOutcome(
                    status="UNKNOWN_OUTCOME",
                    idempotency_key=idempotency_key,
                    attempts=attempt,
                    error_code="DOWNSTREAM_UNKNOWN_OUTCOME",
                    error_message="下游写操作超时且对账无法确认最终状态",
                )
            except DownstreamTransientError:
                if attempt < self.max_attempts:
                    record.status = IdempotencyStatus.FAILED_RETRYABLE.value
                    self._sleep_backoff(attempt)
                    continue
                record.status = IdempotencyStatus.UNKNOWN_OUTCOME.value
                record.error_code = "DOWNSTREAM_TRANSIENT_EXHAUSTED"
                record.updated_at = datetime.now(UTC)
                db.flush()
                return ExecutionOutcome(
                    status="UNKNOWN_OUTCOME",
                    idempotency_key=idempotency_key,
                    attempts=attempt,
                    error_code="DOWNSTREAM_TRANSIENT_EXHAUSTED",
                    error_message="下游服务瞬态异常重试耗尽",
                )
            else:
                ref_id = str(response.get("downstream_ref_id", "")) or None
                record.status = IdempotencyStatus.SUCCEEDED.value
                record.downstream_ref_id = ref_id
                record.response_payload = response
                record.error_code = None
                record.updated_at = datetime.now(UTC)
                db.flush()
                return ExecutionOutcome(
                    status="SUCCEEDED",
                    idempotency_key=idempotency_key,
                    attempts=attempt,
                    payload=response,
                    downstream_ref_id=ref_id,
                )

        record.status = IdempotencyStatus.UNKNOWN_OUTCOME.value
        db.flush()
        return ExecutionOutcome(
            status="UNKNOWN_OUTCOME",
            idempotency_key=idempotency_key,
            attempts=self.max_attempts,
            error_code="DOWNSTREAM_UNKNOWN_OUTCOME",
            error_message="下游执行结果未知",
        )

    def _sleep_backoff(self, attempt: int) -> None:
        if self.base_backoff_sec > 0:
            time.sleep(self.base_backoff_sec * (2 ** (attempt - 1)))
