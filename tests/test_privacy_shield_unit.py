"""Unit tests for the deterministic-first in-memory Privacy Shield."""

from __future__ import annotations

import json
import logging
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path

import pytest
from langgraph.checkpoint.memory import InMemorySaver
from sentinel.models.odoo import (
    OdooPurchaseOrder,
    OdooPurchaseOrderLine,
    OdooVendor,
    OdooVendorBill,
    OdooVendorBillLine,
)
from sentinel.privacy import (
    PrivacyDetectionError,
    PrivacyShield,
    PrivacyShieldError,
    PrivacyVerificationError,
    SensitiveCategory,
    detect_sensitive_spans,
    is_valid_iban,
)
from sentinel.reconciliation import ReconciliationEngine
from sentinel.state import StateRepository
from sentinel.workflow import InvoiceMonitoringWorkflow


def _sample_vendor() -> OdooVendor:
    return OdooVendor(
        id=7,
        name="Acme Industrial Supplies",
        email="billing@acme-industrial.example",
        phone="+1-555-0101",
        vat="US100000001",
        ref="SEED-VEND-001",
        supplier_rank=1,
        active=True,
    )


def _sample_po() -> OdooPurchaseOrder:
    return OdooPurchaseOrder(
        id=1,
        name="PO-SEED-001",
        partner_id=7,
        partner_name="Acme Industrial Supplies",
        partner_ref="ACME-PO-101",
        state="purchase",
        invoice_status="to invoice",
        currency_id=1,
        currency_name="USD",
        amount_untaxed=Decimal("500.00"),
        amount_tax=Decimal("0.00"),
        amount_total=Decimal("500.00"),
        lines=[
            OdooPurchaseOrderLine(
                id=10,
                order_id=1,
                product_id=1,
                product_name="Bearing Pack",
                name="Bearing Pack",
                product_qty=Decimal("10"),
                qty_received=Decimal("0"),
                qty_invoiced=Decimal("0"),
                price_unit=Decimal("50.00"),
                price_subtotal=Decimal("500.00"),
                price_total=Decimal("500.00"),
                currency_id=1,
                currency_name="USD",
            )
        ],
    )


def _sample_bill() -> OdooVendorBill:
    return OdooVendorBill(
        id=1,
        name=None,
        move_type="in_invoice",
        state="draft",
        ref="BILL-ACME-1001",
        invoice_origin="PO-SEED-001",
        partner_id=7,
        partner_name="Acme Industrial Supplies",
        invoice_date=date(2026, 12, 1),
        invoice_date_due=date(2026, 12, 3),
        write_date=datetime(2026, 12, 3, 10, 27, 27, tzinfo=UTC),
        currency_id=1,
        currency_name="USD",
        amount_untaxed=Decimal("600.00"),
        amount_tax=Decimal("0.00"),
        amount_total=Decimal("600.00"),
        amount_residual=Decimal("600.00"),
        lines=[
            OdooVendorBillLine(
                id=101,
                move_id=1,
                product_id=1,
                product_name="Bearing Pack",
                name=(
                    "Billed by Acme Industrial Supplies; contact billing@acme-industrial.example "
                    "or +1-555-0101; IBAN DE89 3704 0044 0532 0130 00"
                ),
                quantity=Decimal("10"),
                price_unit=Decimal("60.00"),
                discount=Decimal("0"),
                price_subtotal=Decimal("600.00"),
                price_total=Decimal("600.00"),
                purchase_line_id=10,
                currency_id=1,
                currency_name="USD",
            )
        ],
    )


