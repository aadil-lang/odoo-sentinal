"""Unit and concurrency tests for SQLite-backed durable workflow state."""

from __future__ import annotations

import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

import pytest
from sentinel.models.odoo import OdooVendorBill
from sentinel.reconciliation.models import BillReconciliationResult, ReconciliationStatus
from sentinel.state import (
    InvalidStateTransitionError,
    InvoiceState,
    RunStatus,
    StateNotFoundError,
    StateRepository,
    make_invoice_idempotency_key,
)


def _sample_bill(
    bill_id: int = 101,
    ref: str = "BILL-ACME-1001",
    write_date: datetime | None = None,
) -> OdooVendorBill:
    return OdooVendorBill(
        id=bill_id,
        name=None,
        move_type="in_invoice",
        state="draft",
        ref=ref,
        invoice_origin="PO-SEED-001",
        partner_id=7,
        partner_name="Acme Industrial Supplies",
        write_date=write_date or datetime(2026, 12, 3, 10, 27, 27, tzinfo=UTC),
        amount_untaxed=Decimal("500.00"),
        amount_tax=Decimal("0.00"),
        amount_total=Decimal("500.00"),
        amount_residual=Decimal("500.00"),
    )


def _sample_result(bill_id: int = 101, ref: str = "BILL-ACME-1001") -> BillReconciliationResult:
    return BillReconciliationResult(
        bill_id=bill_id,
        bill_ref=ref,
        normalized_ref="BILLACME1001",
        partner_id=7,
        partner_name="Acme Industrial Supplies",
        status=ReconciliationStatus.MATCHED,
        matched_po_ids=[1],
        matched_po_names=["PO-SEED-001"],
        matched_po_line_ids=[1],
        reasons=["Clean match"],
        bill_amount_total=Decimal("500.00"),
        expected_po_total=Decimal("500.00"),
    )


def test_wal_mode_and_foreign_keys_enabled(tmp_path: Path) -> None:
    db_path = tmp_path / "state.db"
    repo = StateRepository(db_path)
    pragmas = repo.get_pragmas()
    assert pragmas["journal_mode"].lower() == "wal"
    assert pragmas["foreign_keys"] == 1

    with pytest.raises(sqlite3.IntegrityError), repo.transaction() as conn:
        conn.execute(
            """
            INSERT INTO run_steps (run_id, step_name, status, output_json, completed_at)
            VALUES ('nonexistent-run', 'step1', 'COMPLETED', '{}', '2026-12-03T00:00:00+00:00')
            """
        )


def test_persistence_across_repository_restarts(tmp_path: Path) -> None:
    db_path = tmp_path / "state.db"
    repo1 = StateRepository(db_path)

    run = repo1.create_run("run-001", idempotency_key="run-key-001", start_immediately=True)
    assert run.status == RunStatus.RUNNING
    assert repo1.mark_step_completed("run-001", "fetch_bills", {"count": 1}) is True

    bill = _sample_bill()
    key = make_invoice_idempotency_key(bill.id, bill.write_date)
    claim = repo1.claim_invoice(
        bill.id,
        "run-001",
        key,
        partner_id=bill.partner_id,
        bill_ref=bill.ref,
        write_date=bill.write_date,
    )
    assert claim.claimed is True

    result = _sample_result(bill.id, bill.ref or "")
    repo1.record_reconciliation_result("run-001", result, key)
    repo1.save_polling_checkpoint(bill.write_date or datetime.now(UTC), run_id="run-001")
    repo1.transition_run("run-001", RunStatus.COMPLETED)

    # Simulate process restart with a brand-new repository instance
    repo2 = StateRepository(db_path)
    loaded_run = repo2.get_run("run-001")
    assert loaded_run.status == RunStatus.COMPLETED
    assert loaded_run.completed_at is not None
    assert loaded_run.created_at.tzinfo == UTC

    inv = repo2.get_invoice_state(bill.id)
    assert inv.state == InvoiceState.RECONCILED
    assert inv.last_write_date == bill.write_date

    results = repo2.list_reconciliation_results(run_id="run-001")
    assert len(results) == 1
    assert results[0] == result

    checkpoint = repo2.get_polling_checkpoint()
    assert checkpoint is not None
    assert checkpoint.last_write_date == bill.write_date
    assert checkpoint.last_run_id == "run-001"
    assert repo2.is_step_completed("run-001", "fetch_bills") is True
    assert repo2.is_step_completed("run-001", "reconcile_bill:101") is True


