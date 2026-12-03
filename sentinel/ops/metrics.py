"""Thread-safe operational metrics registry for OdooSentinel."""

from __future__ import annotations

import threading
from collections import Counter
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from sentinel.approvals.models import ApprovalStatus
from sentinel.reconciliation.models import BillReconciliationResult
from sentinel.state.repository import StateRepository


class MetricsSnapshot(BaseModel):
    """JSON-serializable snapshot of Sentinel's operational metrics."""

    model_config = ConfigDict(frozen=True)

    invoices_discovered: int = 0
    invoices_reconciled: int = 0
    invoices_skipped: int = 0
    invoices_failed: int = 0
    classifications: dict[str, int] = Field(default_factory=dict)
    approvals_pending: int = 0
    approvals_approved: int = 0
    approvals_rejected: int = 0
    approvals_expired: int = 0
    llm_requests: int = 0
    llm_failures: int = 0
    llm_retries: int = 0
    llm_budget_fallbacks: int = 0
    llm_prompt_tokens: int = 0
    llm_completion_tokens: int = 0
    llm_total_tokens: int = 0
    workflow_runs_total: int = 0
    workflow_runs_completed: int = 0
    workflow_runs_failed: int = 0
    workflow_recovery_events: int = 0
    workflow_last_duration_seconds: float = 0.0
    workflow_total_duration_seconds: float = 0.0


class OperationalMetrics:
    """Thread-safe operational metrics collector backed by SQLite state reconciliation."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._invoices_discovered = 0
        self._invoices_reconciled = 0
        self._invoices_skipped = 0
        self._invoices_failed = 0
        self._classifications: Counter[str] = Counter()
        self._llm_requests = 0
        self._llm_failures = 0
        self._llm_retries = 0
        self._llm_budget_fallbacks = 0
        self._llm_prompt_tokens = 0
        self._llm_completion_tokens = 0
        self._llm_total_tokens = 0
        self._workflow_runs_total = 0
        self._workflow_runs_completed = 0
        self._workflow_runs_failed = 0
        self._workflow_recovery_events = 0
        self._workflow_last_duration_seconds = 0.0
        self._workflow_total_duration_seconds = 0.0

    def record_workflow_run(
        self,
        *,
        discovered: int,
        processed: int,
        skipped: int,
        failed: int,
        results: list[BillReconciliationResult],
        completed: bool,
        run_failed: bool,
        duration_seconds: float,
    ) -> None:
        with self._lock:
            self._invoices_discovered += discovered
            self._invoices_reconciled += processed
            self._invoices_skipped += skipped
            self._invoices_failed += failed
            for res in results:
                self._classifications[res.status.value] += 1
            self._workflow_runs_total += 1
            if completed:
                self._workflow_runs_completed += 1
            if run_failed:
                self._workflow_runs_failed += 1
            self._workflow_last_duration_seconds = round(duration_seconds, 6)
            self._workflow_total_duration_seconds = round(
                self._workflow_total_duration_seconds + duration_seconds,
                6,
            )

    def record_recovery_events(self, count: int = 1) -> None:
        with self._lock:
            self._workflow_recovery_events += count

    def record_llm_call(
        self,
        *,
        succeeded: bool,
        retries: int = 0,
        prompt_tokens: int = 0,
        completion_tokens: int = 0,
        total_tokens: int = 0,
        budget_exhausted: bool = False,
    ) -> None:
        with self._lock:
            if budget_exhausted:
                self._llm_budget_fallbacks += 1
                return
            self._llm_requests += 1
            if not succeeded:
                self._llm_failures += 1
            self._llm_retries += retries
            self._llm_prompt_tokens += prompt_tokens
            self._llm_completion_tokens += completion_tokens
            self._llm_total_tokens += total_tokens

    def snapshot(self, state_repo: StateRepository | None = None) -> MetricsSnapshot:
        """Return an immutable snapshot enriched with live SQLite approval gauges."""
        pending = approved = rejected = expired = 0
        recovery_events_db = 0
        if state_repo is not None:
            approvals = state_repo.list_approval_requests()
            counts = Counter(a.status for a in approvals)
            pending = counts[ApprovalStatus.PENDING]
            approved = counts[ApprovalStatus.APPROVED]
            rejected = counts[ApprovalStatus.REJECTED]
            expired = counts[ApprovalStatus.EXPIRED]
            events = state_repo.list_workflow_events()
            recovery_events_db = sum(
                1 for e in events if e.event_type in ("RUN_INTERRUPTED", "RUN_RESUMED")
            )

        with self._lock:
            return MetricsSnapshot(
                invoices_discovered=self._invoices_discovered,
                invoices_reconciled=self._invoices_reconciled,
                invoices_skipped=self._invoices_skipped,
                invoices_failed=self._invoices_failed,
                classifications=dict(sorted(self._classifications.items())),
                approvals_pending=pending,
                approvals_approved=approved,
                approvals_rejected=rejected,
                approvals_expired=expired,
                llm_requests=self._llm_requests,
                llm_failures=self._llm_failures,
                llm_retries=self._llm_retries,
                llm_budget_fallbacks=self._llm_budget_fallbacks,
                llm_prompt_tokens=self._llm_prompt_tokens,
                llm_completion_tokens=self._llm_completion_tokens,
                llm_total_tokens=self._llm_total_tokens,
                workflow_runs_total=self._workflow_runs_total,
                workflow_runs_completed=self._workflow_runs_completed,
                workflow_runs_failed=self._workflow_runs_failed,
                workflow_recovery_events=max(
                    self._workflow_recovery_events,
                    recovery_events_db,
                ),
                workflow_last_duration_seconds=self._workflow_last_duration_seconds,
                workflow_total_duration_seconds=self._workflow_total_duration_seconds,
            )

    def as_dict(self, state_repo: StateRepository | None = None) -> dict[str, Any]:
        return self.snapshot(state_repo).model_dump(mode="json")
