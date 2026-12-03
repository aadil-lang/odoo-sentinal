"""Serializable LangGraph state and output summary models for invoice monitoring."""

from __future__ import annotations

from typing import TypedDict

from pydantic import BaseModel, ConfigDict, Field

from sentinel.approvals.models import ApprovalPublicView, IssuedApprovalRequest
from sentinel.llm.models import TriageInsight
from sentinel.reconciliation.models import BillReconciliationResult
from sentinel.state.models import RunStatus


class WorkflowGraphState(TypedDict):
    """Lightweight, JSON-serializable LangGraph state (no credentials or raw invoice content)."""

    run_id: str
    checkpoint_since: str | None
    discovery_failed: bool
    candidate_bill_ids: list[int]
    eligible_bill_ids: list[int]
    current_index: int
    current_bill_id: int | None
    current_idempotency_key: str | None
    current_claimed: bool
    current_reconciled: bool
    current_reconciliation_status: str | None
    current_error: str | None
    processed_bill_ids: list[int]
    skipped_bill_ids: list[int]
    failed_bill_ids: list[int]
    max_observed_write_date: str | None
    checkpoint_advanced: bool
    run_status: str
    error_message: str | None


class WorkflowExecutionSummary(BaseModel):
    """Structured summary returned after executing or resuming a workflow run."""

    model_config = ConfigDict(frozen=True)

    run_id: str
    run_status: RunStatus
    checkpoint_since: str | None = None
    checkpoint_advanced: bool = False
    new_checkpoint: str | None = None
    discovered_bill_ids: list[int] = Field(default_factory=list)
    processed_bill_ids: list[int] = Field(default_factory=list)
    skipped_bill_ids: list[int] = Field(default_factory=list)
    failed_bill_ids: list[int] = Field(default_factory=list)
    results: list[BillReconciliationResult] = Field(default_factory=list)
    insights: list[TriageInsight] = Field(default_factory=list)
    approvals: list[ApprovalPublicView] = Field(default_factory=list)
    issued_approvals: list[IssuedApprovalRequest] = Field(default_factory=list)
    error_message: str | None = None
