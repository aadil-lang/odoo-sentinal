"""HMAC-SHA256 signed single-use approval tokens bound to invoice state."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
from datetime import datetime
from typing import Any

from pydantic import BaseModel, ConfigDict

from sentinel.approvals.models import (
    ApprovalConfigError,
    ApprovalExpiredError,
    ApprovalTokenError,
)
from sentinel.state.models import ensure_utc, utc_now

MIN_SIGNING_SECRET_LEN = 16


class ApprovalTokenClaims(BaseModel):
    """Signed claims embedded in a single-use human approval token."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    approval_id: str
    run_id: str
    bill_id: int
    idempotency_key: str
    reconciliation_digest: str
    recommended_action: str
    jti: str
    iat: int
    exp: int


def _b64url_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64url_decode(encoded: str) -> bytes:
    padding = "=" * (-len(encoded) % 4)
    return base64.urlsafe_b64decode((encoded + padding).encode("ascii"))


def hash_approval_token(token: str) -> str:
    """Compute SHA-256 hex digest of an issued token for server-side verification."""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def validate_signing_secret(secret: str) -> bytes:
    """Ensure the HMAC signing secret is configured and meets minimum length."""
    if not isinstance(secret, str) or len(secret.strip()) < MIN_SIGNING_SECRET_LEN:
        raise ApprovalConfigError(
            f"Approval signing secret must be at least {MIN_SIGNING_SECRET_LEN} characters."
        )
    return secret.encode("utf-8")


def sign_approval_token(
    claims: ApprovalTokenClaims,
    *,
    signing_secret: str,
) -> str:
    """Sign ApprovalTokenClaims with HMAC-SHA256 into a compact URL-safe token."""
    key = validate_signing_secret(signing_secret)
    payload_bytes = json.dumps(
        claims.model_dump(mode="json"),
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    payload_b64 = _b64url_encode(payload_bytes)
    sig = hmac.new(key, payload_b64.encode("ascii"), hashlib.sha256).digest()
    return f"{payload_b64}.{_b64url_encode(sig)}"


def verify_approval_token(
    token: str,
    *,
    signing_secret: str,
    now: datetime | None = None,
) -> ApprovalTokenClaims:
    """Verify HMAC-SHA256 signature, structure, and expiry of an approval token."""
    key = validate_signing_secret(signing_secret)
    if not isinstance(token, str) or "." not in token:
        raise ApprovalTokenError("Malformed approval token.")
    parts = token.split(".")
    if len(parts) != 2 or not parts[0] or not parts[1]:
        raise ApprovalTokenError("Malformed approval token.")

    payload_b64, sig_b64 = parts
    expected_sig = hmac.new(key, payload_b64.encode("ascii"), hashlib.sha256).digest()
    try:
        provided_sig = _b64url_decode(sig_b64)
    except Exception as exc:
        raise ApprovalTokenError("Invalid approval token signature encoding.") from exc

    if not hmac.compare_digest(expected_sig, provided_sig):
        raise ApprovalTokenError("Invalid approval token signature.")

    try:
        raw_json = _b64url_decode(payload_b64).decode("utf-8")
        data: Any = json.loads(raw_json)
        claims = ApprovalTokenClaims.model_validate(data)
    except Exception as exc:
        raise ApprovalTokenError("Invalid approval token claims.") from exc

    current_ts = int(ensure_utc(now or utc_now()).timestamp())
    if current_ts >= claims.exp:
        raise ApprovalExpiredError(f"Approval token for {claims.approval_id!r} has expired.")

    return claims
