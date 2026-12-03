"""SQLite-backed durable state repository for OdooSentinel."""

from __future__ import annotations

import hmac
import json
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any

from sentinel.approvals.models import (
    ApprovalDecision,
    ApprovalExpiredError,
    ApprovalNotFoundError,
    ApprovalReplayError,
    ApprovalRequestRecord,
    ApprovalStaleInvoiceError,
    ApprovalStatus,
    ApprovalTokenError,
)
from sentinel.llm.models import RecommendedAction, RiskPriority, TriageInsight
from sentinel.models.odoo import OdooVendorBill
from sentinel.reconciliation.models import BillReconciliationResult, ReconciliationStatus
from sentinel.state.models import (
    VALID_INVOICE_TRANSITIONS,
    VALID_RUN_TRANSITIONS,
    ClaimResult,
    InvalidStateTransitionError,
    InvoiceState,
    InvoiceStateRecord,
    PollingCheckpoint,
    RunResumeSummary,
    RunStatus,
    StateNotFoundError,
    WorkflowEventRecord,
    WorkflowRunRecord,
    ensure_utc,
    make_invoice_idempotency_key,
    utc_now,
)

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS workflow_runs (
    run_id TEXT PRIMARY KEY,
    workflow_name TEXT NOT NULL,
    status TEXT NOT NULL,
    idempotency_key TEXT UNIQUE,
    checkpoint_cursor TEXT,
    metadata_json TEXT NOT NULL DEFAULT '{}',
    error_message TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    started_at TEXT,
    completed_at TEXT
);

CREATE TABLE IF NOT EXISTS run_steps (
    run_id TEXT NOT NULL REFERENCES workflow_runs(run_id),
    step_name TEXT NOT NULL,
    status TEXT NOT NULL,
    output_json TEXT,
    completed_at TEXT NOT NULL,
    PRIMARY KEY (run_id, step_name)
);

