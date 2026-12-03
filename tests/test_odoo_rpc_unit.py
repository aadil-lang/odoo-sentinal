"""Unit tests for the read-only Odoo XML-RPC client and Pydantic normalization."""

from __future__ import annotations

import xmlrpc.client
from decimal import Decimal
from typing import Any

import pytest
from pydantic import ValidationError
from sentinel.exceptions import (
    OdooAuthenticationError,
    OdooConnectionError,
    OdooNotFoundError,
    OdooReadOnlyViolationError,
    OdooRPCError,
)
from sentinel.integrations.odoo_rpc import OdooRPCClient
from sentinel.models.odoo import OdooVendorBill, to_decimal


class FakeCommonProxy:
    def __init__(
        self,
        *,
        uid: Any = 2,
        version_payload: Any = None,
        raise_on_version: Exception | None = None,
        raise_on_auth: Exception | None = None,
    ) -> None:
        self._uid = uid
        self._version_payload = version_payload or {
            "server_version": "18.0",
            "protocol_version": 1,
        }
        self._raise_on_version = raise_on_version
        self._raise_on_auth = raise_on_auth
        self.auth_calls: list[tuple[str, str, str, dict[str, Any]]] = []

    def version(self) -> Any:
        if self._raise_on_version is not None:
            raise self._raise_on_version
        return self._version_payload

    def authenticate(self, db: str, username: str, password: str, env: dict[str, Any]) -> Any:
        self.auth_calls.append((db, username, password, env))
        if self._raise_on_auth is not None:
            raise self._raise_on_auth
        return self._uid


class FakeObjectProxy:
    def __init__(self) -> None:
        self.calls: list[tuple[str, int, str, str, str, list[Any], dict[str, Any]]] = []
        self.responses: dict[tuple[str, str], Any] = {}
        self.side_effect: Exception | None = None

    def execute_kw(
        self,
        db: str,
        uid: int,
        password: str,
        model: str,
        method: str,
        args: list[Any],
        kwargs: dict[str, Any],
    ) -> Any:
        self.calls.append((db, uid, password, model, method, args, kwargs))
        if self.side_effect is not None:
            raise self.side_effect
        key = (model, method)
        response = self.responses.get(key, [])
        if callable(response):
            return response(args, kwargs)
        return response


def _make_client(
    common: FakeCommonProxy | None = None,
    obj: FakeObjectProxy | None = None,
) -> tuple[OdooRPCClient, FakeCommonProxy, FakeObjectProxy]:
    common_proxy = common or FakeCommonProxy()
    object_proxy = obj or FakeObjectProxy()
    client = OdooRPCClient(
        url="http://localhost:8069",
        db="odoodb",
        username="admin",
        password="secret",
        common_proxy=common_proxy,
        object_proxy=object_proxy,
    )
    return client, common_proxy, object_proxy


def test_to_decimal_avoids_float_precision_artifacts() -> None:
    assert to_decimal(19.99) == Decimal("19.99")
    assert to_decimal("1234.56") == Decimal("1234.56")
    assert to_decimal(100) == Decimal("100")
    assert to_decimal(False, default=Decimal("0")) == Decimal("0")
    with pytest.raises(ValueError):
        to_decimal(True)


def test_authentication_success_and_caching() -> None:
    client, common, _ = _make_client(FakeCommonProxy(uid=7))
    assert client.authenticate() == 7
    assert client.authenticate() == 7
    assert len(common.auth_calls) == 1
    assert client.authenticate(force=True) == 7
    assert len(common.auth_calls) == 2


def test_authentication_failure_raises() -> None:
    client, _, _ = _make_client(FakeCommonProxy(uid=False))
    with pytest.raises(OdooAuthenticationError):
        client.authenticate()


def test_connection_error_on_version() -> None:
    client, _, _ = _make_client(FakeCommonProxy(raise_on_version=OSError("connection refused")))
    with pytest.raises(OdooConnectionError):
        client.server_version()

    health = client.health_check()
    assert health.ok is False
    assert health.authenticated is False
    assert "connection refused" in (health.error or "")


def test_health_check_success() -> None:
    client, _, _ = _make_client(FakeCommonProxy(uid=2))
    health = client.health_check()
    assert health.ok is True
    assert health.authenticated is True
    assert health.uid == 2
    assert health.server_version == "18.0"


