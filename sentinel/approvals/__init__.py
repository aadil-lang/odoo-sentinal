"""Human Approval Gateway package for OdooSentinel."""

from sentinel.approvals.api import create_approval_app
from sentinel.approvals.gateway import (
    ApprovalGateway,
    compute_reconciliation_digest,
    requires_human_approval,
)
from sentinel.approvals.models import (
    ApprovalConfigError,
    ApprovalDecision,
    ApprovalDecisionSubmission,
    ApprovalError,
    ApprovalExpiredError,
    ApprovalNotFoundError,
    ApprovalPublicView,
    ApprovalReplayError,
    ApprovalRequestRecord,
    ApprovalStaleInvoiceError,
    ApprovalStatus,
    ApprovalTokenError,
    ApprovalUnauthorizedError,
    IssuedApprovalRequest,
)
from sentinel.approvals.tokens import (
    ApprovalTokenClaims,
    hash_approval_token,
    sign_approval_token,
    verify_approval_token,
)

__all__ = [
    "ApprovalConfigError",
    "ApprovalDecision",
    "ApprovalDecisionSubmission",
    "ApprovalError",
    "ApprovalExpiredError",
    "ApprovalGateway",
    "ApprovalNotFoundError",
    "ApprovalPublicView",
    "ApprovalReplayError",
    "ApprovalRequestRecord",
    "ApprovalStaleInvoiceError",
    "ApprovalStatus",
    "ApprovalTokenClaims",
    "ApprovalTokenError",
    "ApprovalUnauthorizedError",
    "IssuedApprovalRequest",
    "compute_reconciliation_digest",
    "create_approval_app",
    "hash_approval_token",
    "requires_human_approval",
    "sign_approval_token",
    "verify_approval_token",
]
