"""Unit tests for the deterministic Decimal invoice reconciliation engine."""

from __future__ import annotations

import json
from datetime import date
from decimal import Decimal

from sentinel.models.odoo import (
    OdooPurchaseOrder,
    OdooPurchaseOrderLine,
    OdooVendorBill,
    OdooVendorBillLine,
)
from sentinel.reconciliation import (
    DiscrepancyType,
    ReconciliationConfig,
    ReconciliationEngine,
    ReconciliationStatus,
    normalize_invoice_ref,
)


def _po_line(
    line_id: int = 10,
    order_id: int = 1,
    product_id: int | None = 100,
    qty: str = "10",
    price: str = "50.00",
) -> OdooPurchaseOrderLine:
    q = Decimal(qty)
    p = Decimal(price)
    subtotal = q * p
    return OdooPurchaseOrderLine(
        id=line_id,
        order_id=order_id,
        product_id=product_id,
        product_name=f"Prod {product_id}",
        name=f"Item {line_id}",
        product_qty=q,
        qty_received=Decimal("0"),
        qty_invoiced=Decimal("0"),
        price_unit=p,
        price_subtotal=subtotal,
        price_total=subtotal,
        currency_id=1,
        currency_name="USD",
    )


def _po(
    po_id: int = 1,
    name: str = "PO-001",
    partner_id: int = 7,
    partner_ref: str | None = "VEND-PO-001",
    state: str = "purchase",
    currency_id: int | None = 1,
    lines: list[OdooPurchaseOrderLine] | None = None,
) -> OdooPurchaseOrder:
    po_lines = lines if lines is not None else [_po_line(order_id=po_id)]
    total = sum((line.price_subtotal for line in po_lines), start=Decimal("0"))
    return OdooPurchaseOrder(
        id=po_id,
        name=name,
        partner_id=partner_id,
        partner_name="Acme",
        partner_ref=partner_ref,
        state=state,
        invoice_status="to invoice",
        currency_id=currency_id,
        currency_name="USD",
        amount_untaxed=total,
        amount_tax=Decimal("0"),
        amount_total=total,
        lines=po_lines,
    )


def _bill_line(
    line_id: int = 101,
    move_id: int = 50,
    product_id: int | None = 100,
    qty: str = "10",
    price: str = "50.00",
    discount: str = "0",
    purchase_line_id: int | None = 10,
    subtotal_override: str | None = None,
) -> OdooVendorBillLine:
    q = Decimal(qty)
    p = Decimal(price)
    d = Decimal(discount)
    eff_price = p * (Decimal("100") - d) / Decimal("100")
    subtotal = Decimal(subtotal_override) if subtotal_override is not None else q * eff_price
    return OdooVendorBillLine(
        id=line_id,
        move_id=move_id,
        product_id=product_id,
        product_name=f"Prod {product_id}",
        name=f"Bill Line {line_id}",
        quantity=q,
        price_unit=p,
        discount=d,
        price_subtotal=subtotal,
        price_total=subtotal,
        purchase_line_id=purchase_line_id,
        currency_id=1,
        currency_name="USD",
    )


def _bill(
    bill_id: int = 50,
    ref: str | None = "INV-1001",
    partner_id: int | None = 7,
    invoice_origin: str | None = "PO-001",
    invoice_date: date | None = date(2026, 12, 1),
    currency_id: int | None = 1,
    lines: list[OdooVendorBillLine] | None = None,
    total_override: str | None = None,
) -> OdooVendorBill:
    bill_lines = lines if lines is not None else [_bill_line(move_id=bill_id)]
    total = (
        Decimal(total_override)
        if total_override is not None
        else sum((line.price_subtotal for line in bill_lines), start=Decimal("0"))
    )
    return OdooVendorBill(
        id=bill_id,
        name=None,
        move_type="in_invoice",
        state="draft",
        ref=ref,
        invoice_origin=invoice_origin,
        partner_id=partner_id,
        partner_name="Acme",
        invoice_date=invoice_date,
        currency_id=currency_id,
        currency_name="USD",
        amount_untaxed=total,
        amount_tax=Decimal("0"),
        amount_total=total,
        amount_residual=total,
        lines=bill_lines,
    )


def test_clean_match_via_odoo_purchase_line_id() -> None:
    engine = ReconciliationEngine()
    result = engine.reconcile_bill(_bill(), [_po()])
    assert result.status == ReconciliationStatus.MATCHED
    assert result.matched_po_ids == [1]
    assert result.matched_po_line_ids == [10]
    assert result.line_matches[0].match_method == "odoo_purchase_line_id"
    assert result.discrepancies == []
    assert result.bill_amount_total == Decimal("500.00")
    assert result.expected_po_total == Decimal("500.00")


