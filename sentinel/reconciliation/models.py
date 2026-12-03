"""Pydantic v2 models and configurable rules for deterministic invoice reconciliation."""

from __future__ import annotations

from decimal import Decimal
from enum import StrEnum

from pydantic import BaseModel, ConfigDict, Field


class ReconciliationStatus(StrEnum):
    """Deterministic reconciliation classification for a draft vendor bill."""

    MATCHED = "MATCHED"
    PRICE_MISMATCH = "PRICE_MISMATCH"
    QUANTITY_MISMATCH = "QUANTITY_MISMATCH"
    UNMATCHED = "UNMATCHED"
    DUPLICATE = "DUPLICATE"
    REVIEW_REQUIRED = "REVIEW_REQUIRED"


class DiscrepancyType(StrEnum):
    """Structured discrepancy category recorded during reconciliation."""

    PRICE = "PRICE"
    QUANTITY = "QUANTITY"
    TOTAL = "TOTAL"
    CURRENCY = "CURRENCY"
    VENDOR = "VENDOR"
    UNLINKED_LINE = "UNLINKED_LINE"
    AMBIGUOUS_MATCH = "AMBIGUOUS_MATCH"
    MISSING_DATA = "MISSING_DATA"
    PO_STATE = "PO_STATE"


class ReconciliationConfig(BaseModel):
    """Explicit tolerances and matching rules for the deterministic engine."""

    model_config = ConfigDict(frozen=True)

    price_abs_tolerance: Decimal = Field(default=Decimal("0.00"), ge=Decimal("0"))
    price_pct_tolerance: Decimal = Field(default=Decimal("0.00"), ge=Decimal("0"))
    quantity_abs_tolerance: Decimal = Field(default=Decimal("0.00"), ge=Decimal("0"))
    total_abs_tolerance: Decimal = Field(default=Decimal("0.00"), ge=Decimal("0"))
    allow_product_fallback: bool = True
    require_currency_match: bool = True
    require_vendor_reference: bool = True


class LineDiscrepancy(BaseModel):
    """Structured discrepancy on a single bill line or bill header."""

    model_config = ConfigDict(frozen=True)

    discrepancy_type: DiscrepancyType
    bill_line_id: int | None = None
    po_line_id: int | None = None
    field_name: str | None = None
    expected: str | None = None
    actual: str | None = None
    difference: Decimal | None = None
    message: str


class LineMatch(BaseModel):
    """Traceable match between a vendor bill line and a purchase order line."""

    model_config = ConfigDict(frozen=True)

    bill_line_id: int
    po_id: int
    po_line_id: int
    match_method: str
    bill_quantity: Decimal
    po_quantity: Decimal
    bill_unit_price: Decimal
    po_unit_price: Decimal
    bill_subtotal: Decimal
    po_subtotal: Decimal


class BillReconciliationResult(BaseModel):
    """Structured, JSON-serializable reconciliation outcome for one vendor bill."""

    model_config = ConfigDict(frozen=True)

    bill_id: int
    bill_ref: str | None = None
    normalized_ref: str | None = None
    partner_id: int | None = None
    partner_name: str | None = None
    status: ReconciliationStatus
    matched_po_ids: list[int] = Field(default_factory=list)
    matched_po_names: list[str] = Field(default_factory=list)
    matched_po_line_ids: list[int] = Field(default_factory=list)
    duplicate_of_bill_ids: list[int] = Field(default_factory=list)
    line_matches: list[LineMatch] = Field(default_factory=list)
    discrepancies: list[LineDiscrepancy] = Field(default_factory=list)
    reasons: list[str] = Field(default_factory=list)
    bill_amount_total: Decimal
    expected_po_total: Decimal | None = None


class ReconciliationReport(BaseModel):
    """Aggregate deterministic report for a batch of draft vendor bills."""

    model_config = ConfigDict(frozen=True)

    total_bills: int
    counts_by_status: dict[str, int] = Field(default_factory=dict)
    results: list[BillReconciliationResult] = Field(default_factory=list)