CREATE TABLE IF NOT EXISTS invoices (
    bill_id INTEGER PRIMARY KEY,
    partner_id INTEGER,
    bill_ref TEXT,
    state TEXT NOT NULL,
    last_write_date TEXT,
    idempotency_key TEXT NOT NULL,
    claimed_by_run_id TEXT REFERENCES workflow_runs(run_id),
    claimed_at TEXT,
    last_error TEXT,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS reconciliation_results (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL REFERENCES workflow_runs(run_id),
    bill_id INTEGER NOT NULL REFERENCES invoices(bill_id),
    idempotency_key TEXT NOT NULL UNIQUE,
    status TEXT NOT NULL,
    result_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS idempotency_keys (
    idempotency_key TEXT PRIMARY KEY,
    scope TEXT NOT NULL,
    run_id TEXT REFERENCES workflow_runs(run_id),
    bill_id INTEGER REFERENCES invoices(bill_id),
    status TEXT NOT NULL,
    result_json TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS workflow_events (
    event_id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT REFERENCES workflow_runs(run_id),
    bill_id INTEGER REFERENCES invoices(bill_id),
    event_type TEXT NOT NULL,
    from_state TEXT,
    to_state TEXT,
    payload_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS polling_checkpoints (
    source_name TEXT PRIMARY KEY,
    last_write_date TEXT NOT NULL,
    last_run_id TEXT REFERENCES workflow_runs(run_id),
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS triage_insights (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL REFERENCES workflow_runs(run_id),
    bill_id INTEGER NOT NULL REFERENCES invoices(bill_id),
    idempotency_key TEXT NOT NULL UNIQUE,
    reconciliation_status TEXT NOT NULL,
    priority TEXT NOT NULL,
    recommended_action TEXT NOT NULL,
    source TEXT NOT NULL,
    insight_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS approval_requests (
    approval_id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL REFERENCES workflow_runs(run_id),
    bill_id INTEGER NOT NULL REFERENCES invoices(bill_id),
    idempotency_key TEXT NOT NULL,
    bill_write_date TEXT,
    reconciliation_status TEXT NOT NULL,
    reconciliation_digest TEXT NOT NULL,
    recommended_action TEXT NOT NULL,
    priority TEXT NOT NULL,
    explanation TEXT NOT NULL,
    status TEXT NOT NULL,
    token_jti TEXT NOT NULL UNIQUE,
    token_hash TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    consumed_at TEXT,
    decided_by TEXT,
    decision_note TEXT,
    decided_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS llm_usage (
    usage_date TEXT PRIMARY KEY,
    request_count INTEGER NOT NULL DEFAULT 0,
    prompt_tokens INTEGER NOT NULL DEFAULT 0,
    completion_tokens INTEGER NOT NULL DEFAULT 0,
    total_tokens INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_invoices_state ON invoices(state);
CREATE INDEX IF NOT EXISTS idx_reconciliation_bill_id ON reconciliation_results(bill_id);
CREATE INDEX IF NOT EXISTS idx_triage_insights_bill_id ON triage_insights(bill_id);
CREATE INDEX IF NOT EXISTS idx_approval_requests_status ON approval_requests(status);
CREATE INDEX IF NOT EXISTS idx_approval_requests_bill_id ON approval_requests(bill_id);
CREATE INDEX IF NOT EXISTS idx_workflow_events_run_id ON workflow_events(run_id);
CREATE INDEX IF NOT EXISTS idx_workflow_events_bill_id ON workflow_events(bill_id);

CREATE TRIGGER IF NOT EXISTS prevent_workflow_events_update
BEFORE UPDATE ON workflow_events
BEGIN
    SELECT RAISE(ABORT, 'workflow_events is append-only and cannot be updated');
END;

CREATE TRIGGER IF NOT EXISTS prevent_workflow_events_delete
BEFORE DELETE ON workflow_events
BEGIN
    SELECT RAISE(ABORT, 'workflow_events is append-only and cannot be deleted');
END;
"""


def _dt_to_iso(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    return ensure_utc(dt).isoformat()


def _iso_to_dt(value: str | None) -> datetime | None:
    if value is None:
        return None
    return ensure_utc(datetime.fromisoformat(value))


class StateRepository:
    """SQLite WAL repository for Sentinel workflow runs, claims, checkpoints, and audit logs."""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(
            str(self.db_path),
            timeout=30.0,
            isolation_level=None,
            check_same_thread=False,
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode = WAL;")
        conn.execute("PRAGMA foreign_keys = ON;")
        conn.execute("PRAGMA synchronous = NORMAL;")
        conn.execute("PRAGMA busy_timeout = 5000;")
        return conn

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        """Execute a block inside an explicit IMMEDIATE SQLite transaction."""
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE;")
            yield conn
            conn.execute("COMMIT;")
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK;")
            raise
        finally:
            conn.close()

    def _init_schema(self) -> None:
        conn = self._connect()
        try:
            conn.executescript(_SCHEMA_SQL)
        finally:
            conn.close()

    def get_pragmas(self) -> dict[str, Any]:
        """Inspect active SQLite PRAGMA settings for diagnostics/testing."""
        conn = self._connect()
        try:
            journal_mode = conn.execute("PRAGMA journal_mode;").fetchone()[0]
            foreign_keys = conn.execute("PRAGMA foreign_keys;").fetchone()[0]
            return {"journal_mode": str(journal_mode), "foreign_keys": int(foreign_keys)}
        finally:
            conn.close()

    def _append_event(
        self,
        conn: sqlite3.Connection,
        *,
        event_type: str,
        run_id: str | None = None,
        bill_id: int | None = None,
        from_state: str | None = None,
        to_state: str | None = None,
        payload: dict[str, Any] | None = None,
        created_at: datetime | None = None,
    ) -> None:
        ts = _dt_to_iso(created_at or utc_now())
        conn.execute(
            """
            INSERT INTO workflow_events (
                run_id, bill_id, event_type, from_state, to_state, payload_json, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                run_id,
                bill_id,
                event_type,
                from_state,
                to_state,
                json.dumps(payload or {}, sort_keys=True),
                ts,
            ),
        )

    @staticmethod
    def _row_to_run(row: sqlite3.Row) -> WorkflowRunRecord:
        return WorkflowRunRecord(
            run_id=row["run_id"],
            workflow_name=row["workflow_name"],
            status=RunStatus(row["status"]),
            idempotency_key=row["idempotency_key"],
            checkpoint_cursor=row["checkpoint_cursor"],
            metadata=json.loads(row["metadata_json"]),
            error_message=row["error_message"],
            created_at=ensure_utc(datetime.fromisoformat(row["created_at"])),
            updated_at=ensure_utc(datetime.fromisoformat(row["updated_at"])),
            started_at=_iso_to_dt(row["started_at"]),
            completed_at=_iso_to_dt(row["completed_at"]),
        )

    @staticmethod
    def _row_to_invoice(row: sqlite3.Row) -> InvoiceStateRecord:
        return InvoiceStateRecord(
            bill_id=int(row["bill_id"]),
            partner_id=row["partner_id"],
            bill_ref=row["bill_ref"],
            state=InvoiceState(row["state"]),
            last_write_date=_iso_to_dt(row["last_write_date"]),
            idempotency_key=row["idempotency_key"],
            claimed_by_run_id=row["claimed_by_run_id"],
            claimed_at=_iso_to_dt(row["claimed_at"]),
            last_error=row["last_error"],
            updated_at=ensure_utc(datetime.fromisoformat(row["updated_at"])),
        )

    def create_run(
        self,
        run_id: str,
        *,
        workflow_name: str = "invoice_triage",
        idempotency_key: str | None = None,
        metadata: dict[str, Any] | None = None,
        start_immediately: bool = False,
    ) -> WorkflowRunRecord:
        """Create a workflow run record (idempotent if idempotency_key already exists)."""
        now = utc_now()
        now_iso = _dt_to_iso(now)
        initial_status = RunStatus.RUNNING if start_immediately else RunStatus.PENDING
        started_iso = now_iso if start_immediately else None

        with self.transaction() as conn:
            if idempotency_key is not None:
                existing = conn.execute(
                    "SELECT * FROM workflow_runs WHERE idempotency_key = ?",
                    (idempotency_key,),
                ).fetchone()
                if existing is not None:
                    return self._row_to_run(existing)

            conn.execute(
                """
                INSERT INTO workflow_runs (
                    run_id, workflow_name, status, idempotency_key, metadata_json,
                    created_at, updated_at, started_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    run_id,
                    workflow_name,
                    initial_status.value,
                    idempotency_key,
                    json.dumps(metadata or {}, sort_keys=True),
                    now_iso,
                    now_iso,
                    started_iso,
                ),
            )
            self._append_event(
                conn,
                event_type="RUN_CREATED",
                run_id=run_id,
                from_state=None,
                to_state=RunStatus.PENDING.value,
                payload={"workflow_name": workflow_name, "idempotency_key": idempotency_key},
                created_at=now,
            )
            if start_immediately:
                self._append_event(
                    conn,
                    event_type="RUN_STARTED",
                    run_id=run_id,
                    from_state=RunStatus.PENDING.value,
                    to_state=RunStatus.RUNNING.value,
                    created_at=now,
                )
            row = conn.execute(
                "SELECT * FROM workflow_runs WHERE run_id = ?",
                (run_id,),
            ).fetchone()
            assert row is not None
            return self._row_to_run(row)

    def get_run(self, run_id: str) -> WorkflowRunRecord:
        """Fetch a workflow run by ID."""
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT * FROM workflow_runs WHERE run_id = ?",
                (run_id,),
            ).fetchone()
            if row is None:
                raise StateNotFoundError(f"Workflow run {run_id!r} not found")
            return self._row_to_run(row)
        finally:
            conn.close()

    def list_runs(
        self,
        *,
        statuses: list[RunStatus] | None = None,
    ) -> list[WorkflowRunRecord]:
        """List workflow runs optionally filtered by RunStatus values."""
        conn = self._connect()
        try:
            if statuses:
                placeholders = ", ".join("?" for _ in statuses)
                rows = conn.execute(
                    f"SELECT * FROM workflow_runs WHERE status IN ({placeholders}) "
                    "ORDER BY created_at ASC",
                    [s.value for s in statuses],
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM workflow_runs ORDER BY created_at ASC"
                ).fetchall()
            return [self._row_to_run(r) for r in rows]
        finally:
            conn.close()

    def transition_run(
        self,
        run_id: str,
        to_status: RunStatus,
        *,
        error_message: str | None = None,
        checkpoint_cursor: str | None = None,
    ) -> WorkflowRunRecord:
        """Validate and perform an explicit workflow run state transition."""
        now = utc_now()
        now_iso = _dt_to_iso(now)

        with self.transaction() as conn:
            row = conn.execute(
                "SELECT * FROM workflow_runs WHERE run_id = ?",
                (run_id,),
            ).fetchone()
            if row is None:
                raise StateNotFoundError(f"Workflow run {run_id!r} not found")

            current = RunStatus(row["status"])
            if to_status not in VALID_RUN_TRANSITIONS[current]:
                raise InvalidStateTransitionError(
                    f"Invalid run transition {current.value} -> {to_status.value} for {run_id!r}"
                )

            started_at = row["started_at"]
            completed_at = row["completed_at"]
            if to_status == RunStatus.RUNNING and started_at is None:
                started_at = now_iso
            if to_status == RunStatus.COMPLETED:
                completed_at = now_iso

            new_cursor = (
                checkpoint_cursor if checkpoint_cursor is not None else row["checkpoint_cursor"]
            )
            new_error = error_message if to_status == RunStatus.FAILED else None

            conn.execute(
                """
                UPDATE workflow_runs
                SET status = ?, updated_at = ?, started_at = ?, completed_at = ?,
                    error_message = ?, checkpoint_cursor = ?
                WHERE run_id = ?
                """,
                (
                    to_status.value,
                    now_iso,
                    started_at,
                    completed_at,
                    new_error,
                    new_cursor,
                    run_id,
                ),
            )
            self._append_event(
                conn,
                event_type=f"RUN_{to_status.value}",
                run_id=run_id,
                from_state=current.value,
                to_state=to_status.value,
                payload={"error_message": error_message} if error_message else {},
                created_at=now,
            )
            updated = conn.execute(
                "SELECT * FROM workflow_runs WHERE run_id = ?",
                (run_id,),
            ).fetchone()
            assert updated is not None
            return self._row_to_run(updated)

    def mark_step_completed(
        self,
        run_id: str,
        step_name: str,
        output: dict[str, Any] | None = None,
    ) -> bool:
        """Record completion of a named checkpoint step inside a run (idempotent)."""
        now = utc_now()
        with self.transaction() as conn:
            run_row = conn.execute(
                "SELECT status FROM workflow_runs WHERE run_id = ?",
                (run_id,),
            ).fetchone()
            if run_row is None:
                raise StateNotFoundError(f"Workflow run {run_id!r} not found")

            existing = conn.execute(
                "SELECT 1 FROM run_steps WHERE run_id = ? AND step_name = ?",
                (run_id, step_name),
            ).fetchone()
            if existing is not None:
                return False

            conn.execute(
                """
                INSERT INTO run_steps (run_id, step_name, status, output_json, completed_at)
                VALUES (?, ?, 'COMPLETED', ?, ?)
                """,
                (
                    run_id,
                    step_name,
                    json.dumps(output or {}, sort_keys=True),
                    _dt_to_iso(now),
                ),
            )
            self._append_event(
                conn,
                event_type="STEP_COMPLETED",
                run_id=run_id,
                payload={"step_name": step_name},
                created_at=now,
            )
            return True

    def is_step_completed(self, run_id: str, step_name: str) -> bool:
        """Check whether a step has already completed for a workflow run."""
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT 1 FROM run_steps WHERE run_id = ? AND step_name = ?",
                (run_id, step_name),
            ).fetchone()
            return row is not None
        finally:
            conn.close()

    def get_completed_steps(self, run_id: str) -> list[str]:
        """Return ordered completed step names for a workflow run."""
        conn = self._connect()
        try:
            rows = conn.execute(
                """
                SELECT step_name FROM run_steps
                WHERE run_id = ?
                ORDER BY completed_at ASC, step_name ASC
                """,
                (run_id,),
            ).fetchall()
            return [str(r["step_name"]) for r in rows]
        finally:
            conn.close()

    def interrupt_stale_runs(self, *, reason: str = "Process interrupted") -> list[str]:
        """Mark any RUNNING runs as INTERRUPTED and release their incomplete CLAIMED invoices."""
        now = utc_now()
        now_iso = _dt_to_iso(now)
        interrupted_ids: list[str] = []

        with self.transaction() as conn:
            running_rows = conn.execute(
                "SELECT run_id FROM workflow_runs WHERE status = ?",
                (RunStatus.RUNNING.value,),
            ).fetchall()

            for r in running_rows:
                rid = str(r["run_id"])
                interrupted_ids.append(rid)
                conn.execute(
                    "UPDATE workflow_runs SET status = ?, updated_at = ? WHERE run_id = ?",
                    (RunStatus.INTERRUPTED.value, now_iso, rid),
                )
                self._append_event(
                    conn,
                    event_type="RUN_INTERRUPTED",
                    run_id=rid,
                    from_state=RunStatus.RUNNING.value,
                    to_state=RunStatus.INTERRUPTED.value,
                    payload={"reason": reason},
                    created_at=now,
                )
                self._release_claims_for_run(conn, rid, now=now)

        return interrupted_ids

    def _release_claims_for_run(
        self,
        conn: sqlite3.Connection,
        run_id: str,
        *,
        now: datetime,
    ) -> list[int]:
        now_iso = _dt_to_iso(now)
        claimed_rows = conn.execute(
            """
            SELECT bill_id, idempotency_key FROM invoices
            WHERE state = ? AND claimed_by_run_id = ?
            """,
            (InvoiceState.CLAIMED.value, run_id),
        ).fetchall()
        released_ids: list[int] = []
        for row in claimed_rows:
            bill_id = int(row["bill_id"])
            idem_key = str(row["idempotency_key"])
            released_ids.append(bill_id)
            conn.execute(
                """
                UPDATE invoices
                SET state = ?, claimed_by_run_id = NULL, claimed_at = NULL, updated_at = ?
                WHERE bill_id = ?
                """,
                (InvoiceState.DISCOVERED.value, now_iso, bill_id),
            )
            conn.execute(
                """
                UPDATE idempotency_keys
                SET status = 'RELEASED', updated_at = ?
                WHERE idempotency_key = ? AND status = 'IN_PROGRESS'
                """,
                (now_iso, idem_key),
            )
            self._append_event(
                conn,
                event_type="INVOICE_CLAIM_RELEASED",
                run_id=run_id,
                bill_id=bill_id,
                from_state=InvoiceState.CLAIMED.value,
                to_state=InvoiceState.DISCOVERED.value,
                payload={"idempotency_key": idem_key},
                created_at=now,
            )
        return released_ids

    def resume_run(self, run_id: str) -> RunResumeSummary:
        """Resume an interrupted/failed/stale run without repeating completed steps."""
        now = utc_now()
        now_iso = _dt_to_iso(now)

        with self.transaction() as conn:
            row = conn.execute(
                "SELECT * FROM workflow_runs WHERE run_id = ?",
                (run_id,),
            ).fetchone()
            if row is None:
                raise StateNotFoundError(f"Workflow run {run_id!r} not found")

            current = RunStatus(row["status"])
            if current == RunStatus.COMPLETED:
                raise InvalidStateTransitionError(
                    f"Workflow run {run_id!r} is COMPLETED and cannot be resumed"
                )

            if current == RunStatus.RUNNING:
                conn.execute(
                    "UPDATE workflow_runs SET status = ?, updated_at = ? WHERE run_id = ?",
                    (RunStatus.INTERRUPTED.value, now_iso, run_id),
                )
                self._append_event(
                    conn,
                    event_type="RUN_INTERRUPTED",
                    run_id=run_id,
                    from_state=RunStatus.RUNNING.value,
                    to_state=RunStatus.INTERRUPTED.value,
                    payload={"reason": "Recovered on resume"},
                    created_at=now,
                )
                current = RunStatus.INTERRUPTED

            if RunStatus.RUNNING not in VALID_RUN_TRANSITIONS[current]:
                raise InvalidStateTransitionError(
                    f"Cannot resume run {run_id!r} from status {current.value}"
                )

            started_at = row["started_at"] or now_iso
            conn.execute(
                """
                UPDATE workflow_runs
                SET status = ?, updated_at = ?, started_at = ?, error_message = NULL
                WHERE run_id = ?
                """,
                (RunStatus.RUNNING.value, now_iso, started_at, run_id),
            )
            self._append_event(
                conn,
                event_type="RUN_RESUMED",
                run_id=run_id,
                from_state=current.value,
                to_state=RunStatus.RUNNING.value,
                created_at=now,
            )

            released_bill_ids = self._release_claims_for_run(conn, run_id, now=now)

            step_rows = conn.execute(
                "SELECT step_name FROM run_steps WHERE run_id = ? ORDER BY completed_at ASC",
                (run_id,),
            ).fetchall()
            completed_steps = [str(r["step_name"]) for r in step_rows]

            reconciled_rows = conn.execute(
                "SELECT bill_id FROM invoices WHERE state = ? ORDER BY bill_id ASC",
                (InvoiceState.RECONCILED.value,),
            ).fetchall()
            pending_rows = conn.execute(
                "SELECT bill_id FROM invoices WHERE state IN (?, ?) ORDER BY bill_id ASC",
                (InvoiceState.DISCOVERED.value, InvoiceState.FAILED.value),
            ).fetchall()
            updated_run = conn.execute(
                "SELECT * FROM workflow_runs WHERE run_id = ?",
                (run_id,),
            ).fetchone()
            assert updated_run is not None

            return RunResumeSummary(
                run=self._row_to_run(updated_run),
                completed_steps=completed_steps,
                released_bill_ids=released_bill_ids,
                reconciled_bill_ids=[int(r["bill_id"]) for r in reconciled_rows],
                pending_bill_ids=[int(r["bill_id"]) for r in pending_rows],
            )

    def register_or_refresh_invoice(
        self,
        bill: OdooVendorBill,
        *,
        run_id: str | None = None,
    ) -> InvoiceStateRecord:
        """Persist a discovered bill or re-open it only when its Odoo write_date changed."""
        now = utc_now()
        now_iso = _dt_to_iso(now)
        key = make_invoice_idempotency_key(bill.id, bill.write_date)
        write_date_iso = _dt_to_iso(bill.write_date)

        with self.transaction() as conn:
            existing = conn.execute(
                "SELECT * FROM invoices WHERE bill_id = ?",
                (bill.id,),
            ).fetchone()
            if existing is None:
                conn.execute(
                    """
                    INSERT INTO invoices (
                        bill_id, partner_id, bill_ref, state, last_write_date,
                        idempotency_key, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        bill.id,
                        bill.partner_id,
                        bill.ref,
                        InvoiceState.DISCOVERED.value,
                        write_date_iso,
                        key,
                        now_iso,
                    ),
                )
                self._append_event(
                    conn,
                    event_type="INVOICE_DISCOVERED",
                    run_id=run_id,
                    bill_id=bill.id,
                    from_state=None,
                    to_state=InvoiceState.DISCOVERED.value,
                    payload={"idempotency_key": key, "last_write_date": write_date_iso},
                    created_at=now,
                )
            elif existing["idempotency_key"] != key:
                current_state = InvoiceState(existing["state"])
                if current_state == InvoiceState.CLAIMED:
                    holder = existing["claimed_by_run_id"]
                    raise InvalidStateTransitionError(
                        f"Cannot refresh bill {bill.id} while CLAIMED by {holder}"
                    )
                conn.execute(
                    """
                    UPDATE invoices
                    SET partner_id = ?, bill_ref = ?, state = ?, last_write_date = ?,
                        idempotency_key = ?, last_error = NULL, updated_at = ?
                    WHERE bill_id = ?
                    """,
                    (
                        bill.partner_id,
                        bill.ref,
                        InvoiceState.DISCOVERED.value,
                        write_date_iso,
                        key,
                        now_iso,
                        bill.id,
                    ),
                )
                self._append_event(
                    conn,
                    event_type="INVOICE_WRITE_DATE_UPDATED",
                    run_id=run_id,
                    bill_id=bill.id,
                    from_state=current_state.value,
                    to_state=InvoiceState.DISCOVERED.value,
                    payload={
                        "old_idempotency_key": existing["idempotency_key"],
                        "new_idempotency_key": key,
                        "last_write_date": write_date_iso,
                    },
                    created_at=now,
                )

            row = conn.execute(
                "SELECT * FROM invoices WHERE bill_id = ?",
                (bill.id,),
            ).fetchone()
            assert row is not None
            return self._row_to_invoice(row)

    def claim_invoice(
        self,
        bill_id: int,
        run_id: str,
        idempotency_key: str,
        *,
        partner_id: int | None = None,
        bill_ref: str | None = None,
        write_date: datetime | None = None,
    ) -> ClaimResult:
        """Atomically claim an invoice for processing using BEGIN IMMEDIATE."""
        now = utc_now()
        now_iso = _dt_to_iso(now)
        write_date_iso = _dt_to_iso(write_date)

        with self.transaction() as conn:
            run_row = conn.execute(
                "SELECT status FROM workflow_runs WHERE run_id = ?",
                (run_id,),
            ).fetchone()
            if run_row is None:
                raise StateNotFoundError(f"Workflow run {run_id!r} not found")

            idem_row = conn.execute(
                "SELECT * FROM idempotency_keys WHERE idempotency_key = ?",
                (idempotency_key,),
            ).fetchone()
            if idem_row is not None:
                idem_status = str(idem_row["status"])
                if idem_status == "COMPLETED":
                    inv_row = conn.execute(
                        "SELECT state, claimed_by_run_id FROM invoices WHERE bill_id = ?",
                        (bill_id,),
                    ).fetchone()
                    cur_state = (
                        InvoiceState(inv_row["state"])
                        if inv_row is not None
                        else InvoiceState.RECONCILED
                    )
                    return ClaimResult(
                        claimed=False,
                        bill_id=bill_id,
                        idempotency_key=idempotency_key,
                        state=cur_state,
                        claimed_by_run_id=inv_row["claimed_by_run_id"] if inv_row else None,
                        reason="Idempotency key already completed",
                    )
                if idem_status == "IN_PROGRESS":
                    holder = idem_row["run_id"]
                    return ClaimResult(
                        claimed=False,
                        bill_id=bill_id,
                        idempotency_key=idempotency_key,
                        state=InvoiceState.CLAIMED,
                        claimed_by_run_id=holder,
                        reason=f"Invoice already claimed in-progress by run {holder}",
                    )

            inv_row = conn.execute(
                "SELECT * FROM invoices WHERE bill_id = ?",
                (bill_id,),
            ).fetchone()
            if inv_row is None:
                conn.execute(
                    """
                    INSERT INTO invoices (
                        bill_id, partner_id, bill_ref, state, last_write_date,
                        idempotency_key, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        bill_id,
                        partner_id,
                        bill_ref,
                        InvoiceState.DISCOVERED.value,
                        write_date_iso,
                        idempotency_key,
                        now_iso,
                    ),
                )
                self._append_event(
                    conn,
                    event_type="INVOICE_DISCOVERED",
                    run_id=run_id,
                    bill_id=bill_id,
                    from_state=None,
                    to_state=InvoiceState.DISCOVERED.value,
                    payload={"idempotency_key": idempotency_key},
                    created_at=now,
                )
                current_state = InvoiceState.DISCOVERED
            else:
                current_state = InvoiceState(inv_row["state"])

            if current_state == InvoiceState.CLAIMED:
                return ClaimResult(
                    claimed=False,
                    bill_id=bill_id,
                    idempotency_key=idempotency_key,
                    state=current_state,
                    claimed_by_run_id=inv_row["claimed_by_run_id"] if inv_row else None,
                    reason=(
                        f"Invoice {bill_id} already claimed by "
                        f"{inv_row['claimed_by_run_id'] if inv_row else None}"
                    ),
                )

            if InvoiceState.CLAIMED not in VALID_INVOICE_TRANSITIONS[current_state]:
                return ClaimResult(
                    claimed=False,
                    bill_id=bill_id,
                    idempotency_key=idempotency_key,
                    state=current_state,
                    claimed_by_run_id=inv_row["claimed_by_run_id"] if inv_row else None,
                    reason=f"Invoice {bill_id} in state {current_state.value} cannot be claimed",
                )

            conn.execute(
                """
                UPDATE invoices
                SET state = ?, idempotency_key = ?, claimed_by_run_id = ?, claimed_at = ?,
                    partner_id = COALESCE(?, partner_id),
                    bill_ref = COALESCE(?, bill_ref),
                    last_write_date = COALESCE(?, last_write_date),
                    updated_at = ?
                WHERE bill_id = ?
                """,
                (
                    InvoiceState.CLAIMED.value,
                    idempotency_key,
                    run_id,
                    now_iso,
                    partner_id,
                    bill_ref,
                    write_date_iso,
                    now_iso,
                    bill_id,
                ),
            )
            conn.execute(
                """
                INSERT INTO idempotency_keys (
                    idempotency_key, scope, run_id, bill_id, status, created_at, updated_at
                ) VALUES (?, 'invoice_reconciliation', ?, ?, 'IN_PROGRESS', ?, ?)
                ON CONFLICT(idempotency_key) DO UPDATE SET
                    run_id = excluded.run_id,
                    status = 'IN_PROGRESS',
                    updated_at = excluded.updated_at
                """,
                (idempotency_key, run_id, bill_id, now_iso, now_iso),
            )
            self._append_event(
                conn,
                event_type="INVOICE_CLAIMED",
                run_id=run_id,
                bill_id=bill_id,
                from_state=current_state.value,
                to_state=InvoiceState.CLAIMED.value,
                payload={"idempotency_key": idempotency_key},
                created_at=now,
            )
            return ClaimResult(
                claimed=True,
                bill_id=bill_id,
                idempotency_key=idempotency_key,
                state=InvoiceState.CLAIMED,
                claimed_by_run_id=run_id,
                reason="Claimed",
            )

    def transition_invoice_state(
        self,
        bill_id: int,
        to_state: InvoiceState,
        *,
        run_id: str | None = None,
        reason: str | None = None,
    ) -> InvoiceStateRecord:
        """Validate and perform an explicit invoice state transition."""
        now = utc_now()
        now_iso = _dt_to_iso(now)

        with self.transaction() as conn:
            row = conn.execute(
                "SELECT * FROM invoices WHERE bill_id = ?",
                (bill_id,),
            ).fetchone()
            if row is None:
                raise StateNotFoundError(f"Invoice bill_id={bill_id} not found")

            current = InvoiceState(row["state"])
            if to_state not in VALID_INVOICE_TRANSITIONS[current]:
                raise InvalidStateTransitionError(
                    f"Invalid invoice transition {current.value} -> {to_state.value} "
                    f"for bill_id={bill_id}"
                )

            claimed_by = None if to_state == InvoiceState.DISCOVERED else row["claimed_by_run_id"]
            claimed_at = None if to_state == InvoiceState.DISCOVERED else row["claimed_at"]
            last_error = reason if to_state == InvoiceState.FAILED else None

            conn.execute(
                """
                UPDATE invoices
                SET state = ?, claimed_by_run_id = ?, claimed_at = ?, last_error = ?, updated_at = ?
                WHERE bill_id = ?
                """,
                (to_state.value, claimed_by, claimed_at, last_error, now_iso, bill_id),
            )
            self._append_event(
                conn,
                event_type=f"INVOICE_{to_state.value}",
                run_id=run_id or row["claimed_by_run_id"],
                bill_id=bill_id,
                from_state=current.value,
                to_state=to_state.value,
                payload={"reason": reason} if reason else {},
                created_at=now,
            )
            updated = conn.execute(
                "SELECT * FROM invoices WHERE bill_id = ?",
                (bill_id,),
            ).fetchone()
            assert updated is not None
            return self._row_to_invoice(updated)

    def record_reconciliation_result(
        self,
        run_id: str,
        result: BillReconciliationResult,
        idempotency_key: str,
        *,
        mark_step: bool = True,
    ) -> None:
        """Atomically persist reconciliation result, mark RECONCILED, and complete idempotency."""
        now = utc_now()
        now_iso = _dt_to_iso(now)
        result_json = result.model_dump_json()

        with self.transaction() as conn:
            inv_row = conn.execute(
                "SELECT * FROM invoices WHERE bill_id = ?",
                (result.bill_id,),
            ).fetchone()
            if inv_row is None:
                raise StateNotFoundError(f"Invoice bill_id={result.bill_id} not found")

            current = InvoiceState(inv_row["state"])
            if InvoiceState.RECONCILED not in VALID_INVOICE_TRANSITIONS[current]:
                raise InvalidStateTransitionError(
                    f"Cannot record reconciliation for bill_id={result.bill_id} "
                    f"in state {current.value}"
                )
            if inv_row["claimed_by_run_id"] != run_id:
                raise InvalidStateTransitionError(
                    f"Bill {result.bill_id} is claimed by {inv_row['claimed_by_run_id']}, "
                    f"not {run_id}"
                )

            conn.execute(
                """
                INSERT INTO reconciliation_results (
                    run_id, bill_id, idempotency_key, status, result_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    run_id,
                    result.bill_id,
                    idempotency_key,
                    result.status.value,
                    result_json,
                    now_iso,
                ),
            )
            conn.execute(
                """
                UPDATE invoices
                SET state = ?, last_error = NULL, updated_at = ?
                WHERE bill_id = ?
                """,
                (InvoiceState.RECONCILED.value, now_iso, result.bill_id),
            )
            conn.execute(
                """
                INSERT INTO idempotency_keys (
                    idempotency_key, scope, run_id, bill_id, status, result_json,
                    created_at, updated_at
                ) VALUES (?, 'invoice_reconciliation', ?, ?, 'COMPLETED', ?, ?, ?)
                ON CONFLICT(idempotency_key) DO UPDATE SET
                    status = 'COMPLETED',
                    result_json = excluded.result_json,
                    updated_at = excluded.updated_at
                """,
                (idempotency_key, run_id, result.bill_id, result_json, now_iso, now_iso),
            )
            if mark_step:
                step_name = f"reconcile_bill:{result.bill_id}"
                conn.execute(
                    """
                    INSERT OR IGNORE INTO run_steps (
                        run_id, step_name, status, output_json, completed_at
                    ) VALUES (?, ?, 'COMPLETED', ?, ?)
                    """,
                    (run_id, step_name, json.dumps({"status": result.status.value}), now_iso),
                )
            self._append_event(
                conn,
                event_type="INVOICE_RECONCILED",
                run_id=run_id,
                bill_id=result.bill_id,
                from_state=current.value,
                to_state=InvoiceState.RECONCILED.value,
                payload={
                    "idempotency_key": idempotency_key,
                    "reconciliation_status": result.status.value,
                },
                created_at=now,
            )

    def fail_invoice(
        self,
        bill_id: int,
        run_id: str,
        error_message: str,
    ) -> InvoiceStateRecord:
        """Transition an invoice to FAILED and mark any in-progress idempotency key FAILED."""
        now = utc_now()
        now_iso = _dt_to_iso(now)

        with self.transaction() as conn:
            row = conn.execute(
                "SELECT * FROM invoices WHERE bill_id = ?",
                (bill_id,),
            ).fetchone()
            if row is None:
                raise StateNotFoundError(f"Invoice bill_id={bill_id} not found")

            current = InvoiceState(row["state"])
            if InvoiceState.FAILED not in VALID_INVOICE_TRANSITIONS[current]:
                raise InvalidStateTransitionError(
                    f"Invalid invoice transition {current.value} -> FAILED for bill_id={bill_id}"
                )

            conn.execute(
                """
                UPDATE invoices
                SET state = ?, last_error = ?, claimed_by_run_id = NULL,
                    claimed_at = NULL, updated_at = ?
                WHERE bill_id = ?
                """,
                (InvoiceState.FAILED.value, error_message, now_iso, bill_id),
            )
            conn.execute(
                """
                UPDATE idempotency_keys
                SET status = 'FAILED', updated_at = ?
                WHERE idempotency_key = ? AND status = 'IN_PROGRESS'
                """,
                (now_iso, row["idempotency_key"]),
            )
            self._append_event(
                conn,
                event_type="INVOICE_FAILED",
                run_id=run_id,
                bill_id=bill_id,
                from_state=current.value,
                to_state=InvoiceState.FAILED.value,
                payload={"error": error_message},
                created_at=now,
            )
            updated = conn.execute(
                "SELECT * FROM invoices WHERE bill_id = ?",
                (bill_id,),
            ).fetchone()
            assert updated is not None
            return self._row_to_invoice(updated)

    def get_invoice_state(self, bill_id: int) -> InvoiceStateRecord:
        """Fetch the persisted state of a vendor bill."""
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT * FROM invoices WHERE bill_id = ?",
                (bill_id,),
            ).fetchone()
            if row is None:
                raise StateNotFoundError(f"Invoice bill_id={bill_id} not found")
            return self._row_to_invoice(row)
        finally:
            conn.close()

    def list_reconciliation_results(
        self,
        *,
        run_id: str | None = None,
        bill_id: int | None = None,
    ) -> list[BillReconciliationResult]:
        """Query persisted reconciliation results."""
        clauses: list[str] = []
        params: list[Any] = []
        if run_id is not None:
            clauses.append("run_id = ?")
            params.append(run_id)
        if bill_id is not None:
            clauses.append("bill_id = ?")
            params.append(bill_id)

        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        conn = self._connect()
        try:
            rows = conn.execute(
                f"SELECT result_json FROM reconciliation_results {where} ORDER BY id ASC",
                params,
            ).fetchall()
            return [BillReconciliationResult.model_validate_json(r["result_json"]) for r in rows]
        finally:
            conn.close()

    def record_triage_insight(
        self,
        run_id: str,
        insight: TriageInsight,
        idempotency_key: str,
    ) -> None:
        """Persist a sanitized TriageInsight (no raw prompts, PII, or token mappings)."""
        now = utc_now()
        now_iso = _dt_to_iso(now)
        insight_json = insight.model_dump_json()

        with self.transaction() as conn:
            conn.execute(
                """
                INSERT INTO triage_insights (
                    run_id, bill_id, idempotency_key, reconciliation_status,
                    priority, recommended_action, source, insight_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(idempotency_key) DO UPDATE SET
                    reconciliation_status = excluded.reconciliation_status,
                    priority = excluded.priority,
                    recommended_action = excluded.recommended_action,
                    source = excluded.source,
                    insight_json = excluded.insight_json
                """,
                (
                    run_id,
                    insight.bill_id,
                    idempotency_key,
                    insight.reconciliation_status.value,
                    insight.priority.value,
                    insight.recommended_action.value,
                    insight.source,
                    insight_json,
                    now_iso,
                ),
            )
            self._append_event(
                conn,
                event_type="INVOICE_REASONED",
                run_id=run_id,
                bill_id=insight.bill_id,
                payload={
                    "reconciliation_status": insight.reconciliation_status.value,
                    "priority": insight.priority.value,
                    "recommended_action": insight.recommended_action.value,
                    "source": insight.source,
                },
                created_at=now,
            )

    def list_triage_insights(
        self,
        *,
        run_id: str | None = None,
        bill_id: int | None = None,
    ) -> list[TriageInsight]:
        """Query persisted TriageInsight records."""
        clauses: list[str] = []
        params: list[Any] = []
        if run_id is not None:
            clauses.append("run_id = ?")
            params.append(run_id)
        if bill_id is not None:
            clauses.append("bill_id = ?")
            params.append(bill_id)

        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        conn = self._connect()
        try:
            rows = conn.execute(
                f"SELECT insight_json FROM triage_insights {where} ORDER BY id ASC",
                params,
            ).fetchall()
            return [TriageInsight.model_validate_json(r["insight_json"]) for r in rows]
        finally:
            conn.close()

    @staticmethod
    def _row_to_approval(row: sqlite3.Row) -> ApprovalRequestRecord:
        return ApprovalRequestRecord(
            approval_id=row["approval_id"],
            run_id=row["run_id"],
            bill_id=int(row["bill_id"]),
            idempotency_key=row["idempotency_key"],
            bill_write_date=_iso_to_dt(row["bill_write_date"]),
            reconciliation_status=ReconciliationStatus(row["reconciliation_status"]),
            reconciliation_digest=row["reconciliation_digest"],
            recommended_action=RecommendedAction(row["recommended_action"]),
            priority=RiskPriority(row["priority"]),
            explanation=row["explanation"],
            status=ApprovalStatus(row["status"]),
            token_jti=row["token_jti"],
            expires_at=ensure_utc(datetime.fromisoformat(row["expires_at"])),
            decided_by=row["decided_by"],
            decision_note=row["decision_note"],
            decided_at=_iso_to_dt(row["decided_at"]),
            created_at=ensure_utc(datetime.fromisoformat(row["created_at"])),
            updated_at=ensure_utc(datetime.fromisoformat(row["updated_at"])),
        )

    def create_approval_request(
        self,
        *,
        approval_id: str,
        run_id: str,
        bill_id: int,
        idempotency_key: str,
        bill_write_date: datetime | None,
        reconciliation_status: ReconciliationStatus,
        reconciliation_digest: str,
        recommended_action: RecommendedAction,
        priority: RiskPriority,
        explanation: str,
        token_jti: str,
        token_hash: str,
        expires_at: datetime,
    ) -> ApprovalRequestRecord:
        """Persist a new PENDING approval request and move invoice to AWAITING_APPROVAL."""
        now = utc_now()
        now_iso = _dt_to_iso(now)
        exp_iso = _dt_to_iso(expires_at)
        wd_iso = _dt_to_iso(bill_write_date)

        with self.transaction() as conn:
            inv_row = conn.execute(
                "SELECT state, idempotency_key FROM invoices WHERE bill_id = ?",
                (bill_id,),
            ).fetchone()
            if inv_row is None:
                raise StateNotFoundError(f"Invoice bill_id={bill_id} not found")
            current_inv = InvoiceState(inv_row["state"])
            if current_inv == InvoiceState.RECONCILED:
                conn.execute(
                    "UPDATE invoices SET state = ?, updated_at = ? WHERE bill_id = ?",
                    (InvoiceState.AWAITING_APPROVAL.value, now_iso, bill_id),
                )
                self._append_event(
                    conn,
                    event_type="INVOICE_AWAITING_APPROVAL",
                    run_id=run_id,
                    bill_id=bill_id,
                    from_state=current_inv.value,
                    to_state=InvoiceState.AWAITING_APPROVAL.value,
                    payload={"approval_id": approval_id},
                    created_at=now,
                )
            elif current_inv != InvoiceState.AWAITING_APPROVAL:
                raise InvalidStateTransitionError(
                    f"Cannot create approval for bill_id={bill_id} in state {current_inv.value}"
                )

            conn.execute(
                """
                INSERT INTO approval_requests (
                    approval_id, run_id, bill_id, idempotency_key, bill_write_date,
                    reconciliation_status, reconciliation_digest, recommended_action,
                    priority, explanation, status, token_jti, token_hash, expires_at,
                    created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    approval_id,
                    run_id,
                    bill_id,
                    idempotency_key,
                    wd_iso,
                    reconciliation_status.value,
                    reconciliation_digest,
                    recommended_action.value,
                    priority.value,
                    explanation,
                    ApprovalStatus.PENDING.value,
                    token_jti,
                    token_hash,
                    exp_iso,
                    now_iso,
                    now_iso,
                ),
            )
            self._append_event(
                conn,
                event_type="APPROVAL_REQUESTED",
                run_id=run_id,
                bill_id=bill_id,
                from_state=None,
                to_state=ApprovalStatus.PENDING.value,
                payload={
                    "approval_id": approval_id,
                    "recommended_action": recommended_action.value,
                    "priority": priority.value,
                    "expires_at": exp_iso,
                },
                created_at=now,
            )
            row = conn.execute(
                "SELECT * FROM approval_requests WHERE approval_id = ?",
                (approval_id,),
            ).fetchone()
            assert row is not None
            return self._row_to_approval(row)

    def get_approval_request(self, approval_id: str) -> ApprovalRequestRecord:
        """Retrieve a single approval request by ID."""
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT * FROM approval_requests WHERE approval_id = ?",
                (approval_id,),
            ).fetchone()
            if row is None:
                raise ApprovalNotFoundError(f"Approval request {approval_id!r} not found")
            return self._row_to_approval(row)
        finally:
            conn.close()

    def list_approval_requests(
        self,
        *,
        status: ApprovalStatus | None = None,
        run_id: str | None = None,
        bill_id: int | None = None,
    ) -> list[ApprovalRequestRecord]:
        """List approval requests optionally filtered by status, run_id, or bill_id."""
        clauses: list[str] = []
        params: list[Any] = []
        if status is not None:
            clauses.append("status = ?")
            params.append(status.value)
        if run_id is not None:
            clauses.append("run_id = ?")
            params.append(run_id)
        if bill_id is not None:
            clauses.append("bill_id = ?")
            params.append(bill_id)

        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        conn = self._connect()
        try:
            rows = conn.execute(
                f"SELECT * FROM approval_requests {where} ORDER BY created_at ASC, approval_id ASC",
                params,
            ).fetchall()
            return [self._row_to_approval(r) for r in rows]
        finally:
            conn.close()

    def mark_approval_expired(
        self,
        approval_id: str,
        *,
        now: datetime | None = None,
    ) -> ApprovalRequestRecord:
        """Persist EXPIRED status for a pending approval request if not yet finalized."""
        ts = ensure_utc(now or utc_now())
        ts_iso = _dt_to_iso(ts)
        with self.transaction() as conn:
            row = conn.execute(
                "SELECT * FROM approval_requests WHERE approval_id = ?",
                (approval_id,),
            ).fetchone()
            if row is None:
                raise ApprovalNotFoundError(f"Approval request {approval_id!r} not found")
            if row["status"] == ApprovalStatus.PENDING.value:
                conn.execute(
                    """
                    UPDATE approval_requests
                    SET status = ?, updated_at = ?
                    WHERE approval_id = ? AND status = 'PENDING'
                    """,
                    (ApprovalStatus.EXPIRED.value, ts_iso, approval_id),
                )
                self._append_event(
                    conn,
                    event_type="APPROVAL_EXPIRED",
                    run_id=row["run_id"],
                    bill_id=int(row["bill_id"]),
                    from_state=ApprovalStatus.PENDING.value,
                    to_state=ApprovalStatus.EXPIRED.value,
                    payload={"approval_id": approval_id},
                    created_at=ts,
                )
            updated = conn.execute(
                "SELECT * FROM approval_requests WHERE approval_id = ?",
                (approval_id,),
            ).fetchone()
            assert updated is not None
            return self._row_to_approval(updated)

    def expire_pending_approvals(self, *, now: datetime | None = None) -> list[str]:
        """Sweep all PENDING approval requests past their expires_at timestamp to EXPIRED."""
        ts = ensure_utc(now or utc_now())
        ts_iso = _dt_to_iso(ts)
        expired_ids: list[str] = []
        with self.transaction() as conn:
            rows = conn.execute(
                """
                SELECT approval_id, run_id, bill_id, expires_at
                FROM approval_requests WHERE status = ?
                """,
                (ApprovalStatus.PENDING.value,),
            ).fetchall()
            for r in rows:
                exp_dt = ensure_utc(datetime.fromisoformat(r["expires_at"]))
                if ts >= exp_dt:
                    aid = str(r["approval_id"])
                    expired_ids.append(aid)
                    conn.execute(
                        """
                        UPDATE approval_requests
                        SET status = ?, updated_at = ?
                        WHERE approval_id = ? AND status = 'PENDING'
                        """,
                        (ApprovalStatus.EXPIRED.value, ts_iso, aid),
                    )
                    self._append_event(
                        conn,
                        event_type="APPROVAL_EXPIRED",
                        run_id=r["run_id"],
                        bill_id=int(r["bill_id"]),
                        from_state=ApprovalStatus.PENDING.value,
                        to_state=ApprovalStatus.EXPIRED.value,
                        payload={"approval_id": aid},
                        created_at=ts,
                    )
        return expired_ids

    def consume_approval_decision(
        self,
        *,
        approval_id: str,
        decision: ApprovalDecision,
        reviewer: str,
        comment: str | None,
        token_jti: str,
        token_hash: str,
        claim_bill_id: int,
        claim_idempotency_key: str,
        claim_reconciliation_digest: str,
        claim_recommended_action: str,
        now: datetime | None = None,
    ) -> ApprovalRequestRecord:
        """Atomically verify, consume single-use token, and record human decision."""
        ts = ensure_utc(now or utc_now())
        ts_iso = _dt_to_iso(ts)
        target_status = (
            ApprovalStatus.APPROVED
            if decision == ApprovalDecision.APPROVE
            else ApprovalStatus.REJECTED
        )
        target_inv_state = (
            InvoiceState.APPROVED
            if decision == ApprovalDecision.APPROVE
            else InvoiceState.REJECTED
        )

        # Pre-check expiry outside rollback so EXPIRED state is durably committed if reached.
        expired_detected = False
        with self.transaction() as conn:
            row = conn.execute(
                "SELECT * FROM approval_requests WHERE approval_id = ?",
                (approval_id,),
            ).fetchone()
            if row is None:
                raise ApprovalNotFoundError(f"Approval request {approval_id!r} not found")

            current_status = ApprovalStatus(row["status"])
            if current_status == ApprovalStatus.EXPIRED:
                raise ApprovalExpiredError(f"Approval {approval_id!r} has expired.")
            if current_status != ApprovalStatus.PENDING:
                raise ApprovalReplayError(
                    f"Approval {approval_id!r} already consumed with status {current_status.value}."
                )

            db_expires_at = ensure_utc(datetime.fromisoformat(row["expires_at"]))
            if ts >= db_expires_at:
                conn.execute(
                    """
                    UPDATE approval_requests
                    SET status = ?, updated_at = ?
                    WHERE approval_id = ? AND status = 'PENDING'
                    """,
                    (ApprovalStatus.EXPIRED.value, ts_iso, approval_id),
                )
                self._append_event(
                    conn,
                    event_type="APPROVAL_EXPIRED",
                    run_id=row["run_id"],
                    bill_id=int(row["bill_id"]),
                    from_state=ApprovalStatus.PENDING.value,
                    to_state=ApprovalStatus.EXPIRED.value,
                    payload={"approval_id": approval_id},
                    created_at=ts,
                )
                expired_detected = True

            if not expired_detected:
                if (
                    not hmac.compare_digest(row["token_jti"], token_jti)
                    or not hmac.compare_digest(row["token_hash"], token_hash)
                    or int(row["bill_id"]) != claim_bill_id
                    or row["idempotency_key"] != claim_idempotency_key
                    or row["reconciliation_digest"] != claim_reconciliation_digest
                    or row["recommended_action"] != claim_recommended_action
                ):
                    raise ApprovalTokenError("Approval token claims do not match approval request.")

                inv_row = conn.execute(
                    "SELECT state, idempotency_key FROM invoices WHERE bill_id = ?",
                    (int(row["bill_id"]),),
                ).fetchone()
                if inv_row is None:
                    raise StateNotFoundError(f"Invoice bill_id={row['bill_id']} not found")
                if inv_row["idempotency_key"] != row["idempotency_key"]:
                    raise ApprovalStaleInvoiceError(
                        f"Invoice bill_id={row['bill_id']} changed since approval was issued."
                    )

                cur = conn.execute(
                    """
                    UPDATE approval_requests
                    SET status = ?, consumed_at = ?, decided_by = ?, decision_note = ?,
                        decided_at = ?, updated_at = ?
                    WHERE approval_id = ? AND status = 'PENDING'
                    """,
                    (
                        target_status.value,
                        ts_iso,
                        reviewer,
                        comment,
                        ts_iso,
                        ts_iso,
                        approval_id,
                    ),
                )
                if cur.rowcount != 1:
                    raise ApprovalReplayError(f"Approval {approval_id!r} was already consumed.")

                cur_inv_state = InvoiceState(inv_row["state"])
                if target_inv_state not in VALID_INVOICE_TRANSITIONS[cur_inv_state]:
                    raise InvalidStateTransitionError(
                        f"Invalid invoice transition {cur_inv_state.value} -> "
                        f"{target_inv_state.value} for bill_id={row['bill_id']}"
                    )
                conn.execute(
                    "UPDATE invoices SET state = ?, updated_at = ? WHERE bill_id = ?",
                    (target_inv_state.value, ts_iso, int(row["bill_id"])),
                )
                self._append_event(
                    conn,
                    event_type=f"APPROVAL_{target_status.value}",
                    run_id=row["run_id"],
                    bill_id=int(row["bill_id"]),
                    from_state=ApprovalStatus.PENDING.value,
                    to_state=target_status.value,
                    payload={
                        "approval_id": approval_id,
                        "recommended_action": row["recommended_action"],
                        "decided_by": reviewer,
                    },
                    created_at=ts,
                )
                updated = conn.execute(
                    "SELECT * FROM approval_requests WHERE approval_id = ?",
                    (approval_id,),
                ).fetchone()
                assert updated is not None
                return self._row_to_approval(updated)

        raise ApprovalExpiredError(f"Approval {approval_id!r} has expired.")

    def list_workflow_events(
        self,
        *,
        run_id: str | None = None,
        bill_id: int | None = None,
    ) -> list[WorkflowEventRecord]:
        """Read immutable append-only workflow event history."""
        clauses: list[str] = []
        params: list[Any] = []
        if run_id is not None:
            clauses.append("run_id = ?")
            params.append(run_id)
        if bill_id is not None:
            clauses.append("bill_id = ?")
            params.append(bill_id)

        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        conn = self._connect()
        try:
            rows = conn.execute(
                f"SELECT * FROM workflow_events {where} ORDER BY event_id ASC",
                params,
            ).fetchall()
            return [
                WorkflowEventRecord(
                    event_id=int(r["event_id"]),
                    run_id=r["run_id"],
                    bill_id=r["bill_id"],
                    event_type=r["event_type"],
                    from_state=r["from_state"],
                    to_state=r["to_state"],
                    payload=json.loads(r["payload_json"]),
                    created_at=ensure_utc(datetime.fromisoformat(r["created_at"])),
                )
                for r in rows
            ]
        finally:
            conn.close()

    def get_polling_checkpoint(
        self,
        source_name: str = "odoo_draft_vendor_bills",
    ) -> PollingCheckpoint | None:
        """Retrieve the last persisted UTC polling checkpoint for incremental Odoo polling."""
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT * FROM polling_checkpoints WHERE source_name = ?",
                (source_name,),
            ).fetchone()
            if row is None:
                return None
            return PollingCheckpoint(
                source_name=row["source_name"],
                last_write_date=ensure_utc(datetime.fromisoformat(row["last_write_date"])),
                last_run_id=row["last_run_id"],
                updated_at=ensure_utc(datetime.fromisoformat(row["updated_at"])),
            )
        finally:
            conn.close()

    def save_polling_checkpoint(
        self,
        last_write_date: datetime,
        *,
        source_name: str = "odoo_draft_vendor_bills",
        run_id: str | None = None,
    ) -> PollingCheckpoint:
        """Advance and persist the UTC incremental Odoo polling checkpoint."""
        now = utc_now()
        now_iso = _dt_to_iso(now)
        wd_utc = ensure_utc(last_write_date)
        wd_iso = _dt_to_iso(wd_utc)

        with self.transaction() as conn:
            conn.execute(
                """
                INSERT INTO polling_checkpoints (
                    source_name, last_write_date, last_run_id, updated_at
                ) VALUES (?, ?, ?, ?)
                ON CONFLICT(source_name) DO UPDATE SET
                    last_write_date = excluded.last_write_date,
                    last_run_id = excluded.last_run_id,
                    updated_at = excluded.updated_at
                """,
                (source_name, wd_iso, run_id, now_iso),
            )
            self._append_event(
                conn,
                event_type="CHECKPOINT_UPDATED",
                run_id=run_id,
                payload={"source_name": source_name, "last_write_date": wd_iso},
                created_at=now,
            )
            row = conn.execute(
                "SELECT * FROM polling_checkpoints WHERE source_name = ?",
                (source_name,),
            ).fetchone()
            assert row is not None
            return PollingCheckpoint(
                source_name=row["source_name"],
                last_write_date=ensure_utc(datetime.fromisoformat(row["last_write_date"])),
                last_run_id=row["last_run_id"],
                updated_at=ensure_utc(datetime.fromisoformat(row["updated_at"])),
            )

    def get_daily_llm_usage(self, usage_date: str) -> dict[str, int]:
        """Return persisted LLM request and token counters for a UTC date (YYYY-MM-DD)."""
        conn = self._connect()
        try:
            row = conn.execute(
                """
                SELECT request_count, prompt_tokens, completion_tokens, total_tokens
                FROM llm_usage WHERE usage_date = ?
                """,
                (usage_date,),
            ).fetchone()
            if row is None:
                return {
                    "request_count": 0,
                    "prompt_tokens": 0,
                    "completion_tokens": 0,
                    "total_tokens": 0,
                }
            return {
                "request_count": int(row["request_count"]),
                "prompt_tokens": int(row["prompt_tokens"]),
                "completion_tokens": int(row["completion_tokens"]),
                "total_tokens": int(row["total_tokens"]),
            }
        finally:
            conn.close()

    def record_daily_llm_usage(
        self,
        usage_date: str,
        *,
        requests: int = 1,
        prompt_tokens: int = 0,
        completion_tokens: int = 0,
        total_tokens: int = 0,
    ) -> dict[str, int]:
        """Atomically increment persisted daily LLM usage counters."""
        now_iso = _dt_to_iso(utc_now())
        with self.transaction() as conn:
            conn.execute(
                """
                INSERT INTO llm_usage (
                    usage_date, request_count, prompt_tokens,
                    completion_tokens, total_tokens, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(usage_date) DO UPDATE SET
                    request_count = llm_usage.request_count + excluded.request_count,
                    prompt_tokens = llm_usage.prompt_tokens + excluded.prompt_tokens,
                    completion_tokens = llm_usage.completion_tokens + excluded.completion_tokens,
                    total_tokens = llm_usage.total_tokens + excluded.total_tokens,
                    updated_at = excluded.updated_at
                """,
                (
                    usage_date,
                    requests,
                    prompt_tokens,
                    completion_tokens,
                    total_tokens,
                    now_iso,
                ),
            )
            row = conn.execute(
                """
                SELECT request_count, prompt_tokens, completion_tokens, total_tokens
                FROM llm_usage WHERE usage_date = ?
                """,
                (usage_date,),
            ).fetchone()
            assert row is not None
            return {
                "request_count": int(row["request_count"]),
                "prompt_tokens": int(row["prompt_tokens"]),
                "completion_tokens": int(row["completion_tokens"]),
                "total_tokens": int(row["total_tokens"]),
            }
