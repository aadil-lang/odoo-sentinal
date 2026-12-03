"""Strict Pydantic v2 schemas and enums for bounded LLM reasoning."""

from __future__ import annotations

from enum import StrEnum
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from sentinel.exceptions import OdooSentinelError
from sentinel.reconciliation.models import ReconciliationStatus


class LLMReasoningError(OdooSentinelError):
    """Base exception for bounded LLM reasoning errors."""


class LLMProviderError(LLMReasoningError):
    """Raised when the external LLM provider fails, times out, or returns an HTTP error."""


class LLMGuardrailError(LLMReasoningError):
    """Raised when an unverified request or unsafe model output violates guardrails."""


class RiskPriority(StrEnum):
    """Allowed triage priority classifications."""

    LOW = "LOW"
    MEDIUM = "MEDIUM"
    HIGH = "HIGH"
    CRITICAL = "CRITICAL"


class RecommendedAction(StrEnum):
    """Allowed next-step action classifications for human review."""

    AUTO_CLEAR_CANDIDATE = "AUTO_CLEAR_CANDIDATE"
    VERIFY_PRICE_WITH_VENDOR = "VERIFY_PRICE_WITH_VENDOR"
    VERIFY_RECEIPT_QUANTITY = "VERIFY_RECEIPT_QUANTITY"
    CHECK_DUPLICATE_SUBMISSION = "CHECK_DUPLICATE_SUBMISSION"
    REQUEST_PURCHASE_ORDER = "REQUEST_PURCHASE_ORDER"
    ESCALATE_MANUAL_REVIEW = "ESCALATE_MANUAL_REVIEW"


class ReasoningOutput(BaseModel):
    """Strict schema enforced on external LLM JSON responses."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    explanation: str = Field(min_length=10, max_length=600)
    priority: RiskPriority
    recommended_action: RecommendedAction
    next_steps: list[str] = Field(min_length=1, max_length=5)

    @field_validator("explanation")
    @classmethod
    def _validate_explanation(cls, value: str) -> str:
        cleaned = value.strip()
        if len(cleaned) < 10:
            raise ValueError("explanation must be at least 10 non-whitespace characters")
        return cleaned

    @field_validator("next_steps")
    @classmethod
    def _validate_next_steps(cls, steps: list[str]) -> list[str]:
        cleaned_steps = [step.strip() for step in steps if isinstance(step, str) and step.strip()]
        if not cleaned_steps:
            raise ValueError("next_steps must contain at least one non-empty step")
        for step in cleaned_steps:
            if len(step) > 250:
                raise ValueError("Each next step must be <= 250 characters")
        return cleaned_steps


class TriageInsight(BaseModel):
    """Final authoritative insight combining deterministic status with bounded reasoning."""

    model_config = ConfigDict(frozen=True)

    bill_id: int
    reconciliation_status: ReconciliationStatus
    explanation: str
    priority: RiskPriority
    recommended_action: RecommendedAction
    next_steps: list[str]
    source: Literal["llm", "deterministic_fallback"]
    model_name: str | None = None
    fallback_reason: str | None = None