def test_clean_match_via_origin_and_product_fallback() -> None:
    engine = ReconciliationEngine()
    bill = _bill(
        invoice_origin="VEND-PO-001",
        lines=[_bill_line(purchase_line_id=None, product_id=100)],
    )
    result = engine.reconcile_bill(bill, [_po()])
    assert result.status == ReconciliationStatus.MATCHED
    assert result.line_matches[0].match_method == "product_id_fallback"


def test_clean_match_via_unique_vendor_po_product_fallback() -> None:
    engine = ReconciliationEngine()
    bill = _bill(
        invoice_origin=None,
        lines=[_bill_line(purchase_line_id=None, product_id=100)],
    )
    result = engine.reconcile_bill(bill, [_po()])
    assert result.status == ReconciliationStatus.MATCHED
    assert result.matched_po_ids == [1]


def test_price_mismatch_and_configurable_tolerances() -> None:
    po = _po(lines=[_po_line(qty="3", price="19.99")])
    bill = _bill(lines=[_bill_line(qty="3", price="20.04")])

    strict_result = ReconciliationEngine().reconcile_bill(bill, [po])
    assert strict_result.status == ReconciliationStatus.PRICE_MISMATCH
    assert strict_result.discrepancies[0].discrepancy_type == DiscrepancyType.PRICE
    assert strict_result.discrepancies[0].difference == Decimal("0.05")

    abs_tol_engine = ReconciliationEngine(
        ReconciliationConfig(
            price_abs_tolerance=Decimal("0.05"),
            total_abs_tolerance=Decimal("0.20"),
        )
    )
    assert abs_tol_engine.reconcile_bill(bill, [po]).status == ReconciliationStatus.MATCHED

    pct_tol_engine = ReconciliationEngine(
        ReconciliationConfig(
            price_pct_tolerance=Decimal("0.01"),
            total_abs_tolerance=Decimal("0.20"),
        )
    )
    assert pct_tol_engine.reconcile_bill(bill, [po]).status == ReconciliationStatus.MATCHED


def test_quantity_mismatch_and_tolerance() -> None:
    po = _po(lines=[_po_line(qty="2", price="250.00")])
    bill = _bill(lines=[_bill_line(qty="3", price="250.00")])

    result = ReconciliationEngine().reconcile_bill(bill, [po])
    assert result.status == ReconciliationStatus.QUANTITY_MISMATCH
    assert result.discrepancies[0].discrepancy_type == DiscrepancyType.QUANTITY
    assert result.discrepancies[0].difference == Decimal("1")

    tol_engine = ReconciliationEngine(
        ReconciliationConfig(
            quantity_abs_tolerance=Decimal("1"),
            total_abs_tolerance=Decimal("250.00"),
        )
    )
    assert tol_engine.reconcile_bill(bill, [po]).status == ReconciliationStatus.MATCHED


def test_combined_price_and_quantity_mismatch_requires_review() -> None:
    po = _po(lines=[_po_line(qty="2", price="100.00")])
    bill = _bill(lines=[_bill_line(qty="3", price="110.00")])

    result = ReconciliationEngine().reconcile_bill(bill, [po])
    assert result.status == ReconciliationStatus.REVIEW_REQUIRED
    types = {d.discrepancy_type for d in result.discrepancies}
    assert types == {DiscrepancyType.PRICE, DiscrepancyType.QUANTITY}


def test_unmatched_bills_never_marked_duplicate() -> None:
    engine = ReconciliationEngine(ReconciliationConfig(require_vendor_reference=False))
    b1 = _bill(
        bill_id=1,
        ref=None,
        invoice_origin=None,
        lines=[_bill_line(product_id=999, purchase_line_id=None)],
    )
    b2 = _bill(
        bill_id=2,
        ref=None,
        invoice_origin=None,
        lines=[_bill_line(product_id=998, purchase_line_id=None)],
    )
    report = engine.reconcile_batch([b1, b2], [_po()])
    assert [r.status for r in report.results] == [
        ReconciliationStatus.UNMATCHED,
        ReconciliationStatus.UNMATCHED,
    ]


def test_duplicate_detection_normalizes_ref_and_scopes_to_vendor() -> None:
    assert normalize_invoice_ref(" inv-1001 ") == "INV1001"
    assert normalize_invoice_ref("INV/1001") == "INV1001"
    assert normalize_invoice_ref("---") is None

    engine = ReconciliationEngine()
    b1 = _bill(bill_id=10, ref="INV-1001", partner_id=7, invoice_date=date(2026, 12, 1))
    b2 = _bill(bill_id=11, ref=" inv / 1001 ", partner_id=7, invoice_date=date(2026, 12, 2))
    other_vendor_bill = _bill(
        bill_id=12,
        ref="INV-1001",
        partner_id=8,
        invoice_origin=None,
        lines=[_bill_line(product_id=555, purchase_line_id=None)],
    )
    # Shuffle input order to verify determinism
    report = engine.reconcile_batch([b2, other_vendor_bill, b1], [_po()])
    by_id = {r.bill_id: r for r in report.results}

    assert by_id[10].status == ReconciliationStatus.MATCHED
    assert by_id[11].status == ReconciliationStatus.DUPLICATE
    assert by_id[11].duplicate_of_bill_ids == [10]
    assert by_id[12].status == ReconciliationStatus.UNMATCHED


