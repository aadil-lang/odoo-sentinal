"""Pydantic v2 models and exceptions for the Phase 5 Privacy Shield."""

from __future__ import annotations

from enum import StrEnum
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from sentinel.exceptions import OdooSentinelError


class PrivacyShieldError(OdooSentinelError):
    """Base exception for all Privacy Shield errors (fail-closed)."""


class PrivacyDetectionError(PrivacyShieldError):
    """Raised when deterministic PII detection fails or receives invalid input."""


class PrivacyVerificationError(PrivacyShieldError):
    """Raised when post-sanitization verification detects leaked or unmasked PII."""


class SensitiveCategory(StrEnum):
    """Supported sensitive data categories for deterministic detection and tokenization."""

    VENDOR_NAME = "VENDOR_NAME"
    EMAIL = "EMAIL"
    PHONE = "PHONE"
    TAX_ID = "TAX_ID"
    IBAN = "IBAN"
    BANK_ACCOUNT = "BANK_ACCOUNT"
    CUSTOM_SECRET = "CUSTOM_SECRET"


class SanitizationReport(BaseModel):
    """Metadata-only sanitization report (contains zero raw PII)."""

    model_config = ConfigDict(frozen=True)

    verified: bool
    token_count: int
    findings_by_category: dict[str, int] = Field(default_factory=dict)
    tokens_issued: list[str] = Field(default_factory=list)


class SanitizedBundle(BaseModel):
    """Sanitized JSON-serializable payload and metadata-only verification report."""

    model_config = ConfigDict(frozen=True)

    payload: dict[str, Any]
    report: SanitizationReport