def test_health_check_auth_failure_reports_unhealthy() -> None:
    client, _, _ = _make_client(FakeCommonProxy(uid=False))
    health = client.health_check()
    assert health.ok is False
    assert health.authenticated is False
    assert health.server_version == "18.0"
    assert health.error is not None


def test_read_only_enforcement_blocks_write_methods() -> None:
    client, _, _ = _make_client()
    for forbidden in ("create", "write", "unlink", "action_post"):
        with pytest.raises(OdooReadOnlyViolationError):
            client._execute_kw("account.move", forbidden, [[{}]])


def test_get_draft_vendor_bills_enforces_domain_and_normalizes_decimal() -> None:
    client, _, obj = _make_client()
    obj.responses[("account.move", "search_read")] = [
        {
            "id": 101,
            "name": False,
            "move_type": "in_invoice",
            "state": "draft",
            "ref": "INV-1001",
            "invoice_origin": "P00001",
            "partner_id": [10, "Acme Supplies"],
            "invoice_date": "2026-12-01",
            "invoice_date_due": False,
            "currency_id": [1, "USD"],
            "amount_untaxed": 199.95,
            "amount_tax": 0.0,
            "amount_total": 199.95,
            "amount_residual": 199.95,
            "invoice_line_ids": [501],
        }
    ]
    obj.responses[("account.move.line", "read")] = [
        {
            "id": 501,
            "move_id": [101, "/"],
            "product_id": [20, "Widget A"],
            "name": "Widget A",
            "quantity": 5.0,
            "price_unit": 39.99,
            "discount": 0.0,
            "price_subtotal": 199.95,
            "price_total": 199.95,
            "purchase_line_id": [301, "P00001: Widget A"],
            "currency_id": [1, "USD"],
        }
    ]

    bills = client.get_draft_vendor_bills()
    assert len(bills) == 1
    bill = bills[0]
    assert isinstance(bill, OdooVendorBill)
    assert bill.move_type == "in_invoice"
    assert bill.state == "draft"
    assert bill.name is None
    assert bill.ref == "INV-1001"
    assert bill.invoice_date_due is None
    assert isinstance(bill.amount_total, Decimal)
    assert bill.amount_total == Decimal("199.95")
    assert len(bill.lines) == 1
    assert bill.lines[0].price_unit == Decimal("39.99")
    assert bill.lines[0].purchase_line_id == 301

    search_call = obj.calls[0]
    assert search_call[3] == "account.move"
    assert search_call[4] == "search_read"
    domain = search_call[5][0]
    assert ("move_type", "=", "in_invoice") in domain
    assert ("state", "=", "draft") in domain


def test_pydantic_rejects_non_draft_or_customer_invoice() -> None:
    with pytest.raises(ValidationError):
        OdooVendorBill.from_odoo(
            {
                "id": 1,
                "name": "INV/2026/0001",
                "move_type": "out_invoice",
                "state": "draft",
                "amount_untaxed": 10.0,
                "amount_tax": 0.0,
                "amount_total": 10.0,
                "amount_residual": 10.0,
            }
        )
    with pytest.raises(ValidationError):
        OdooVendorBill.from_odoo(
            {
                "id": 2,
                "name": "BILL/2026/0001",
                "move_type": "in_invoice",
                "state": "posted",
                "amount_untaxed": 10.0,
                "amount_tax": 0.0,
                "amount_total": 10.0,
                "amount_residual": 10.0,
            }
        )


def test_missing_record_raises_not_found() -> None:
    client, _, obj = _make_client()
    obj.responses[("res.partner", "search_read")] = []
    obj.responses[("purchase.order", "search_read")] = []
    obj.responses[("account.move", "search_read")] = []

    with pytest.raises(OdooNotFoundError):
        client.get_vendor(9999)
    with pytest.raises(OdooNotFoundError):
        client.get_purchase_order(9999)
    with pytest.raises(OdooNotFoundError):
        client.get_purchase_order_by_name("P99999")
    with pytest.raises(OdooNotFoundError):
        client.get_draft_vendor_bill(9999)


def test_rpc_fault_and_connection_errors_wrapped() -> None:
    client, _, obj = _make_client()
    obj.side_effect = xmlrpc.client.Fault(1, "Invalid field xyz")
    with pytest.raises(OdooRPCError):
        client.get_vendors()

    obj.side_effect = xmlrpc.client.Fault(2, "Access Denied")
    with pytest.raises(OdooAuthenticationError):
        client.get_vendors()

    obj.side_effect = TimeoutError("timed out")
    with pytest.raises(OdooConnectionError):
        client.get_vendors()