def test_duplicate_claims_rejected(tmp_path: Path) -> None:
    repo = StateRepository(tmp_path / "state.db")
    repo.create_run("run-a", start_immediately=True)
    repo.create_run("run-b", start_immediately=True)

    bill = _sample_bill()
    key = make_invoice_idempotency_key(bill.id, bill.write_date)

    first = repo.claim_invoice(bill.id, "run-a", key)
    second_same_run = repo.claim_invoice(bill.id, "run-a", key)
    second_other_run = repo.claim_invoice(bill.id, "run-b", key)

    assert first.claimed is True
    assert second_same_run.claimed is False
    assert second_other_run.claimed is False
    assert second_other_run.claimed_by_run_id == "run-a"


def test_concurrent_claims_allow_only_single_winner(tmp_path: Path) -> None:
    db_path = tmp_path / "concurrent.db"
    setup_repo = StateRepository(db_path)
    num_workers = 8
    for idx in range(num_workers):
        setup_repo.create_run(f"worker-{idx}", start_immediately=True)

    bill = _sample_bill(bill_id=555)
    key = make_invoice_idempotency_key(bill.id, bill.write_date)
    barrier = threading.Barrier(num_workers)

    def _attempt(worker_idx: int) -> bool:
        worker_repo = StateRepository(db_path)
        barrier.wait(timeout=10)
        res = worker_repo.claim_invoice(bill.id, f"worker-{worker_idx}", key)
        return res.claimed

    with ThreadPoolExecutor(max_workers=num_workers) as pool:
        outcomes = list(pool.map(_attempt, range(num_workers)))

    assert outcomes.count(True) == 1
    assert outcomes.count(False) == num_workers - 1


def test_transaction_rollback_leaves_state_unchanged(tmp_path: Path) -> None:
    repo = StateRepository(tmp_path / "rollback.db")
    repo.create_run("run-tx", start_immediately=True)

    with pytest.raises(RuntimeError, match="boom"), repo.transaction() as conn:
        conn.execute(
            """
            INSERT INTO invoices (
                bill_id, partner_id, bill_ref, state, last_write_date, idempotency_key, updated_at
            ) VALUES (
                777, 7, 'ROLLBACK-1', 'DISCOVERED', NULL, 'key-777', '2026-12-03T00:00:00+00:00'
            )
            """
        )
        raise RuntimeError("boom")

    with pytest.raises(StateNotFoundError):
        repo.get_invoice_state(777)


def test_invalid_state_transitions_rejected(tmp_path: Path) -> None:
    repo = StateRepository(tmp_path / "transitions.db")
    repo.create_run("run-1", start_immediately=False)

    # PENDING -> COMPLETED directly is invalid
    with pytest.raises(InvalidStateTransitionError):
        repo.transition_run("run-1", RunStatus.COMPLETED)

    repo.transition_run("run-1", RunStatus.RUNNING)
    repo.transition_run("run-1", RunStatus.COMPLETED)

    # COMPLETED is terminal
    with pytest.raises(InvalidStateTransitionError):
        repo.transition_run("run-1", RunStatus.RUNNING)
    with pytest.raises(InvalidStateTransitionError):
        repo.resume_run("run-1")

    repo.create_run("run-2", start_immediately=True)
    bill = _sample_bill(bill_id=202)
    repo.register_or_refresh_invoice(bill, run_id="run-2")

    # DISCOVERED -> RECONCILED without claiming is invalid
    with pytest.raises(InvalidStateTransitionError):
        repo.transition_invoice_state(bill.id, InvoiceState.RECONCILED)
    with pytest.raises(InvalidStateTransitionError):
        repo.record_reconciliation_result(
            "run-2",
            _sample_result(bill.id),
            make_invoice_idempotency_key(bill.id, bill.write_date),
        )

    # Claim and reconcile cleanly, then reject transition out of RECONCILED
    key = make_invoice_idempotency_key(bill.id, bill.write_date)
    assert repo.claim_invoice(bill.id, "run-2", key).claimed is True
    repo.record_reconciliation_result("run-2", _sample_result(bill.id), key)

    with pytest.raises(InvalidStateTransitionError):
        repo.transition_invoice_state(bill.id, InvoiceState.CLAIMED)


