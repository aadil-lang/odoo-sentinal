"""Pydantic v2 models, enums, and exceptions for the Phase 7 Human Approval Gateway."""

from __future__ import annotations

from datetime import datetime
from enum import StrEnum

from pydantic import BaseModel, ConfigDict, Field, field_validator

from sentinel.exceptions import OdooSentinelError
from sentinel.llm.models import RecommendedAction, RiskPriority
from sentinel.reconciliation.models import ReconciliationStatus


class ApprovalError(OdooSentinelError):
    """Base exception for human approval gateway errors."""


class ApprovalConfigError(ApprovalError):
    """Raised when approval signing or API auth configuration is missing/weak."""


class ApprovalNotFoundError(ApprovalError):
    """Raised when a requested approval record does not exist."""


class ApprovalTokenError(ApprovalError):
    """Raised when an approval token fails signature, structure, or claim verification."""


class ApprovalExpiredError(ApprovalError):
    """Raised when an approval request or token has expired."""


class ApprovalReplayError(ApprovalError):
    """Raised when an already-decided or consumed approval token is replayed."""


class ApprovalStaleInvoiceError(ApprovalError):
    """Raised when the underlying invoice changed in Odoo after approval issuance."""


class ApprovalUnauthorizedError(ApprovalError):
    """Raised when an HTTP or caller credential is missing or invalid."""


class ApprovalStatus(StrEnum):
    """Persisted lifecycle state of an approval request."""

    PENDING = "PENDING"
    APPROVED = "APPROVED"
    REJECTED = "REJECTED"
    EXPIRED = "EXPIRED"


class ApprovalDecision(StrEnum):
    """Permitted human reviewer decisions."""

    APPROVE = "APPROVE"
    REJECT = "REJECT"


class ApprovalRequestRecord(BaseModel):
    """Persisted approval request bound to exact invoice version and reconciliation output."""

    model_config = ConfigDict(frozen=True)

    approval_id: str
    run_id: str
    bill_id: int
    idempotency_key: str
    bill_write_date: datetime | None = None
    reconciliation_status: ReconciliationStatus
    reconciliation_digest: str
    recommended_action: RecommendedAction
    priority: RiskPriority
    explanation: str
    status: ApprovalStatus
    token_jti: str
    expires_at: datetime
    decided_by: str | None = None
    decision_note: str | None = None
    decided_at: datetime | None = None
    created_at: datetime
    updated_at: datetime


class IssuedApprovalRequest(BaseModel):
    """Approval request paired with its ephemeral single-use signed token."""

    model_config = ConfigDict(frozen=True)

    request: ApprovalRequestRecord
    approval_token: str


class ApprovalDecisionSubmission(BaseModel):
    """Client payload for submitting a human decision (never supplies status or amounts)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    approval_token: str = Field(min_length=16, max_length=2048)
    decision: ApprovalDecision
    reviewer: str = Field(min_length=2, max_length=128)
    comment: str | None = Field(default=None, max_length=500)

    @field_validator("reviewer")
    @classmethod
    def _clean_reviewer(cls, value: str) -> str:
        cleaned = value.strip()
        if len(cleaned) < 2:
            raise ValueError("reviewer must contain at least 2 non-whitespace characters")
        return cleaned

    @field_validator("comment")
    @classmethod
    def _clean_comment(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        return cleaned or None


class ApprovalPublicView(BaseModel):
    """Safe external API representation (excludes token_jti, token_hash, and secrets)."""

    model_config = ConfigDict(frozen=True)

    approval_id: str
    run_id: str
    bill_id: int
    idempotency_key: str
    reconciliation_status: ReconciliationStatus
    reconciliation_digest: str
    recommended_action: RecommendedAction
    priority: RiskPriority
    explanation: str
    status: ApprovalStatus
    expires_at: datetime
    decided_by: str | None = None
    decision_note: str | None = None
    decided_at: datetime | None = None
    created_at: datetime
    updated_at: datetime

    @classmethod
    def from_record(cls, record: ApprovalRequestRecord) -> ApprovalPublicView:
        """Build a secret-safe public view from an ApprovalRequestRecord."""
        return cls(
            approval_id=record.approval_id,
            run_id=record.run_id,
            bill_id=record.bill_id,
            idempotency_key=record.idempotency_key,
            reconciliation_status=record.reconciliation_status,
            reconciliation_digest=record.reconciliation_digest,
            recommended_action=record.recommended_action,
            priority=record.priority,
            explanation=record.explanation,
            status=record.status,
            expires_at=record.expires_at,
            decided_by=record.decided_by,
            decision_note=record.decision_note,
            decided_at=record.decided_at,
            created_at=record.created_at,
            updated_at=record.updated_at,
        )
