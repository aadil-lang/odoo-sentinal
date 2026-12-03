"""Unit tests for the LangGraph invoice-monitoring workflow orchestrator."""

from __future__ import annotations

import json
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

from langgraph.checkpoint.memory import InMemorySaver
from sentinel.models.odoo import (
    OdooPurchaseOrder,
    OdooPurchaseOrderLine,
    OdooVendorBill,
    OdooVendorBillLine,
)
from sentinel.reconciliation import ReconciliationEngine, ReconciliationStatus
from sentinel.state import (
    InvoiceState,
    RunStatus,
    StateRepository,
    make_invoice_idempotency_key,
)
from sentinel.workflow import InvoiceMonitoringWorkflow


class StubOdooClient:
    """In-memory read-only Odoo client stub for workflow orchestration unit tests."""

    def __init__(
        self,
        bills: list[OdooVendorBill],
        purchase_orders: list[OdooPurchaseOrder],
        *,
        secret_marker: str = "TOP_SECRET_PASSWORD_XYZ",
    ) -> None:
        self._bills = bills
        self._purchase_orders = purchase_orders
        self._password = secret_marker
        self.requested_since: list[datetime | date | str | None] = []

    def get_draft_vendor_bills(
        self,
        *,
        since_write_date: datetime | date | str | None = None,
    ) -> list[OdooVendorBill]:
        self.requested_since.append(since_write_date)
        if since_write_date is None:
            return list(self._bills)
        if isinstance(since_write_date, datetime):
            cutoff = since_write_date
        else:
            cutoff = datetime.fromisoformat(str(since_write_date))
        return [b for b in self._bills if b.write_date is not None and b.write_date >= cutoff]

    def get_purchase_orders(self) -> list[OdooPurchaseOrder]:
        return list(self._purchase_orders)


def _sample_pos() -> list[OdooPurchaseOrder]:
    return [
        OdooPurchaseOrder(
            id=1,
            name="PO-1",
            partner_id=7,
            partner_name="Acme",
            state="purchase",
            currency_id=1,
            currency_name="USD",
            amount_untaxed=Decimal("500.00"),
            amount_tax=Decimal("0.00"),
            amount_total=Decimal("500.00"),
            lines=[
                OdooPurchaseOrderLine(
                    id=10,
                    order_id=1,
                    product_id=100,
                    product_name="Bearing",
                    name="Bearing",
                    product_qty=Decimal("10"),
                    qty_received=Decimal("0"),
                    qty_invoiced=Decimal("0"),
                    price_unit=Decimal("50.00"),
                    price_subtotal=Decimal("500.00"),
                    price_total=Decimal("500.00"),
                    currency_id=1,
                )
            ],
        ),
        OdooPurchaseOrder(
            id=2,
            name="PO-2",
            partner_id=8,
            partner_name="Beacon",
            state="purchase",
            currency_id=1,
            currency_name="USD",
            amount_untaxed=Decimal("400.00"),
            amount_tax=Decimal("0.00"),
            amount_total=Decimal("400.00"),
            lines=[
                OdooPurchaseOrderLine(
                    id=20,
                    order_id=2,
                    product_id=200,
                    product_name="Toner",
                    name="Toner",
                    product_qty=Decimal("4"),
                    qty_received=Decimal("0"),
                    qty_invoiced=Decimal("0"),
                    price_unit=Decimal("100.00"),
                    price_subtotal=Decimal("400.00"),
                    price_total=Decimal("400.00"),
                    currency_id=1,
                )
            ],
        ),
    ]


def _make_bill(
    *,
    bill_id: int,
    ref: str,
    partner_id: int,
    origin: str | None,
    po_line_id: int | None,
    product_id: int,
    qty: str,
    price: str,
    inv_date: date,
    write_dt: datetime,
) -> OdooVendorBill:
    q = Decimal(qty)
    p = Decimal(price)
    total = q * p
    return OdooVendorBill(
        id=bill_id,
        name=None,
        move_type="in_invoice",
        state="draft",
        ref=ref,
        invoice_origin=origin,
        partner_id=partner_id,
        partner_name=f"Vendor {partner_id}",
        invoice_date=inv_date,
        write_date=write_dt,
        currency_id=1,
        currency_name="USD",
        amount_untaxed=total,
        amount_tax=Decimal("0.00"),
        amount_total=total,
        amount_residual=total,
        lines=[
            OdooVendorBillLine(
                id=bill_id * 10,
                move_id=bill_id,
                product_id=product_id,
                product_name=f"Prod {product_id}",
                name=f"Line {bill_id}",
                quantity=q,
                price_unit=p,
                discount=Decimal("0"),
                price_subtotal=total,
                price_total=total,
                purchase_line_id=po_line_id,
                currency_id=1,
            )
        ],
    )