def test_interrupted_run_recovery_resumes_without_repeating_completed_steps(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "resume.db"
    repo1 = StateRepository(db_path)
    repo1.create_run("run-crash", start_immediately=True)
    repo1.mark_step_completed("run-crash", "fetch_bills", {"count": 2})

    bill1 = _sample_bill(bill_id=1, ref="BILL-1")
    bill2 = _sample_bill(bill_id=2, ref="BILL-2")
    key1 = make_invoice_idempotency_key(bill1.id, bill1.write_date)
    key2 = make_invoice_idempotency_key(bill2.id, bill2.write_date)

    # Bill 1 finishes reconciliation; Bill 2 is claimed when process crashes
    assert repo1.claim_invoice(bill1.id, "run-crash", key1).claimed is True
    repo1.record_reconciliation_result("run-crash", _sample_result(bill1.id, "BILL-1"), key1)
    assert repo1.claim_invoice(bill2.id, "run-crash", key2).claimed is True

    # Process restarts with a fresh repository
    repo2 = StateRepository(db_path)
    summary = repo2.resume_run("run-crash")
    assert summary.run.status == RunStatus.RUNNING
    assert "fetch_bills" in summary.completed_steps
    assert "reconcile_bill:1" in summary.completed_steps
    assert summary.released_bill_ids == [2]
    assert summary.reconciled_bill_ids == [1]
    assert summary.pending_bill_ids == [2]

    # Completed step and bill 1 cannot be duplicated
    assert repo2.mark_step_completed("run-crash", "fetch_bills") is False
    assert repo2.claim_invoice(bill1.id, "run-crash", key1).claimed is False

    # Released bill 2 can now be reclaimed and completed
    reclaim2 = repo2.claim_invoice(bill2.id, "run-crash", key2)
    assert reclaim2.claimed is True
    repo2.record_reconciliation_result("run-crash", _sample_result(bill2.id, "BILL-2"), key2)
    repo2.transition_run("run-crash", RunStatus.COMPLETED)

    assert len(repo2.list_reconciliation_results(run_id="run-crash")) == 2


def test_idempotency_keys_and_write_date_refresh(tmp_path: Path) -> None:
    tz_plus_5 = timezone(timedelta(hours=5))
    key_utc = make_invoice_idempotency_key(10, datetime(2026, 12, 3, 10, 0, 0, tzinfo=UTC))
    key_offset = make_invoice_idempotency_key(
        10,
        datetime(2026, 12, 3, 15, 0, 0, tzinfo=tz_plus_5),
    )
    key_str = make_invoice_idempotency_key(10, "2026-12-03 10:00:00")
    assert key_utc == key_offset == key_str

    repo = StateRepository(tmp_path / "idem.db")
    r1 = repo.create_run("run-idem-1", idempotency_key="batch-2026-12-03", start_immediately=True)
    r2 = repo.create_run("run-idem-2", idempotency_key="batch-2026-12-03", start_immediately=True)
    assert r1.run_id == r2.run_id

    bill_v1 = _sample_bill(bill_id=10, write_date=datetime(2026, 12, 3, 10, 0, 0, tzinfo=UTC))
    k1 = make_invoice_idempotency_key(bill_v1.id, bill_v1.write_date)
    assert repo.claim_invoice(bill_v1.id, r1.run_id, k1).claimed is True
    repo.record_reconciliation_result(r1.run_id, _sample_result(bill_v1.id), k1)
    repo.transition_run(r1.run_id, RunStatus.COMPLETED)

    # Re-running with same write_date does not duplicate work
    r3 = repo.create_run("run-new", start_immediately=True)
    assert repo.claim_invoice(bill_v1.id, r3.run_id, k1).claimed is False

    # Updating bill write_date in Odoo opens a fresh revision with a new idempotency key
    bill_v2 = _sample_bill(bill_id=10, write_date=datetime(2026, 12, 4, 9, 0, 0, tzinfo=UTC))
    refreshed = repo.register_or_refresh_invoice(bill_v2, run_id=r3.run_id)
    assert refreshed.state == InvoiceState.DISCOVERED
    assert refreshed.idempotency_key != k1
    assert repo.claim_invoice(bill_v2.id, r3.run_id, refreshed.idempotency_key).claimed is True


def test_event_history_is_append_only_and_immutable(tmp_path: Path) -> None:
    db_path = tmp_path / "events.db"
    repo = StateRepository(db_path)
    repo.create_run("run-ev", start_immediately=True)
    bill = _sample_bill(bill_id=303)
    key = make_invoice_idempotency_key(bill.id, bill.write_date)
    repo.claim_invoice(bill.id, "run-ev", key)

    events = repo.list_workflow_events(run_id="run-ev")
    assert [e.event_type for e in events] == [
        "RUN_CREATED",
        "RUN_STARTED",
        "INVOICE_DISCOVERED",
        "INVOICE_CLAIMED",
    ]
    assert all(e.created_at.tzinfo == UTC for e in events)

    with pytest.raises(sqlite3.DatabaseError, match="append-only"), repo.transaction() as conn:
        conn.execute("UPDATE workflow_events SET event_type = 'TAMPERED' WHERE event_id = 1")

    with pytest.raises(sqlite3.DatabaseError, match="append-only"), repo.transaction() as conn:
        conn.execute("DELETE FROM workflow_events WHERE event_id = 1")

    assert len(repo.list_workflow_events(run_id="run-ev")) == 4
