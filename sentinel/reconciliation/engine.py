"""Deterministic Decimal-only invoice reconciliation engine."""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Sequence
from datetime import date
from decimal import Decimal

from sentinel.models.odoo import (
    OdooPurchaseOrder,
    OdooPurchaseOrderLine,
    OdooVendorBill,
    OdooVendorBillLine,
)
from sentinel.reconciliation.models import (
    BillReconciliationResult,
    DiscrepancyType,
    LineDiscrepancy,
    LineMatch,
    ReconciliationConfig,
    ReconciliationReport,
    ReconciliationStatus,
)

_REF_STRIP_RE = re.compile(r"[\s\-_./\\]+")

_REVIEW_DISCREPANCY_TYPES = frozenset(
    {
        DiscrepancyType.MISSING_DATA,
        DiscrepancyType.AMBIGUOUS_MATCH,
        DiscrepancyType.VENDOR,
        DiscrepancyType.CURRENCY,
        DiscrepancyType.PO_STATE,
        DiscrepancyType.UNLINKED_LINE,
        DiscrepancyType.TOTAL,
    }
)


def normalize_invoice_ref(ref: str | None) -> str | None:
    """Normalize a vendor invoice reference for duplicate detection."""
    if ref is None:
        return None
    normalized = _REF_STRIP_RE.sub("", ref.strip().upper())
    return normalized or None


def effective_bill_unit_price(line: OdooVendorBillLine) -> Decimal:
    """Compute effective unit price after percentage discount using Decimal arithmetic."""
    if line.discount == Decimal("0"):
        return line.price_unit
    return (line.price_unit * (Decimal("100") - line.discount)) / Decimal("100")


