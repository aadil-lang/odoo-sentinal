"""Periodic autonomous scheduler with startup recovery and graceful shutdown."""

from __future__ import annotations

import logging
import threading
import time

from sentinel.approvals.gateway import ApprovalGateway
from sentinel.ops.logging import log_event
from sentinel.ops.metrics import OperationalMetrics
from sentinel.state.models import RunStatus
from sentinel.state.repository import StateRepository
from sentinel.workflow.orchestrator import InvoiceMonitoringWorkflow
from sentinel.workflow.state import WorkflowExecutionSummary

_LOGGER = logging.getLogger("sentinel.ops.scheduler")


class AutonomousScheduler:
    """Periodically triggers InvoiceMonitoringWorkflow with recovery and clean shutdown."""

    def __init__(
        self,
        *,
        workflow: InvoiceMonitoringWorkflow,
        state_repo: StateRepository,
        metrics: OperationalMetrics,
        approval_gateway: ApprovalGateway | None = None,
        poll_interval_seconds: float = 60.0,
    ) -> None:
        self.workflow = workflow
        self.state_repo = state_repo
        self.metrics = metrics
        self.approval_gateway = approval_gateway
        self.poll_interval_seconds = poll_interval_seconds
        self._stop_event = threading.Event()
        self._tick_lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._running = False

    @property
    def is_running(self) -> bool:
        """Whether the background scheduler loop is active."""
        return self._running and not self._stop_event.is_set()

    def recover_on_startup(self) -> list[WorkflowExecutionSummary]:
        """Interrupt stale runs, expire stale approvals, and resume recoverable runs."""
        interrupted_ids = self.state_repo.interrupt_stale_runs(
            reason="Interrupted during previous shutdown/crash; recovered on startup"
        )
        if interrupted_ids:
            self.metrics.record_recovery_events(len(interrupted_ids))
            log_event(
                _LOGGER,
                logging.WARNING,
                "Recovered interrupted workflow runs on startup",
                interrupted_run_ids=interrupted_ids,
            )

        if self.approval_gateway is not None:
            expired_ids = self.approval_gateway.expire_stale_approvals()
            if expired_ids:
                log_event(
                    _LOGGER,
                    logging.INFO,
                    "Expired stale approval requests on startup",
                    expired_count=len(expired_ids),
                )

        recoverable = self.state_repo.list_runs(
            statuses=[RunStatus.INTERRUPTED, RunStatus.FAILED]
        )
        resumed_summaries: list[WorkflowExecutionSummary] = []
        for run in recoverable:
            if self._stop_event.is_set():
                break
            started = time.perf_counter()
            summary = self.workflow.resume(run.run_id)
            elapsed = time.perf_counter() - started
            self.metrics.record_recovery_events(1)
            self.metrics.record_workflow_run(
                discovered=len(summary.discovered_bill_ids),
                processed=len(summary.processed_bill_ids),
                skipped=len(summary.skipped_bill_ids),
                failed=len(summary.failed_bill_ids),
                results=summary.results,
                completed=summary.run_status in (RunStatus.COMPLETED, RunStatus.AWAITING_APPROVAL),
                run_failed=summary.run_status == RunStatus.FAILED,
                duration_seconds=elapsed,
            )
            resumed_summaries.append(summary)
            log_event(
                _LOGGER,
                logging.INFO,
                "Resumed workflow run",
                run_id=run.run_id,
                run_status=summary.run_status.value,
                duration_seconds=round(elapsed, 4),
            )
        return resumed_summaries

    def run_tick(
        self,
        *,
        tick_idempotency_key: str | None = None,
    ) -> WorkflowExecutionSummary | None:
        """Execute a single idempotent polling tick (non-overlapping)."""
        if self._stop_event.is_set():
            return None
        if not self._tick_lock.acquire(blocking=False):
            log_event(
                _LOGGER,
                logging.DEBUG,
                "Skipping overlapping scheduler tick while previous run is active",
            )
            return None

        started = time.perf_counter()
        try:
            if self.approval_gateway is not None:
                self.approval_gateway.expire_stale_approvals()

            summary = self.workflow.run(idempotency_key=tick_idempotency_key)
            elapsed = time.perf_counter() - started
            self.metrics.record_workflow_run(
                discovered=len(summary.discovered_bill_ids),
                processed=len(summary.processed_bill_ids),
                skipped=len(summary.skipped_bill_ids),
                failed=len(summary.failed_bill_ids),
                results=summary.results,
                completed=summary.run_status in (RunStatus.COMPLETED, RunStatus.AWAITING_APPROVAL),
                run_failed=summary.run_status == RunStatus.FAILED,
                duration_seconds=elapsed,
            )
            log_event(
                _LOGGER,
                logging.INFO,
                "Completed scheduled workflow tick",
                run_id=summary.run_id,
                run_status=summary.run_status.value,
                discovered=len(summary.discovered_bill_ids),
                processed=len(summary.processed_bill_ids),
                skipped=len(summary.skipped_bill_ids),
                failed=len(summary.failed_bill_ids),
                duration_seconds=round(elapsed, 4),
            )
            return summary
        except Exception as exc:
            elapsed = time.perf_counter() - started
            log_event(
                _LOGGER,
                logging.ERROR,
                "Scheduler tick encountered unexpected error",
                error_type=type(exc).__name__,
                duration_seconds=round(elapsed, 4),
            )
            return None
        finally:
            self._tick_lock.release()

    def _loop(self) -> None:
        self._running = True
        try:
            self.recover_on_startup()
            while not self._stop_event.is_set():
                self.run_tick()
                if self._stop_event.wait(timeout=self.poll_interval_seconds):
                    break
        finally:
            self._running = False

    def start(self) -> None:
        """Start the periodic background scheduler thread."""
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(
            target=self._loop,
            name="sentinel-scheduler",
            daemon=True,
        )
        self._thread.start()

    def stop(self, timeout_seconds: float = 10.0) -> None:
        """Signal graceful shutdown and wait for any active tick to finish cleanly."""
        self._stop_event.set()
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=timeout_seconds)
        self.state_repo.interrupt_stale_runs(reason="Graceful scheduler shutdown")
        self._running = False