def test_known_vendor_pii_and_financial_preservation() -> None:
    vendor = _sample_vendor()
    po = _sample_po()
    bill = _sample_bill()
    recon = ReconciliationEngine().reconcile_bill(bill, [po])

    shield = PrivacyShield()
    with shield.open_session(vendors=[vendor]) as session:
        bundle = session.sanitize_invoice_context(
            bill,
            vendor=vendor,
            purchase_orders=[po],
            reconciliation=recon,
        )
        assert bundle.report.verified is True
        assert bundle.report.token_count >= 4

        serialized = json.dumps(bundle.payload)
        assert "Acme Industrial Supplies" not in serialized
        assert "billing@acme-industrial.example" not in serialized
        assert "+1-555-0101" not in serialized
        assert "US100000001" not in serialized
        assert "DE89 3704 0044 0532 0130 00" not in serialized

        # Financial values, quantities, currency, dates, and status remain intact
        assert bundle.payload["bill"]["amount_total"] == "600.00"
        assert bundle.payload["bill"]["currency_name"] == "USD"
        assert bundle.payload["bill"]["invoice_date"] == "2026-12-01"
        assert bundle.payload["bill"]["lines"][0]["quantity"] == "10"
        assert bundle.payload["bill"]["lines"][0]["price_unit"] == "60.00"
        assert bundle.payload["reconciliation"]["status"] == "PRICE_MISMATCH"
        assert bundle.payload["reconciliation"]["discrepancies"][0]["difference"] == "10.00"

        # Consistent token reuse across bill, vendor, PO, and reconciliation
        bill_partner_token = bundle.payload["bill"]["partner_name"]
        vendor_name_token = bundle.payload["vendor"]["name"]
        po_partner_token = bundle.payload["purchase_orders"][0]["partner_name"]
        recon_partner_token = bundle.payload["reconciliation"]["partner_name"]
        assert bill_partner_token == vendor_name_token == po_partner_token == recon_partner_token
        assert bill_partner_token in bundle.payload["bill"]["lines"][0]["name"]

        # Report and repr must never contain raw PII
        assert "Acme Industrial Supplies" not in repr(session)
        assert "Acme Industrial Supplies" not in bundle.report.model_dump_json()


def test_iban_bank_tax_email_phone_detection_and_repeated_values() -> None:
    assert is_valid_iban("DE89 3704 0044 0532 0130 00") is True
    assert is_valid_iban("DE89370400440532013000") is True
    assert is_valid_iban("DE00370400440532013000") is False

    shield = PrivacyShield(
        extra_values=[(SensitiveCategory.CUSTOM_SECRET, "INTERNAL-PROJECT-OMEGA")]
    )
    text = (
        "Email ap@vendor.io or AP@VENDOR.IO. Call (415) 555-0199. "
        "IBAN: DE89 3704 0044 0532 0130 00 (alt DE89370400440532013000). "
        "Account No: 9876543210; Routing: 021000021; EIN 12-3456789; "
        "VAT: DE123456789; Ref: INTERNAL-PROJECT-OMEGA."
    )
    with shield.open_session() as session:
        sanitized = session.sanitize_text(text)
        assert "ap@vendor.io" not in sanitized.lower()
        assert "555-0199" not in sanitized
        assert "DE89" not in sanitized
        assert "9876543210" not in sanitized
        assert "021000021" not in sanitized
        assert "12-3456789" not in sanitized
        assert "DE123456789" not in sanitized
        assert "INTERNAL-PROJECT-OMEGA" not in sanitized

        # Repeated emails & IBANs collapse to identical tokens
        assert sanitized.count("<EMAIL_1>") == 2
        assert sanitized.count("<IBAN_1>") == 2


def test_overlapping_values_prefer_longest_match() -> None:
    shield = PrivacyShield(
        extra_values=[
            (SensitiveCategory.VENDOR_NAME, "Acme Industrial"),
            (SensitiveCategory.VENDOR_NAME, "Acme Industrial Supplies LLC"),
        ]
    )
    with shield.open_session() as session:
        sanitized = session.sanitize_text(
            "Pay Acme Industrial Supplies LLC (subsidiary of Acme Industrial)."
        )
        assert "Acme Industrial" not in sanitized
        assert sanitized == "Pay <VENDOR_NAME_1> (subsidiary of <VENDOR_NAME_2>)."
        restored = session.restore_text(sanitized)
        assert restored == "Pay Acme Industrial Supplies LLC (subsidiary of Acme Industrial)."


