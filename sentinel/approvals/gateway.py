"""Server-side Human Approval Gateway coordinating signed tokens, state, and workflow."""

from __future__ import annotations

import hashlib
import secrets
import uuid
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Any

from sentinel.approvals.models import (
    ApprovalDecisionSubmission,
    ApprovalPublicView,
    ApprovalRequestRecord,
    ApprovalStatus,
    ApprovalTokenError,
    IssuedApprovalRequest,
)
from sentinel.approvals.tokens import (
    ApprovalTokenClaims,
    hash_approval_token,
    sign_approval_token,
    validate_signing_secret,
    verify_approval_token,
)
from sentinel.llm.models import RecommendedAction, RiskPriority, TriageInsight
from sentinel.models.odoo import OdooVendorBill
from sentinel.reconciliation.models import BillReconciliationResult, ReconciliationStatus
from sentinel.state.models import ensure_utc, make_invoice_idempotency_key, utc_now
from sentinel.state.repository import StateRepository


def compute_reconciliation_digest(result: BillReconciliationResult) -> str:
    """Compute a deterministic SHA-256 digest binding an exact reconciliation outcome."""
    canonical = result.model_dump_json()
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def requires_human_approval(
    reconciliation: BillReconciliationResult,
    insight: TriageInsight | None = None,
) -> bool:
    """Determine deterministically whether an invoice requires human approval."""
    if reconciliation.status != ReconciliationStatus.MATCHED:
        return True
    return insight is not None and (
        insight.priority in (RiskPriority.HIGH, RiskPriority.CRITICAL)
        or insight.recommended_action != RecommendedAction.AUTO_CLEAR_CANDIDATE
    )


class ApprovalGateway:
    """Issues, verifies, and atomically consumes signed single-use approval requests."""

    def __init__(
        self,
        *,
        state_repo: StateRepository,
        signing_secret: str,
        default_ttl_seconds: int = 3600,
        now_fn: Callable[[], datetime] = utc_now,
        on_decision_callback: Callable[[str], Any] | None = None,
    ) -> None:
        validate_signing_secret(signing_secret)
        self.state_repo = state_repo
        self._signing_secret = signing_secret
        self.default_ttl_seconds = default_ttl_seconds
        self._now_fn = now_fn
        self._on_decision_callback = on_decision_callback

    def __repr__(self) -> str:
        return f"ApprovalGateway(default_ttl_seconds={self.default_ttl_seconds})"

    __str__ = __repr__

    def set_decision_callback(self, callback: Callable[[str], Any]) -> None:
        """Register a callback invoked after a human approval/rejection decision is committed."""
        self._on_decision_callback = callback

    def request_approval(
        self,
        *,
        run_id: str,
        bill: OdooVendorBill,
        reconciliation: BillReconciliationResult,
        insight: TriageInsight,
        ttl_seconds: int | None = None,
    ) -> IssuedApprovalRequest:
        """Create a durable PENDING approval request and sign a single-use token."""
        now = ensure_utc(self._now_fn())
        ttl = ttl_seconds if ttl_seconds is not None else self.default_ttl_seconds
        expires_at = now + timedelta(seconds=ttl)

        approval_id = f"apr-{uuid.uuid4().hex[:16]}"
        jti = secrets.token_urlsafe(24)
        idempotency_key = make_invoice_idempotency_key(bill.id, bill.write_date)
        recon_digest = compute_reconciliation_digest(reconciliation)

        claims = ApprovalTokenClaims(
            approval_id=approval_id,
            run_id=run_id,
            bill_id=bill.id,
            idempotency_key=idempotency_key,
            reconciliation_digest=recon_digest,
            recommended_action=insight.recommended_action.value,
            jti=jti,
            iat=int(now.timestamp()),
            exp=int(expires_at.timestamp()),
        )
        token = sign_approval_token(claims, signing_secret=self._signing_secret)
        token_hash = hash_approval_token(token)

        record = self.state_repo.create_approval_request(
            approval_id=approval_id,
            run_id=run_id,
            bill_id=bill.id,
            idempotency_key=idempotency_key,
            bill_write_date=bill.write_date,
            reconciliation_status=reconciliation.status,
            reconciliation_digest=recon_digest,
            recommended_action=insight.recommended_action,
            priority=insight.priority,
            explanation=insight.explanation,
            token_jti=jti,
            token_hash=token_hash,
            expires_at=expires_at,
        )
        return IssuedApprovalRequest(request=record, approval_token=token)

    def submit_decision(
        self,
        approval_id: str,
        submission: ApprovalDecisionSubmission,
        *,
        resume_workflow: bool = True,
    ) -> ApprovalRequestRecord:
        """Verify token signature/expiry/invoice version and atomically consume the decision."""
        now = ensure_utc(self._now_fn())
        claims = verify_approval_token(
            submission.approval_token,
            signing_secret=self._signing_secret,
            now=now,
        )
        if claims.approval_id != approval_id:
            raise ApprovalTokenError("Approval token does not match target approval_id.")

        token_hash = hash_approval_token(submission.approval_token)
        decided = self.state_repo.consume_approval_decision(
            approval_id=approval_id,
            decision=submission.decision,
            reviewer=submission.reviewer,
            comment=submission.comment,
            token_jti=claims.jti,
            token_hash=token_hash,
            claim_bill_id=claims.bill_id,
            claim_idempotency_key=claims.idempotency_key,
            claim_reconciliation_digest=claims.reconciliation_digest,
            claim_recommended_action=claims.recommended_action,
            now=now,
        )
        if resume_workflow and self._on_decision_callback is not None:
            self._on_decision_callback(decided.run_id)
        return decided

    def expire_stale_approvals(self) -> list[str]:
        """Mark all expired PENDING approvals as EXPIRED."""
        return self.state_repo.expire_pending_approvals(now=ensure_utc(self._now_fn()))

    def get_public_approval(self, approval_id: str) -> ApprovalPublicView:
        """Fetch a secret-safe view of one approval request."""
        return ApprovalPublicView.from_record(self.state_repo.get_approval_request(approval_id))

    def list_public_approvals(
        self,
        *,
        status: ApprovalStatus | None = None,
        run_id: str | None = None,
    ) -> list[ApprovalPublicView]:
        """List secret-safe views of approval requests."""
        records = self.state_repo.list_approval_requests(status=status, run_id=run_id)
        return [ApprovalPublicView.from_record(r) for r in records]
