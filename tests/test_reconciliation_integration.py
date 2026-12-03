"""Docker-backed integration tests reconciling live seeded Odoo 18 bills and POs."""

from __future__ import annotations

import pytest
from sentinel.config import get_odoo_settings
from sentinel.integrations.odoo_rpc import OdooRPCClient
from sentinel.reconciliation import ReconciliationEngine, ReconciliationStatus

pytestmark = pytest.mark.integration


def test_reconciliation_against_live_seeded_odoo_scenarios() -> None:
    client = OdooRPCClient.from_settings(get_odoo_settings())
    bills = client.get_draft_vendor_bills()
    purchase_orders = client.get_purchase_orders()

    assert len(bills) == 5
    assert len(purchase_orders) == 3

    engine = ReconciliationEngine()
    report = engine.reconcile_batch(bills, purchase_orders)

    assert report.total_bills == 5
    assert report.counts_by_status == {
        "DUPLICATE": 1,
        "MATCHED": 1,
        "PRICE_MISMATCH": 1,
        "QUANTITY_MISMATCH": 1,
        "UNMATCHED": 1,
    }

    by_ref_and_status = {(r.bill_ref, r.status): r for r in report.results}
    assert ("BILL-ACME-1001", ReconciliationStatus.MATCHED) in by_ref_and_status
    assert ("BILL-ACME-1001", ReconciliationStatus.DUPLICATE) in by_ref_and_status
    assert ("BILL-BEACON-2001", ReconciliationStatus.PRICE_MISMATCH) in by_ref_and_status
    assert ("BILL-CASCADE-3001", ReconciliationStatus.QUANTITY_MISMATCH) in by_ref_and_status
    assert ("BILL-UNMATCHED-9001", ReconciliationStatus.UNMATCHED) in by_ref_and_status

    matched = by_ref_and_status[("BILL-ACME-1001", ReconciliationStatus.MATCHED)]
    dup = by_ref_and_status[("BILL-ACME-1001", ReconciliationStatus.DUPLICATE)]
    assert dup.duplicate_of_bill_ids == [matched.bill_id]