def test_token_restoration_and_session_scope_discarding() -> None:
    vendor = _sample_vendor()
    shield = PrivacyShield()
    with shield.open_session(vendors=[vendor]) as session:
        sanitized = session.sanitize_payload(
            {
                "summary": (
                    "Acme Industrial Supplies sent invoice via "
                    "billing@acme-industrial.example"
                ),
                "amount_total": "500.00",
            }
        )
        assert "Acme Industrial Supplies" not in sanitized["summary"]
        restored = session.restore_payload(sanitized)
        assert (
            restored["summary"]
            == "Acme Industrial Supplies sent invoice via billing@acme-industrial.example"
        )
        assert restored["amount_total"] == "500.00"
        assert session.is_closed is False

    # After context exits, token mappings are discarded and session fails closed
    assert session.is_closed is True
    assert session.token_count == 0
    with pytest.raises(PrivacyShieldError):
        session.restore_text("<VENDOR_NAME_1>")
    with pytest.raises(PrivacyShieldError):
        session.sanitize_text("test")


def test_false_positive_resistance_for_dates_amounts_and_references() -> None:
    safe_text = (
        "PO-SEED-001 billed on 2026-12-03 (due 2026-12-31) for 10.00 units at "
        "$1234.56 USD. Reference BILL-ACME-1001, SKU SEED-PROD-004, ZZ99 0000 0000 0000."
    )
    assert detect_sensitive_spans(safe_text) == []

    with PrivacyShield().open_session() as session:
        out = session.sanitize_text(safe_text)
        assert out == safe_text
        assert session.token_count == 0


def test_post_sanitization_verification_fails_closed() -> None:
    vendor = _sample_vendor()
    with PrivacyShield().open_session(vendors=[vendor]) as session:
        # Raw vendor name leaked inside a preserved key fails verification
        with pytest.raises(PrivacyVerificationError):
            session.verify_sanitized({"status": "Acme Industrial Supplies"})

        # Unmasked email left in sanitized payload fails verification
        with pytest.raises(PrivacyVerificationError):
            session.verify_sanitized({"notes": "Reply to leaks@example.com"})

        # Non-serializable object fails detection/verification closed
        with pytest.raises(PrivacyDetectionError):
            session.sanitize_payload({"bad": object()})


def test_token_collision_in_untrusted_input_cannot_restore_secret() -> None:
    with PrivacyShield().open_session() as session:
        sanitized = session.sanitize_text("Untrusted literal <EMAIL_1> and real@example.com")
        assert "<EMAIL_2>" in sanitized
        assert "real@example.com" not in sanitized
        restored = session.restore_text(sanitized)
        assert restored == "Untrusted literal <EMAIL_1> and real@example.com"


def test_token_mappings_never_enter_persisted_state_checkpoints_or_logs(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    vendor = _sample_vendor()
    bill = _sample_bill()
    po = _sample_po()

    class _OdooStub:
        def get_draft_vendor_bills(self, **_: object) -> list[OdooVendorBill]:
            return [bill]

        def get_purchase_orders(self) -> list[OdooPurchaseOrder]:
            return [po]

    db_path = tmp_path / "privacy_state_check.db"
    repo = StateRepository(db_path)
    saver = InMemorySaver()
    wf = InvoiceMonitoringWorkflow(
        odoo_client=_OdooStub(),  # type: ignore[arg-type]
        reconciliation_engine=ReconciliationEngine(),
        state_repo=repo,
        checkpointer=saver,
    )
    summary = wf.run(run_id="run-privacy-check")

    with PrivacyShield().open_session(vendors=[vendor]) as session:
        bundle = session.sanitize_invoice_context(
            bill,
            vendor=vendor,
            purchase_orders=[po],
            reconciliation=summary.results[0],
        )
        assert bundle.report.verified is True

    # Neither SQLite state tables, LangGraph checkpoints, nor logs contain token artifacts
    events_json = json.dumps([e.model_dump(mode="json") for e in repo.list_workflow_events()])
    cp_state = wf.graph.get_state({"configurable": {"thread_id": "run-privacy-check"}})
    cp_json = json.dumps(cp_state.values)
    assert "<VENDOR_NAME_" not in events_json
    assert "<EMAIL_" not in events_json
    assert "<VENDOR_NAME_" not in cp_json
    assert "billing@acme-industrial.example" not in cp_json
    assert "DE89 3704 0044 0532 0130 00" not in caplog.text