class ReconciliationEngine:
    """Deterministic, Decimal-only reconciliation engine for draft vendor bills."""

    def __init__(self, config: ReconciliationConfig | None = None) -> None:
        self.config = config or ReconciliationConfig()

    def reconcile_batch(
        self,
        bills: Sequence[OdooVendorBill],
        purchase_orders: Sequence[OdooPurchaseOrder],
    ) -> ReconciliationReport:
        """Reconcile a batch of draft vendor bills deterministically."""
        ordered_bills = sorted(
            bills,
            key=lambda b: (b.invoice_date or date.max, b.id),
        )
        seen_refs: dict[tuple[int, str], int] = {}
        results: list[BillReconciliationResult] = []

        for bill in ordered_bills:
            result = self._reconcile_single(
                bill=bill,
                purchase_orders=purchase_orders,
                seen_refs=seen_refs,
            )
            results.append(result)

        counts = Counter(r.status.value for r in results)
        return ReconciliationReport(
            total_bills=len(results),
            counts_by_status=dict(sorted(counts.items())),
            results=results,
        )

    def reconcile_bill(
        self,
        bill: OdooVendorBill,
        purchase_orders: Sequence[OdooPurchaseOrder],
        *,
        prior_bills: Sequence[OdooVendorBill] = (),
    ) -> BillReconciliationResult:
        """Reconcile a single draft vendor bill against purchase orders and prior bills."""
        seen_refs: dict[tuple[int, str], int] = {}
        ordered_prior = sorted(
            prior_bills,
            key=lambda b: (b.invoice_date or date.max, b.id),
        )
        for prior in ordered_prior:
            if prior.id == bill.id:
                continue
            norm_prior_ref = normalize_invoice_ref(prior.ref)
            if prior.partner_id is not None and norm_prior_ref is not None:
                seen_refs.setdefault((prior.partner_id, norm_prior_ref), prior.id)

        return self._reconcile_single(
            bill=bill,
            purchase_orders=purchase_orders,
            seen_refs=seen_refs,
        )

    def _reconcile_single(
        self,
        *,
        bill: OdooVendorBill,
        purchase_orders: Sequence[OdooPurchaseOrder],
        seen_refs: dict[tuple[int, str], int],
    ) -> BillReconciliationResult:
        norm_ref = normalize_invoice_ref(bill.ref)
        precheck_discrepancies = self._validate_bill_prechecks(bill, norm_ref)
        if precheck_discrepancies:
            return self._build_result(
                bill=bill,
                norm_ref=norm_ref,
                status=ReconciliationStatus.REVIEW_REQUIRED,
                discrepancies=precheck_discrepancies,
            )

        assert bill.partner_id is not None
        if norm_ref is not None:
            dup_key = (bill.partner_id, norm_ref)
            if dup_key in seen_refs:
                original_id = seen_refs[dup_key]
                return BillReconciliationResult(
                    bill_id=bill.id,
                    bill_ref=bill.ref,
                    normalized_ref=norm_ref,
                    partner_id=bill.partner_id,
                    partner_name=bill.partner_name,
                    status=ReconciliationStatus.DUPLICATE,
                    duplicate_of_bill_ids=[original_id],
                    reasons=[
                        f"Duplicate vendor invoice reference {bill.ref!r} "
                        f"(normalized {norm_ref!r}) for vendor {bill.partner_id}; "
                        f"matches earlier bill id={original_id}."
                    ],
                    bill_amount_total=bill.amount_total,
                )
            seen_refs[dup_key] = bill.id

        candidate_pos, selection_discrepancies = self._select_candidate_pos(
            bill=bill,
            purchase_orders=purchase_orders,
        )
        if selection_discrepancies:
            return self._build_result(
                bill=bill,
                norm_ref=norm_ref,
                status=ReconciliationStatus.REVIEW_REQUIRED,
                matched_pos=candidate_pos,
                discrepancies=selection_discrepancies,
            )

        if not candidate_pos:
            return BillReconciliationResult(
                bill_id=bill.id,
                bill_ref=bill.ref,
                normalized_ref=norm_ref,
                partner_id=bill.partner_id,
                partner_name=bill.partner_name,
                status=ReconciliationStatus.UNMATCHED,
                reasons=["No matching purchase order found for vendor bill."],
                bill_amount_total=bill.amount_total,
            )

        header_discrepancies = self._validate_po_headers(bill, candidate_pos)
        if header_discrepancies:
            return self._build_result(
                bill=bill,
                norm_ref=norm_ref,
                status=ReconciliationStatus.REVIEW_REQUIRED,
                matched_pos=candidate_pos,
                discrepancies=header_discrepancies,
            )

        line_matches, line_discrepancies = self._reconcile_lines(bill, candidate_pos)
        expected_po_total = self._compute_expected_po_total(candidate_pos, line_matches)

        has_review_issue = any(
            d.discrepancy_type in _REVIEW_DISCREPANCY_TYPES for d in line_discrepancies
        )
        has_price_mismatch = any(
            d.discrepancy_type == DiscrepancyType.PRICE for d in line_discrepancies
        )
        has_qty_mismatch = any(
            d.discrepancy_type == DiscrepancyType.QUANTITY for d in line_discrepancies
        )

        if (
            not has_review_issue
            and not has_price_mismatch
            and not has_qty_mismatch
            and expected_po_total is not None
        ):
            total_diff = bill.amount_total - expected_po_total
            if abs(total_diff) > self.config.total_abs_tolerance:
                line_discrepancies.append(
                    LineDiscrepancy(
                        discrepancy_type=DiscrepancyType.TOTAL,
                        field_name="amount_total",
                        expected=str(expected_po_total),
                        actual=str(bill.amount_total),
                        difference=total_diff,
                        message=(
                            f"Bill total {bill.amount_total} differs from expected PO total "
                            f"{expected_po_total} by {total_diff}."
                        ),
                    )
                )
                has_review_issue = True

        status = self._classify_outcome(
            has_review_issue=has_review_issue,
            has_price_mismatch=has_price_mismatch,
            has_qty_mismatch=has_qty_mismatch,
        )
        return self._build_result(
            bill=bill,
            norm_ref=norm_ref,
            status=status,
            matched_pos=candidate_pos,
            line_matches=line_matches,
            discrepancies=line_discrepancies,
            expected_po_total=expected_po_total,
        )

    def _validate_bill_prechecks(
        self,
        bill: OdooVendorBill,
        norm_ref: str | None,
    ) -> list[LineDiscrepancy]:
        discrepancies: list[LineDiscrepancy] = []
        if bill.partner_id is None:
            discrepancies.append(
                LineDiscrepancy(
                    discrepancy_type=DiscrepancyType.MISSING_DATA,
                    field_name="partner_id",
                    message="Bill is missing partner_id (vendor identity).",
                )
            )
        if not bill.lines:
            discrepancies.append(
                LineDiscrepancy(
                    discrepancy_type=DiscrepancyType.MISSING_DATA,
                    field_name="lines",
                    message="Bill contains no invoice lines.",
                )
            )
        if self.config.require_vendor_reference and norm_ref is None:
            discrepancies.append(
                LineDiscrepancy(
                    discrepancy_type=DiscrepancyType.MISSING_DATA,
                    field_name="ref",
                    message="Bill is missing vendor invoice reference; cannot verify uniqueness.",
                )
            )
        for line in bill.lines:
            if line.quantity <= Decimal("0"):
                discrepancies.append(
                    LineDiscrepancy(
                        discrepancy_type=DiscrepancyType.MISSING_DATA,
                        bill_line_id=line.id,
                        field_name="quantity",
                        actual=str(line.quantity),
                        message=f"Bill line {line.id} has non-positive quantity {line.quantity}.",
                    )
                )
            if line.price_unit < Decimal("0"):
                discrepancies.append(
                    LineDiscrepancy(
                        discrepancy_type=DiscrepancyType.MISSING_DATA,
                        bill_line_id=line.id,
                        field_name="price_unit",
                        actual=str(line.price_unit),
                        message=f"Bill line {line.id} has negative unit price {line.price_unit}.",
                    )
                )
            if line.discount < Decimal("0") or line.discount > Decimal("100"):
                discrepancies.append(
                    LineDiscrepancy(
                        discrepancy_type=DiscrepancyType.MISSING_DATA,
                        bill_line_id=line.id,
                        field_name="discount",
                        actual=str(line.discount),
                        message=f"Bill line {line.id} has invalid discount {line.discount}%.",
                    )
                )
        return discrepancies

    def _select_candidate_pos(
        self,
        *,
        bill: OdooVendorBill,
        purchase_orders: Sequence[OdooPurchaseOrder],
    ) -> tuple[list[OdooPurchaseOrder], list[LineDiscrepancy]]:
        discrepancies: list[LineDiscrepancy] = []
        po_line_map: dict[int, tuple[OdooPurchaseOrder, OdooPurchaseOrderLine]] = {
            po_line.id: (po, po_line)
            for po in purchase_orders
            for po_line in po.lines
        }

        linked_pos_by_id: dict[int, OdooPurchaseOrder] = {}
        for line in bill.lines:
            if line.purchase_line_id is None:
                continue
            entry = po_line_map.get(line.purchase_line_id)
            if entry is None:
                discrepancies.append(
                    LineDiscrepancy(
                        discrepancy_type=DiscrepancyType.MISSING_DATA,
                        bill_line_id=line.id,
                        po_line_id=line.purchase_line_id,
                        field_name="purchase_line_id",
                        expected=str(line.purchase_line_id),
                        message=(
                            f"Bill line {line.id} references purchase_line_id="
                            f"{line.purchase_line_id}, which was not found."
                        ),
                    )
                )
                continue
            po, _ = entry
            if po.partner_id != bill.partner_id:
                discrepancies.append(
                    LineDiscrepancy(
                        discrepancy_type=DiscrepancyType.VENDOR,
                        bill_line_id=line.id,
                        po_line_id=line.purchase_line_id,
                        field_name="partner_id",
                        expected=str(bill.partner_id),
                        actual=str(po.partner_id),
                        message=(
                            f"Linked PO {po.name} belongs to partner_id={po.partner_id}, "
                            f"expected {bill.partner_id}."
                        ),
                    )
                )
                continue
            linked_pos_by_id[po.id] = po

        if discrepancies:
            return list(linked_pos_by_id.values()), discrepancies

        if linked_pos_by_id:
            return list(linked_pos_by_id.values()), []

        origin = bill.invoice_origin.strip() if bill.invoice_origin else None
        if origin:
            all_origin_matches = [
                po for po in purchase_orders if po.name == origin or po.partner_ref == origin
            ]
            vendor_origin_matches = [
                po for po in all_origin_matches if po.partner_id == bill.partner_id
            ]
            if not vendor_origin_matches and all_origin_matches:
                other_vendors = ", ".join(str(po.partner_id) for po in all_origin_matches)
                discrepancies.append(
                    LineDiscrepancy(
                        discrepancy_type=DiscrepancyType.VENDOR,
                        field_name="invoice_origin",
                        expected=str(bill.partner_id),
                        actual=other_vendors,
                        message=(
                            f"Bill origin {origin!r} matches PO(s) for another vendor "
                            f"({other_vendors})."
                        ),
                    )
                )
                return [], discrepancies
            if len(vendor_origin_matches) > 1:
                discrepancies.append(
                    LineDiscrepancy(
                        discrepancy_type=DiscrepancyType.AMBIGUOUS_MATCH,
                        field_name="invoice_origin",
                        actual=origin,
                        message=(
                            f"Bill origin {origin!r} matched {len(vendor_origin_matches)} "
                            f"purchase orders for vendor {bill.partner_id}."
                        ),
                    )
                )
                return [], discrepancies
            return vendor_origin_matches, []

        if not self.config.allow_product_fallback:
            return [], []

        bill_product_ids = {line.product_id for line in bill.lines if line.product_id is not None}
        if not bill_product_ids:
            return [], []

        vendor_pos = [
            po
            for po in purchase_orders
            if po.partner_id == bill.partner_id and po.state != "cancel"
        ]
        product_matched_pos = [
            po
            for po in vendor_pos
            if bill_product_ids.issubset(
                {pl.product_id for pl in po.lines if pl.product_id is not None}
            )
        ]
        if len(product_matched_pos) > 1:
            names = ", ".join(po.name for po in product_matched_pos)
            discrepancies.append(
                LineDiscrepancy(
                    discrepancy_type=DiscrepancyType.AMBIGUOUS_MATCH,
                    field_name="product_id",
                    message=(
                        f"Fallback product matching found multiple candidate POs ({names}) "
                        f"for vendor {bill.partner_id}; cannot assume match."
                    ),
                )
            )
            return [], discrepancies

        return product_matched_pos, []

    def _validate_po_headers(
        self,
        bill: OdooVendorBill,
        candidate_pos: Sequence[OdooPurchaseOrder],
    ) -> list[LineDiscrepancy]:
        discrepancies: list[LineDiscrepancy] = []
        for po in candidate_pos:
            if po.state == "cancel":
                discrepancies.append(
                    LineDiscrepancy(
                        discrepancy_type=DiscrepancyType.PO_STATE,
                        field_name="state",
                        expected="purchase/done",
                        actual=po.state,
                        message=f"Matched purchase order {po.name} is cancelled.",
                    )
                )
            if self.config.require_currency_match:
                if bill.currency_id is None or po.currency_id is None:
                    discrepancies.append(
                        LineDiscrepancy(
                            discrepancy_type=DiscrepancyType.CURRENCY,
                            field_name="currency_id",
                            expected=str(po.currency_id),
                            actual=str(bill.currency_id),
                            message=(
                                f"Currency missing on bill ({bill.currency_id}) or "
                                f"PO {po.name} ({po.currency_id})."
                            ),
                        )
                    )
                elif bill.currency_id != po.currency_id:
                    discrepancies.append(
                        LineDiscrepancy(
                            discrepancy_type=DiscrepancyType.CURRENCY,
                            field_name="currency_id",
                            expected=str(po.currency_id),
                            actual=str(bill.currency_id),
                            message=(
                                f"Bill currency_id={bill.currency_id} does not match "
                                f"PO {po.name} currency_id={po.currency_id}."
                            ),
                        )
                    )
        return discrepancies

    def _reconcile_lines(
        self,
        bill: OdooVendorBill,
        candidate_pos: Sequence[OdooPurchaseOrder],
    ) -> tuple[list[LineMatch], list[LineDiscrepancy]]:
        po_line_map: dict[int, tuple[OdooPurchaseOrder, OdooPurchaseOrderLine]] = {
            po_line.id: (po, po_line)
            for po in candidate_pos
            for po_line in po.lines
        }
        matches: list[LineMatch] = []
        discrepancies: list[LineDiscrepancy] = []
        claimed_po_line_ids: set[int] = set()

        for bill_line in bill.lines:
            matched_pair, match_method, match_err = self._match_single_line(
                bill_line=bill_line,
                candidate_pos=candidate_pos,
                po_line_map=po_line_map,
            )
            if match_err is not None:
                discrepancies.append(match_err)
                continue
            assert matched_pair is not None
            po, po_line = matched_pair

            if po_line.id in claimed_po_line_ids:
                discrepancies.append(
                    LineDiscrepancy(
                        discrepancy_type=DiscrepancyType.AMBIGUOUS_MATCH,
                        bill_line_id=bill_line.id,
                        po_line_id=po_line.id,
                        message=(
                            f"Multiple bill lines map to PO line {po_line.id} on {po.name}."
                        ),
                    )
                )
                continue
            claimed_po_line_ids.add(po_line.id)

            eff_price = effective_bill_unit_price(bill_line)
            matches.append(
                LineMatch(
                    bill_line_id=bill_line.id,
                    po_id=po.id,
                    po_line_id=po_line.id,
                    match_method=match_method,
                    bill_quantity=bill_line.quantity,
                    po_quantity=po_line.product_qty,
                    bill_unit_price=eff_price,
                    po_unit_price=po_line.price_unit,
                    bill_subtotal=bill_line.price_subtotal,
                    po_subtotal=po_line.price_subtotal,
                )
            )
            discrepancies.extend(self._compare_matched_line(bill_line, po_line, eff_price))

        return matches, discrepancies

    def _match_single_line(
        self,
        *,
        bill_line: OdooVendorBillLine,
        candidate_pos: Sequence[OdooPurchaseOrder],
        po_line_map: dict[int, tuple[OdooPurchaseOrder, OdooPurchaseOrderLine]],
    ) -> tuple[tuple[OdooPurchaseOrder, OdooPurchaseOrderLine] | None, str, LineDiscrepancy | None]:
        if bill_line.purchase_line_id is not None:
            entry = po_line_map.get(bill_line.purchase_line_id)
            if entry is None:
                return (
                    None,
                    "",
                    LineDiscrepancy(
                        discrepancy_type=DiscrepancyType.MISSING_DATA,
                        bill_line_id=bill_line.id,
                        po_line_id=bill_line.purchase_line_id,
                        field_name="purchase_line_id",
                        message=(
                            f"Referenced PO line {bill_line.purchase_line_id} not in candidate POs."
                        ),
                    ),
                )
            po, po_line = entry
            if (
                bill_line.product_id is not None
                and po_line.product_id is not None
                and bill_line.product_id != po_line.product_id
            ):
                return (
                    None,
                    "",
                    LineDiscrepancy(
                        discrepancy_type=DiscrepancyType.AMBIGUOUS_MATCH,
                        bill_line_id=bill_line.id,
                        po_line_id=po_line.id,
                        field_name="product_id",
                        expected=str(po_line.product_id),
                        actual=str(bill_line.product_id),
                        message=(
                            f"Bill line {bill_line.id} product_id={bill_line.product_id} conflicts "
                            f"with linked PO line {po_line.id} product_id={po_line.product_id}."
                        ),
                    ),
                )
            return (po, po_line), "odoo_purchase_line_id", None

        if not self.config.allow_product_fallback or bill_line.product_id is None:
            return (
                None,
                "",
                LineDiscrepancy(
                    discrepancy_type=DiscrepancyType.UNLINKED_LINE,
                    bill_line_id=bill_line.id,
                    field_name="purchase_line_id",
                    message=(
                        f"Bill line {bill_line.id} has no purchase_line_id and cannot be "
                        "deterministically matched without product_id fallback."
                    ),
                ),
            )

        product_matches = [
            (po, pl)
            for po in candidate_pos
            for pl in po.lines
            if pl.product_id == bill_line.product_id
        ]
        if len(product_matches) == 1:
            return product_matches[0], "product_id_fallback", None
        if len(product_matches) > 1:
            return (
                None,
                "",
                LineDiscrepancy(
                    discrepancy_type=DiscrepancyType.AMBIGUOUS_MATCH,
                    bill_line_id=bill_line.id,
                    field_name="product_id",
                    actual=str(bill_line.product_id),
                    message=(
                        f"Bill line {bill_line.id} product_id={bill_line.product_id} matched "
                        f"{len(product_matches)} PO lines ambiguously."
                    ),
                ),
            )
        return (
            None,
            "",
            LineDiscrepancy(
                discrepancy_type=DiscrepancyType.UNLINKED_LINE,
                bill_line_id=bill_line.id,
                field_name="product_id",
                actual=str(bill_line.product_id),
                message=(
                    f"Bill line {bill_line.id} product_id={bill_line.product_id} "
                    "not found on matched PO(s)."
                ),
            ),
        )

    def _compare_matched_line(
        self,
        bill_line: OdooVendorBillLine,
        po_line: OdooPurchaseOrderLine,
        effective_bill_price: Decimal,
    ) -> list[LineDiscrepancy]:
        discrepancies: list[LineDiscrepancy] = []

        price_diff = effective_bill_price - po_line.price_unit
        allowed_price_tol = max(
            self.config.price_abs_tolerance,
            abs(po_line.price_unit) * self.config.price_pct_tolerance,
        )
        if abs(price_diff) > allowed_price_tol:
            discrepancies.append(
                LineDiscrepancy(
                    discrepancy_type=DiscrepancyType.PRICE,
                    bill_line_id=bill_line.id,
                    po_line_id=po_line.id,
                    field_name="price_unit",
                    expected=str(po_line.price_unit),
                    actual=str(effective_bill_price),
                    difference=price_diff,
                    message=(
                        f"Unit price mismatch on bill line {bill_line.id}: "
                        f"billed {effective_bill_price} vs PO {po_line.price_unit} "
                        f"(diff {price_diff})."
                    ),
                )
            )

        qty_diff = bill_line.quantity - po_line.product_qty
        if abs(qty_diff) > self.config.quantity_abs_tolerance:
            discrepancies.append(
                LineDiscrepancy(
                    discrepancy_type=DiscrepancyType.QUANTITY,
                    bill_line_id=bill_line.id,
                    po_line_id=po_line.id,
                    field_name="quantity",
                    expected=str(po_line.product_qty),
                    actual=str(bill_line.quantity),
                    difference=qty_diff,
                    message=(
                        f"Quantity mismatch on bill line {bill_line.id}: "
                        f"billed {bill_line.quantity} vs PO {po_line.product_qty} "
                        f"(diff {qty_diff})."
                    ),
                )
            )

        return discrepancies

    def _compute_expected_po_total(
        self,
        candidate_pos: Sequence[OdooPurchaseOrder],
        line_matches: Sequence[LineMatch],
    ) -> Decimal | None:
        if not candidate_pos:
            return None
        if len(candidate_pos) == 1 and len(line_matches) == len(candidate_pos[0].lines):
            return candidate_pos[0].amount_total
        if line_matches:
            return sum((m.po_subtotal for m in line_matches), start=Decimal("0"))
        return candidate_pos[0].amount_total if len(candidate_pos) == 1 else None

    def _classify_outcome(
        self,
        *,
        has_review_issue: bool,
        has_price_mismatch: bool,
        has_qty_mismatch: bool,
    ) -> ReconciliationStatus:
        if has_review_issue:
            return ReconciliationStatus.REVIEW_REQUIRED
        if has_price_mismatch and has_qty_mismatch:
            return ReconciliationStatus.REVIEW_REQUIRED
        if has_price_mismatch:
            return ReconciliationStatus.PRICE_MISMATCH
        if has_qty_mismatch:
            return ReconciliationStatus.QUANTITY_MISMATCH
        return ReconciliationStatus.MATCHED

    def _build_result(
        self,
        *,
        bill: OdooVendorBill,
        norm_ref: str | None,
        status: ReconciliationStatus,
        matched_pos: Sequence[OdooPurchaseOrder] = (),
        line_matches: Sequence[LineMatch] = (),
        discrepancies: Sequence[LineDiscrepancy] = (),
        expected_po_total: Decimal | None = None,
    ) -> BillReconciliationResult:
        reasons = [d.message for d in discrepancies]
        if not reasons and status == ReconciliationStatus.MATCHED:
            po_names = ", ".join(po.name for po in matched_pos)
            reasons = [f"All lines and totals match purchase order(s) {po_names} within tolerance."]
        return BillReconciliationResult(
            bill_id=bill.id,
            bill_ref=bill.ref,
            normalized_ref=norm_ref,
            partner_id=bill.partner_id,
            partner_name=bill.partner_name,
            status=status,
            matched_po_ids=[po.id for po in matched_pos],
            matched_po_names=[po.name for po in matched_pos],
            matched_po_line_ids=[m.po_line_id for m in line_matches],
            line_matches=list(line_matches),
            discrepancies=list(discrepancies),
            reasons=reasons,
            bill_amount_total=bill.amount_total,
            expected_po_total=expected_po_total,
        )
