"""Pydantic v2 models, state machines, and exceptions for durable workflow state."""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from sentinel.exceptions import OdooSentinelError


class StateError(OdooSentinelError):
    """Base exception for durable workflow state errors."""


class InvalidStateTransitionError(StateError):
    """Raised when an invalid run or invoice state transition is attempted."""


class StateNotFoundError(StateError):
    """Raised when a requested run, invoice, or record does not exist in state."""


class RunStatus(StrEnum):
    """Lifecycle status of an invoice-triage workflow run."""

    PENDING = "PENDING"
    RUNNING = "RUNNING"
    AWAITING_APPROVAL = "AWAITING_APPROVAL"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"
    INTERRUPTED = "INTERRUPTED"


class InvoiceState(StrEnum):
    """Processing state of a single vendor bill in Sentinel's operational store."""

    DISCOVERED = "DISCOVERED"
    CLAIMED = "CLAIMED"
    RECONCILED = "RECONCILED"
    AWAITING_APPROVAL = "AWAITING_APPROVAL"
    APPROVED = "APPROVED"
    REJECTED = "REJECTED"
    FAILED = "FAILED"
    SKIPPED = "SKIPPED"


VALID_RUN_TRANSITIONS: dict[RunStatus, frozenset[RunStatus]] = {
    RunStatus.PENDING: frozenset({RunStatus.RUNNING, RunStatus.FAILED, RunStatus.INTERRUPTED}),
    RunStatus.RUNNING: frozenset(
        {RunStatus.COMPLETED, RunStatus.FAILED, RunStatus.INTERRUPTED, RunStatus.AWAITING_APPROVAL}
    ),
    RunStatus.AWAITING_APPROVAL: frozenset(
        {RunStatus.RUNNING, RunStatus.COMPLETED, RunStatus.FAILED}
    ),
    RunStatus.INTERRUPTED: frozenset({RunStatus.RUNNING, RunStatus.FAILED}),
    RunStatus.FAILED: frozenset({RunStatus.RUNNING}),
    RunStatus.COMPLETED: frozenset(),
}

VALID_INVOICE_TRANSITIONS: dict[InvoiceState, frozenset[InvoiceState]] = {
    InvoiceState.DISCOVERED: frozenset(
        {InvoiceState.CLAIMED, InvoiceState.SKIPPED, InvoiceState.FAILED}
    ),
    InvoiceState.CLAIMED: frozenset(
        {InvoiceState.RECONCILED, InvoiceState.FAILED, InvoiceState.DISCOVERED}
    ),
    InvoiceState.FAILED: frozenset({InvoiceState.CLAIMED, InvoiceState.DISCOVERED}),
    InvoiceState.SKIPPED: frozenset({InvoiceState.CLAIMED, InvoiceState.DISCOVERED}),
    InvoiceState.RECONCILED: frozenset({InvoiceState.AWAITING_APPROVAL}),
    InvoiceState.AWAITING_APPROVAL: frozenset(
        {InvoiceState.APPROVED, InvoiceState.REJECTED, InvoiceState.DISCOVERED}
    ),
    InvoiceState.APPROVED: frozenset(),
    InvoiceState.REJECTED: frozenset(),
}


def utc_now() -> datetime:
    """Return current timezone-aware UTC datetime."""
    return datetime.now(UTC)


def ensure_utc(dt: datetime) -> datetime:
    """Ensure a datetime is timezone-aware and normalized to UTC."""
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def make_invoice_idempotency_key(bill_id: int, write_date: datetime | str | None) -> str:
    """Generate a deterministic, stable idempotency key for a (bill_id, write_date) pair."""
    if isinstance(write_date, datetime):
        wd_part = ensure_utc(write_date).isoformat()
    elif isinstance(write_date, str) and write_date.strip():
        parsed = datetime.fromisoformat(write_date.strip().replace(" ", "T"))
        wd_part = ensure_utc(parsed).isoformat()
    else:
        wd_part = "none"
    raw = f"odoo:account.move:{bill_id}:write_date:{wd_part}"
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]
    return f"bill-{bill_id}-{digest}"


class WorkflowRunRecord(BaseModel):
    """Persisted workflow run record."""

    model_config = ConfigDict(frozen=True)

    run_id: str
    workflow_name: str
    status: RunStatus
    idempotency_key: str | None = None
    checkpoint_cursor: str | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)
    error_message: str | None = None
    created_at: datetime
    updated_at: datetime
    started_at: datetime | None = None
    completed_at: datetime | None = None


class InvoiceStateRecord(BaseModel):
    """Persisted processing state for a vendor bill."""

    model_config = ConfigDict(frozen=True)

    bill_id: int
    partner_id: int | None = None
    bill_ref: str | None = None
    state: InvoiceState
    last_write_date: datetime | None = None
    idempotency_key: str
    claimed_by_run_id: str | None = None
    claimed_at: datetime | None = None
    last_error: str | None = None
    updated_at: datetime


class ClaimResult(BaseModel):
    """Outcome of an atomic invoice claim attempt."""

    model_config = ConfigDict(frozen=True)

    claimed: bool
    bill_id: int
    idempotency_key: str
    state: InvoiceState
    claimed_by_run_id: str | None = None
    reason: str


class WorkflowEventRecord(BaseModel):
    """Immutable append-only audit event for workflow and invoice state changes."""

    model_config = ConfigDict(frozen=True)

    event_id: int
    run_id: str | None = None
    bill_id: int | None = None
    event_type: str
    from_state: str | None = None
    to_state: str | None = None
    payload: dict[str, Any] = Field(default_factory=dict)
    created_at: datetime


class PollingCheckpoint(BaseModel):
    """Incremental Odoo polling checkpoint."""

    model_config = ConfigDict(frozen=True)

    source_name: str
    last_write_date: datetime
    last_run_id: str | None = None
    updated_at: datetime


class RunResumeSummary(BaseModel):
    """State summary returned when resuming an interrupted or failed workflow run."""

    model_config = ConfigDict(frozen=True)

    run: WorkflowRunRecord
    completed_steps: list[str] = Field(default_factory=list)
    released_bill_ids: list[int] = Field(default_factory=list)
    reconciled_bill_ids: list[int] = Field(default_factory=list)
    pending_bill_ids: list[int] = Field(default_factory=list)
