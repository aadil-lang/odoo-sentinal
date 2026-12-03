"""Unit tests for configuration and CLI commands."""

from __future__ import annotations

import json
from decimal import Decimal
from unittest.mock import patch

from sentinel.cli import main
from sentinel.models.odoo import (
    OdooHealthStatus,
    OdooPurchaseOrder,
    OdooVendor,
    OdooVendorBill,
)


def test_cli_health_success(capsys) -> None:
    with patch("sentinel.cli.OdooRPCClient.from_settings") as mock_factory:
        mock_client = mock_factory.return_value
        mock_client.health_check.return_value = OdooHealthStatus(
            ok=True,
            url="http://localhost:8069",
            database="odoodb",
            server_version="18.0",
            protocol_version=1,
            authenticated=True,
            uid=2,
        )
        code = main(["health"])
    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    assert payload["uid"] == 2


def test_cli_health_failure(capsys) -> None:
    with patch("sentinel.cli.OdooRPCClient.from_settings") as mock_factory:
        mock_client = mock_factory.return_value
        mock_client.health_check.return_value = OdooHealthStatus(
            ok=False,
            url="http://localhost:8069",
            database="odoodb",
            authenticated=False,
            error="Connection refused",
        )
        code = main(["health"])
    assert code == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is False


def test_cli_run_once_success(capsys) -> None:
    with patch("sentinel.cli.OdooRPCClient.from_settings") as mock_factory:
        mock_client = mock_factory.return_value
        mock_client.health_check.return_value = OdooHealthStatus(
            ok=True,
            url="http://localhost:8069",
            database="odoodb",
            server_version="18.0",
            protocol_version=1,
            authenticated=True,
            uid=2,
        )
        mock_client.get_vendors.return_value = [
            OdooVendor(id=1, name="Acme", supplier_rank=1),
        ]
        mock_client.get_purchase_orders.return_value = [
            OdooPurchaseOrder(
                id=10,
                name="PO-SEED-001",
                state="purchase",
                amount_untaxed=Decimal("100.00"),
                amount_tax=Decimal("0.00"),
                amount_total=Decimal("100.00"),
            )
        ]
        mock_client.get_draft_vendor_bills.return_value = [
            OdooVendorBill(
                id=20,
                name="/",
                move_type="in_invoice",
                state="draft",
                ref="BILL-1",
                amount_untaxed=Decimal("100.00"),
                amount_tax=Decimal("0.00"),
                amount_total=Decimal("100.00"),
                amount_residual=Decimal("100.00"),
            )
        ]
        code = main(["run-once"])

    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["counts"] == {
        "vendors": 1,
        "purchase_orders": 1,
        "draft_vendor_bills": 1,
    }
    assert payload["draft_vendor_bills"][0]["amount_total"] == "100.00"