def _sample_bills() -> list[OdooVendorBill]:
    wd = datetime(2026, 12, 3, 10, 0, 0, tzinfo=UTC)
    return [
        _make_bill(
            bill_id=1,
            ref="BILL-ACME-1001",
            partner_id=7,
            origin="PO-1",
            po_line_id=10,
            product_id=100,
            qty="10",
            price="50.00",
            inv_date=date(2026, 12, 1),
            write_dt=wd,
        ),
        _make_bill(
            bill_id=2,
            ref="BILL-BEACON-2001",
            partner_id=8,
            origin="PO-2",
            po_line_id=20,
            product_id=200,
            qty="4",
            price="125.00",
            inv_date=date(2026, 12, 1),
            write_dt=wd,
        ),
        _make_bill(
            bill_id=3,
            ref="BILL-ACME-1001",
            partner_id=7,
            origin="PO-1",
            po_line_id=10,
            product_id=100,
            qty="10",
            price="50.00",
            inv_date=date(2026, 12, 2),
            write_dt=wd,
        ),
        _make_bill(
            bill_id=4,
            ref="BILL-UNMATCHED-4001",
            partner_id=7,
            origin=None,
            po_line_id=None,
            product_id=999,
            qty="1",
            price="99.00",
            inv_date=date(2026, 12, 2),
            write_dt=wd,
        ),
    ]


def test_clean_execution_multiple_invoices_and_serializable_checkpoints(tmp_path: Path) -> None:
    repo = StateRepository(tmp_path / "wf.db")
    odoo = StubOdooClient(_sample_bills(), _sample_pos())
    saver = InMemorySaver()
    workflow = InvoiceMonitoringWorkflow(
        odoo_client=odoo,  # type: ignore[arg-type]
        reconciliation_engine=ReconciliationEngine(),
        state_repo=repo,
        checkpointer=saver,
    )

    summary = workflow.run(run_id="run-clean-1", idempotency_key="run-clean-key")
    assert summary.run_status == RunStatus.COMPLETED
    assert summary.processed_bill_ids == [1, 2, 3, 4]
    assert summary.skipped_bill_ids == []
    assert summary.failed_bill_ids == []
    assert summary.checkpoint_advanced is True

    by_id = {r.bill_id: r.status for r in summary.results}
    assert by_id == {
        1: ReconciliationStatus.MATCHED,
        2: ReconciliationStatus.PRICE_MISMATCH,
        3: ReconciliationStatus.DUPLICATE,
        4: ReconciliationStatus.UNMATCHED,
    }

    # Verify LangGraph checkpoint is serializable and free of credentials / raw bill data
    graph_state = workflow.graph.get_state({"configurable": {"thread_id": "run-clean-1"}})
    serialized = json.dumps(graph_state.values)
    assert "TOP_SECRET_PASSWORD_XYZ" not in serialized
    assert "BILL-ACME-1001" not in serialized
    assert "125.00" not in serialized


