"""Docker-backed integration tests against live Odoo 18 Community."""

from __future__ import annotations

from collections import Counter
from decimal import Decimal

import pytest
from sentinel.config import get_odoo_settings
from sentinel.exceptions import OdooAuthenticationError, OdooNotFoundError
from sentinel.integrations.odoo_rpc import OdooRPCClient

pytestmark = pytest.mark.integration


@pytest.fixture(scope="module")
def odoo_client() -> OdooRPCClient:
    settings = get_odoo_settings()
    return OdooRPCClient.from_settings(settings)


def test_integration_health_and_authentication(odoo_client: OdooRPCClient) -> None:
    health = odoo_client.health_check(verify_auth=True)
    assert health.ok is True
    assert health.authenticated is True
    assert health.uid is not None and health.uid > 0
    assert health.server_version is not None
    assert health.server_version.startswith("18.0")


def test_integration_invalid_credentials_rejected() -> None:
    settings = get_odoo_settings()
    bad_client = OdooRPCClient(
        url=settings.odoo_url,
        db=settings.odoo_db,
        username=settings.odoo_username,
        password="definitely_wrong_password",
        timeout=settings.odoo_timeout_seconds,
    )
    with pytest.raises(OdooAuthenticationError):
        bad_client.authenticate()


def test_integration_vendors_and_lookup(odoo_client: OdooRPCClient) -> None:
    vendors = odoo_client.get_vendors()
    assert len(vendors) == 3
    refs = {v.ref for v in vendors}
    assert refs == {"SEED-VEND-001", "SEED-VEND-002", "SEED-VEND-003"}

    acme_matches = odoo_client.lookup_vendors(name="Acme")
    assert len(acme_matches) == 1
    acme = odoo_client.get_vendor(acme_matches[0].id)
    assert acme.ref == "SEED-VEND-001"

    with pytest.raises(OdooNotFoundError):
        odoo_client.get_vendor(999_999_999)


def test_integration_purchase_orders_and_decimal_amounts(odoo_client: OdooRPCClient) -> None:
    orders = odoo_client.get_purchase_orders()
    assert len(orders) == 3
    by_name = {po.name: po for po in orders}
    assert set(by_name.keys()) == {"PO-SEED-001", "PO-SEED-002", "PO-SEED-003"}

    po1 = odoo_client.get_purchase_order_by_name("PO-SEED-001")
    assert isinstance(po1.amount_total, Decimal)
    assert po1.amount_total == Decimal("500.0")
    assert len(po1.lines) == 1
    assert isinstance(po1.lines[0].price_unit, Decimal)
    assert po1.lines[0].price_unit == Decimal("50.0")

    with pytest.raises(OdooNotFoundError):
        odoo_client.get_purchase_order_by_name("PO-DOES-NOT-EXIST")


def test_integration_draft_vendor_bills_scenarios(odoo_client: OdooRPCClient) -> None:
    bills = odoo_client.get_draft_vendor_bills()
    assert len(bills) == 5

    for bill in bills:
        assert bill.move_type == "in_invoice"
        assert bill.state == "draft"
        assert isinstance(bill.amount_untaxed, Decimal)
        assert isinstance(bill.amount_tax, Decimal)
        assert isinstance(bill.amount_total, Decimal)
        assert isinstance(bill.amount_residual, Decimal)
        assert len(bill.lines) >= 1
        for line in bill.lines:
            assert isinstance(line.quantity, Decimal)
            assert isinstance(line.price_unit, Decimal)
            assert isinstance(line.price_subtotal, Decimal)

    ref_counts = Counter(b.ref for b in bills)
    # Duplicate vendor bill reference scenario
    assert ref_counts["BILL-ACME-1001"] == 2
    assert ref_counts["BILL-BEACON-2001"] == 1
    assert ref_counts["BILL-CASCADE-3001"] == 1
    assert ref_counts["BILL-UNMATCHED-9001"] == 1

    # Price discrepancy: Beacon bill unit price 145.0 vs PO-SEED-002 120.0
    beacon_bill = next(b for b in bills if b.ref == "BILL-BEACON-2001")
    po2 = odoo_client.get_purchase_order_by_name("PO-SEED-002")
    assert beacon_bill.lines[0].price_unit == Decimal("145.0")
    assert po2.lines[0].price_unit == Decimal("120.0")
    assert beacon_bill.amount_total > po2.amount_total

    # Quantity discrepancy: Cascade bill qty 3.0 vs PO-SEED-003 2.0
    cascade_bill = next(b for b in bills if b.ref == "BILL-CASCADE-3001")
    po3 = odoo_client.get_purchase_order_by_name("PO-SEED-003")
    assert cascade_bill.lines[0].quantity == Decimal("3.0")
    assert po3.lines[0].product_qty == Decimal("2.0")

    # Unmatched invoice: no invoice_origin and no purchase_line_id
    unmatched = next(b for b in bills if b.ref == "BILL-UNMATCHED-9001")
    assert unmatched.invoice_origin is None
    assert unmatched.lines[0].purchase_line_id is None


def test_integration_excludes_customer_posted_and_cancelled_moves(
    odoo_client: OdooRPCClient,
) -> None:
    # Prove the non-draft / non-vendor-bill control records actually exist in Odoo 18
    control_moves = odoo_client._search_read(
        "account.move",
        [("ref", "in", ["CTRL-POSTED-001", "CTRL-CANCEL-001", "CTRL-CUST-001"])],
        ["id", "ref", "move_type", "state"],
    )
    assert len(control_moves) == 3
    by_ref = {m["ref"]: m for m in control_moves}
    assert by_ref["CTRL-POSTED-001"]["move_type"] == "in_invoice"
    assert by_ref["CTRL-POSTED-001"]["state"] == "posted"
    assert by_ref["CTRL-CANCEL-001"]["move_type"] == "in_invoice"
    assert by_ref["CTRL-CANCEL-001"]["state"] == "cancel"
    assert by_ref["CTRL-CUST-001"]["move_type"] == "out_invoice"
    assert by_ref["CTRL-CUST-001"]["state"] == "draft"

    draft_bills = odoo_client.get_draft_vendor_bills()
    draft_ids = {b.id for b in draft_bills}
    draft_refs = {b.ref for b in draft_bills}

    for ctrl_ref, ctrl in by_ref.items():
        assert ctrl["id"] not in draft_ids
        assert ctrl_ref not in draft_refs
        with pytest.raises(OdooNotFoundError):
            odoo_client.get_draft_vendor_bill(int(ctrl["id"]))