def test_ambiguous_matches_require_review() -> None:
    engine = ReconciliationEngine()

    # 1. Two PO lines on same PO share the same product_id
    po_dup_lines = _po(
        lines=[
            _po_line(line_id=10, product_id=100, qty="5", price="10.00"),
            _po_line(line_id=11, product_id=100, qty="5", price="10.00"),
        ]
    )
    bill_unlinked = _bill(
        lines=[_bill_line(purchase_line_id=None, product_id=100, qty="5", price="10.00")]
    )
    res_lines = engine.reconcile_bill(bill_unlinked, [po_dup_lines])
    assert res_lines.status == ReconciliationStatus.REVIEW_REQUIRED
    assert res_lines.discrepancies[0].discrepancy_type == DiscrepancyType.AMBIGUOUS_MATCH

    # 2. Two POs for same vendor share the same product_id when origin is missing
    po_a = _po(po_id=1, name="PO-A")
    po_b = _po(po_id=2, name="PO-B", lines=[_po_line(line_id=20, order_id=2, product_id=100)])
    bill_no_origin = _bill(
        invoice_origin=None,
        lines=[_bill_line(purchase_line_id=None, product_id=100)],
    )
    res_pos = engine.reconcile_bill(bill_no_origin, [po_a, po_b])
    assert res_pos.status == ReconciliationStatus.REVIEW_REQUIRED
    assert res_pos.discrepancies[0].discrepancy_type == DiscrepancyType.AMBIGUOUS_MATCH

    # 3. Two bill lines pointing to the same PO line
    bill_two_lines = _bill(
        lines=[
            _bill_line(line_id=1, purchase_line_id=10, qty="5", price="50.00"),
            _bill_line(line_id=2, purchase_line_id=10, qty="5", price="50.00"),
        ]
    )
    assert (
        engine.reconcile_bill(bill_two_lines, [_po()]).status
        == ReconciliationStatus.REVIEW_REQUIRED
    )


def test_missing_and_invalid_data_require_review() -> None:
    engine = ReconciliationEngine()
    review = ReconciliationStatus.REVIEW_REQUIRED

    assert engine.reconcile_bill(_bill(partner_id=None), [_po()]).status == review
    assert engine.reconcile_bill(_bill(lines=[]), [_po()]).status == review
    assert engine.reconcile_bill(_bill(ref=None), [_po()]).status == review
    assert engine.reconcile_bill(_bill(currency_id=2), [_po(currency_id=1)]).status == review
    assert engine.reconcile_bill(_bill(), [_po(state="cancel")]).status == review
    assert (
        engine.reconcile_bill(_bill(lines=[_bill_line(purchase_line_id=9999)]), [_po()]).status
        == review
    )
    assert (
        engine.reconcile_bill(
            _bill(partner_id=99, invoice_origin="PO-001"),
            [_po(partner_id=7)],
        ).status
        == review
    )
    # Unexpected header total discrepancy despite matching line price & qty
    assert engine.reconcile_bill(_bill(total_override="525.00"), [_po()]).status == review


def test_decimal_precision_and_json_serializable_report() -> None:
    # 0.10 + 0.20 == 0.30 exact Decimal arithmetic (no float 0.30000000000000004)
    po = _po(
        lines=[
            _po_line(line_id=10, product_id=100, qty="3", price="0.10"),
            _po_line(line_id=11, product_id=101, qty="1", price="0.20"),
        ]
    )
    bill = _bill(
        lines=[
            _bill_line(line_id=1, product_id=100, qty="3", price="0.10", purchase_line_id=10),
            _bill_line(line_id=2, product_id=101, qty="1", price="0.20", purchase_line_id=11),
        ]
    )
    report = ReconciliationEngine().reconcile_batch([bill], [po])
    assert report.counts_by_status == {"MATCHED": 1}
    assert report.results[0].bill_amount_total == Decimal("0.50")
    assert report.results[0].expected_po_total == Decimal("0.50")

    serialized = json.dumps(report.model_dump(mode="json"))
    parsed = json.loads(serialized)
    assert parsed["results"][0]["status"] == "MATCHED"
    assert parsed["results"][0]["bill_amount_total"] == "0.50"