def test_rerunning_completed_and_already_reconciled_invoices_skips_duplicates(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "wf_idem.db"
    bills = _sample_bills()
    pos = _sample_pos()

    repo1 = StateRepository(db_path)
    wf1 = InvoiceMonitoringWorkflow(
        odoo_client=StubOdooClient(bills, pos),  # type: ignore[arg-type]
        reconciliation_engine=ReconciliationEngine(),
        state_repo=repo1,
    )
    first = wf1.run(run_id="run-1", idempotency_key="fixed-run-key")
    assert first.run_status == RunStatus.COMPLETED
    assert len(first.processed_bill_ids) == 4

    # Same run idempotency key returns completed run immediately without reprocessing
    dup_run = wf1.run(run_id="run-1b", idempotency_key="fixed-run-key")
    assert dup_run.run_id == "run-1"
    assert dup_run.checkpoint_advanced is False

    # Restart repository + new run without idempotency key skips already RECONCILED invoices
    repo2 = StateRepository(db_path)
    odoo2 = StubOdooClient(bills, pos)
    wf2 = InvoiceMonitoringWorkflow(
        odoo_client=odoo2,  # type: ignore[arg-type]
        reconciliation_engine=ReconciliationEngine(),
        state_repo=repo2,
    )
    second = wf2.run(run_id="run-2")
    assert second.run_status == RunStatus.COMPLETED
    assert second.processed_bill_ids == []
    assert second.skipped_bill_ids == [1, 2, 3, 4]
    assert second.checkpoint_advanced is False
    assert len(repo2.list_reconciliation_results()) == 4


def test_changed_write_date_reprocesses_updated_bill_and_advances_checkpoint(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "wf_wd.db"
    bills = _sample_bills()
    pos = _sample_pos()

    repo = StateRepository(db_path)
    wf1 = InvoiceMonitoringWorkflow(
        odoo_client=StubOdooClient(bills, pos),  # type: ignore[arg-type]
        reconciliation_engine=ReconciliationEngine(),
        state_repo=repo,
    )
    res1 = wf1.run(run_id="run-wd-1")
    assert res1.checkpoint_advanced is True
    initial_cp = repo.get_polling_checkpoint()
    assert initial_cp is not None

    # Bill 2 is corrected in Odoo with a newer write_date and corrected unit price (100.00)
    newer_wd = initial_cp.last_write_date + timedelta(minutes=15)
    updated_bill_2 = _make_bill(
        bill_id=2,
        ref="BILL-BEACON-2001",
        partner_id=8,
        origin="PO-2",
        po_line_id=20,
        product_id=200,
        qty="4",
        price="100.00",
        inv_date=date(2026, 12, 1),
        write_dt=newer_wd,
    )
    updated_bills = [bills[0], updated_bill_2, bills[2], bills[3]]
    odoo2 = StubOdooClient(updated_bills, pos)
    wf2 = InvoiceMonitoringWorkflow(
        odoo_client=odoo2,  # type: ignore[arg-type]
        reconciliation_engine=ReconciliationEngine(),
        state_repo=repo,
    )
    res2 = wf2.run(run_id="run-wd-2")
    assert odoo2.requested_since == [initial_cp.last_write_date]
    assert res2.processed_bill_ids == [2]
    assert res2.skipped_bill_ids == [1, 3, 4]
    assert res2.checkpoint_advanced is True
    assert res2.results[0].status == ReconciliationStatus.MATCHED

    new_cp = repo.get_polling_checkpoint()
    assert new_cp is not None
    assert new_cp.last_write_date == newer_wd


def test_individual_invoice_failure_does_not_block_others_or_advance_checkpoint(
    tmp_path: Path,
) -> None:
    class FlakyEngine(ReconciliationEngine):
        def __init__(self, fail_bill_id: int | None) -> None:
            super().__init__()
            self.fail_bill_id = fail_bill_id

        def reconcile_bill(self, bill: OdooVendorBill, *args: Any, **kwargs: Any) -> Any:
            if self.fail_bill_id == bill.id:
                raise RuntimeError("Simulated transient failure")
            return super().reconcile_bill(bill, *args, **kwargs)

    repo = StateRepository(tmp_path / "wf_fail.db")
    odoo = StubOdooClient(_sample_bills(), _sample_pos())
    engine = FlakyEngine(fail_bill_id=2)
    wf = InvoiceMonitoringWorkflow(
        odoo_client=odoo,  # type: ignore[arg-type]
        reconciliation_engine=engine,
        state_repo=repo,
    )

    failed_summary = wf.run(run_id="run-partial")
    assert failed_summary.run_status == RunStatus.FAILED
    assert failed_summary.processed_bill_ids == [1, 3, 4]
    assert failed_summary.failed_bill_ids == [2]
    assert failed_summary.checkpoint_advanced is False
    assert repo.get_polling_checkpoint() is None
    assert repo.get_invoice_state(2).state == InvoiceState.FAILED
    assert repo.get_invoice_state(1).state == InvoiceState.RECONCILED
    assert repo.get_invoice_state(3).state == InvoiceState.RECONCILED
    assert repo.get_invoice_state(4).state == InvoiceState.RECONCILED

    # Fix transient error and resume the failed run: only bill 2 is processed
    engine.fail_bill_id = None
    resumed = wf.resume("run-partial")
    assert resumed.run_status == RunStatus.COMPLETED
    assert resumed.processed_bill_ids == [2]
    assert resumed.skipped_bill_ids == [1, 3, 4]
    assert resumed.failed_bill_ids == []
    assert resumed.checkpoint_advanced is True
    assert repo.get_invoice_state(2).state == InvoiceState.RECONCILED
    assert len(repo.list_reconciliation_results(run_id="run-partial")) == 4


def test_interrupted_run_recovery_resumes_cleanly_after_restart(tmp_path: Path) -> None:
    db_path = tmp_path / "wf_resume.db"
    bills = _sample_bills()
    pos = _sample_pos()

    repo1 = StateRepository(db_path)
    repo1.create_run("run-crashed", start_immediately=True)
    repo1.mark_step_completed("run-crashed", "discover_invoices")
    repo1.mark_step_completed("run-crashed", "register_invoices")

    # Simulate Bill 1 already reconciled, Bill 2 stuck CLAIMED when process crashed
    b1, b2 = bills[0], bills[1]
    k1 = make_invoice_idempotency_key(b1.id, b1.write_date)
    k2 = make_invoice_idempotency_key(b2.id, b2.write_date)
    assert repo1.claim_invoice(b1.id, "run-crashed", k1).claimed is True
    b1_result = ReconciliationEngine().reconcile_bill(b1, pos)
    repo1.record_reconciliation_result("run-crashed", b1_result, k1)
    assert repo1.claim_invoice(b2.id, "run-crashed", k2).claimed is True

    # New process restarts with fresh repository and workflow
    repo2 = StateRepository(db_path)
    wf2 = InvoiceMonitoringWorkflow(
        odoo_client=StubOdooClient(bills, pos),  # type: ignore[arg-type]
        reconciliation_engine=ReconciliationEngine(),
        state_repo=repo2,
    )
    summary = wf2.resume("run-crashed")
    assert summary.run_status == RunStatus.COMPLETED
    assert summary.skipped_bill_ids == [1]
    assert summary.processed_bill_ids == [2, 3, 4]
    assert summary.checkpoint_advanced is True

    # Bill 3 must still be recognized as DUPLICATE of Bill 1 after recovery
    by_id = {r.bill_id: r.status for r in summary.results}
    assert by_id == {
        1: ReconciliationStatus.MATCHED,
        2: ReconciliationStatus.PRICE_MISMATCH,
        3: ReconciliationStatus.DUPLICATE,
        4: ReconciliationStatus.UNMATCHED,
    }


def test_concurrent_claim_conflict_skips_bill_without_advancing_checkpoint(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "wf_concurrent.db"
    bills = _sample_bills()
    pos = _sample_pos()
    repo = StateRepository(db_path)

    # Another worker currently holds an active claim on Bill 2
    repo.create_run("other-worker", start_immediately=True)
    b2 = bills[1]
    k2 = make_invoice_idempotency_key(b2.id, b2.write_date)
    assert repo.claim_invoice(b2.id, "other-worker", k2).claimed is True

    wf = InvoiceMonitoringWorkflow(
        odoo_client=StubOdooClient(bills, pos),  # type: ignore[arg-type]
        reconciliation_engine=ReconciliationEngine(),
        state_repo=repo,
    )
    summary = wf.run(run_id="run-main")
    assert summary.run_status == RunStatus.COMPLETED
    assert summary.processed_bill_ids == [1, 3, 4]
    assert summary.skipped_bill_ids == [2]
    # Bill 2 is still CLAIMED by other-worker, so checkpoint must NOT advance yet
    assert summary.checkpoint_advanced is False
    assert repo.get_polling_checkpoint() is None
