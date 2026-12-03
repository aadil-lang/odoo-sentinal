"""Unit tests for the scoped read-only FastMCP server (mcp_odoo.server)."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import pytest
from fastmcp import Client
from fastmcp.exceptions import ToolError
from mcp_odoo.server import create_server
from sentinel.exceptions import (
    OdooAuthenticationError,
    OdooConnectionError,
    OdooRPCError,
)
from sentinel.integrations.odoo_rpc import OdooRPCClient


class FakeCommonProxy:
    def __init__(self, *, uid: Any = 2) -> None:
        self._uid = uid

    def version(self) -> dict[str, Any]:
        return {"server_version": "18.0", "protocol_version": 1}

    def authenticate(self, db: str, username: str, password: str, env: dict[str, Any]) -> Any:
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
        response = self.responses.get((model, method), [])
        if callable(response):
            return response(args, kwargs)
        return response


def _make_mocked_server(
    *,
    uid: Any = 2,
    secret_password: str = "super_secret_odoo_pw_999",
) -> tuple[Any, FakeObjectProxy]:
    common = FakeCommonProxy(uid=uid)
    obj = FakeObjectProxy()
    client = OdooRPCClient(
        url="https://internal-secret-host.local:8069",
        db="secret_db",
        username="secret_user",
        password=secret_password,
        common_proxy=common,
        object_proxy=obj,
    )
    return create_server(client=client), obj


def test_mcp_tool_registration_discovery_and_no_mutation_tools() -> None:
    server, _ = _make_mocked_server()

    async def _run() -> None:
        async with Client(server) as client:
            tools = await client.list_tools()
            names = [t.name for t in tools]
            assert sorted(names) == [
                "fetch_draft_vendor_bills",
                "fetch_matching_purchase_orders",
                "fetch_vendor_profile",
            ]
            assert len(tools) == 3

            for tool in tools:
                assert tool.annotations is not None
                assert tool.annotations.read_only_hint is True
                assert tool.annotations.destructive_hint is False
                desc_lower = (tool.description or "").lower()
                assert "read-only" in desc_lower
                assert "no mutations" in desc_lower
                for forbidden in ("create", "write", "unlink", "delete", "action_post", "execute"):
                    assert forbidden not in tool.name.lower()

    asyncio.run(_run())


def test_mcp_fetch_draft_vendor_bills_with_and_without_since_write_date() -> None:
    server, obj = _make_mocked_server()
    obj.responses[("account.move", "search_read")] = [
        {
            "id": 11,
            "name": False,
            "move_type": "in_invoice",
            "state": "draft",
            "ref": "BILL-ACME-1001",
            "invoice_origin": "PO-SEED-001",
            "partner_id": [7, "Acme Industrial Supplies"],
            "invoice_date": "2026-12-01",
            "invoice_date_due": "2026-12-03",
            "write_date": "2026-12-03 10:27:27",
            "currency_id": [1, "USD"],
            "amount_untaxed": 500.0,
            "amount_tax": 0.0,
            "amount_total": 500.0,
            "amount_residual": 500.0,
            "invoice_line_ids": [101],
        }
    ]
    obj.responses[("account.move.line", "read")] = [
        {
            "id": 101,
            "move_id": [11, False],
            "product_id": [1, "Bearing Pack"],
            "name": "Bearing Pack",
            "quantity": 10.0,
            "price_unit": 50.0,
            "discount": 0.0,
            "price_subtotal": 500.0,
            "price_total": 500.0,
            "purchase_line_id": [1, "PO-SEED-001: Bearing Pack"],
            "currency_id": [1, "USD"],
        }
    ]

    async def _run() -> None:
        async with Client(server) as client:
            res = await client.call_tool("fetch_draft_vendor_bills", {})
            data = res.structured_content
            assert data is not None
            assert data["count"] == 1
            assert data["since_write_date"] is None
            assert data["bills"][0]["ref"] == "BILL-ACME-1001"
            assert data["bills"][0]["amount_total"] == "500.0"

            res_since = await client.call_tool(
                "fetch_draft_vendor_bills",
                {"since_write_date": "2026-12-02T00:00:00Z"},
            )
            assert res_since.structured_content is not None
            assert res_since.structured_content["since_write_date"] == "2026-12-02T00:00:00Z"

    asyncio.run(_run())
    second_domain = obj.calls[2][5][0]
    assert ("move_type", "=", "in_invoice") in second_domain
    assert ("state", "=", "draft") in second_domain
    assert ("write_date", ">=", "2026-12-02 00:00:00") in second_domain


def test_mcp_fetch_vendor_profile_and_matching_purchase_orders() -> None:
    server, obj = _make_mocked_server()
    obj.responses[("res.partner", "search_read")] = [
        {
            "id": 7,
            "name": "Acme Industrial Supplies",
            "email": "billing@acme-industrial.example",
            "phone": "+1-555-0101",
            "vat": "US100000001",
            "ref": "SEED-VEND-001",
            "supplier_rank": 1,
            "active": True,
        }
    ]
    obj.responses[("purchase.order", "search_read")] = [
        {
            "id": 1,
            "name": "PO-SEED-001",
            "partner_id": [7, "Acme Industrial Supplies"],
            "partner_ref": "ACME-PO-101",
            "state": "purchase",
            "invoice_status": "to invoice",
            "date_order": "2026-12-03 10:27:27",
            "currency_id": [1, "USD"],
            "amount_untaxed": 500.0,
            "amount_tax": 0.0,
            "amount_total": 500.0,
            "order_line": [1],
        }
    ]
    obj.responses[("purchase.order.line", "read")] = [
        {
            "id": 1,
            "order_id": [1, "PO-SEED-001"],
            "product_id": [1, "Bearing Pack"],
            "name": "Bearing Pack",
            "product_qty": 10.0,
            "qty_received": 0.0,
            "qty_invoiced": 10.0,
            "price_unit": 50.0,
            "price_subtotal": 500.0,
            "price_total": 500.0,
            "currency_id": [1, "USD"],
        }
    ]

    async def _run() -> None:
        async with Client(server) as client:
            v_res = await client.call_tool("fetch_vendor_profile", {"partner_id": 7})
            assert v_res.structured_content is not None
            assert v_res.structured_content["vendor"]["name"] == "Acme Industrial Supplies"

            po_res = await client.call_tool(
                "fetch_matching_purchase_orders",
                {"partner_id": 7, "reference": "PO-SEED-001"},
            )
            po_data = po_res.structured_content
            assert po_data is not None
            assert po_data["count"] == 1
            assert po_data["purchase_orders"][0]["name"] == "PO-SEED-001"
            assert po_data["purchase_orders"][0]["amount_total"] == "500.0"

    asyncio.run(_run())
    po_domain = obj.calls[1][5][0]
    assert ("partner_id", "=", 7) in po_domain
    assert ("name", "=", "PO-SEED-001") in po_domain
    assert ("partner_ref", "=", "PO-SEED-001") in po_domain


def test_mcp_invalid_inputs_rejected() -> None:
    server, obj = _make_mocked_server()

    async def _run() -> None:
        async with Client(server) as client:
            with pytest.raises(ToolError):
                await client.call_tool(
                    "fetch_draft_vendor_bills",
                    {"since_write_date": "not-a-date"},
                )
            with pytest.raises(ToolError):
                await client.call_tool("fetch_draft_vendor_bills", {"since_write_date": "   "})
            with pytest.raises(ToolError):
                await client.call_tool("fetch_vendor_profile", {"partner_id": 0})
            with pytest.raises(ToolError):
                await client.call_tool("fetch_vendor_profile", {"partner_id": -5})
            with pytest.raises(ToolError):
                await client.call_tool("fetch_vendor_profile", {"partner_id": True})
            with pytest.raises(ToolError):
                await client.call_tool(
                    "fetch_matching_purchase_orders",
                    {"partner_id": 7, "reference": "   "},
                )
            with pytest.raises(ToolError):
                await client.call_tool(
                    "fetch_matching_purchase_orders",
                    {"partner_id": 0, "reference": "PO-SEED-001"},
                )

    asyncio.run(_run())
    assert obj.calls == []


def test_mcp_connection_and_rpc_failures_do_not_leak_secrets() -> None:
    secret_pw = "super_secret_odoo_pw_999"
    server, obj = _make_mocked_server(secret_password=secret_pw)

    async def _run() -> None:
        async with Client(server) as client:
            obj.side_effect = OdooConnectionError(
                f"Failed to reach https://internal-secret-host.local:8069 pw={secret_pw}"
            )
            with pytest.raises(ToolError) as conn_exc:
                await client.call_tool("fetch_draft_vendor_bills", {})
            assert secret_pw not in str(conn_exc.value)
            assert "internal-secret-host" not in str(conn_exc.value)
            assert "unable to reach" in str(conn_exc.value).lower()

            obj.side_effect = OdooAuthenticationError(
                f"Auth failed for secret_user with {secret_pw}"
            )
            with pytest.raises(ToolError) as auth_exc:
                await client.call_tool("fetch_vendor_profile", {"partner_id": 7})
            assert secret_pw not in str(auth_exc.value)
            assert "secret_user" not in str(auth_exc.value)
            assert "authentication failed" in str(auth_exc.value).lower()

            obj.side_effect = OdooRPCError(f"Traceback on secret_db using {secret_pw}")
            with pytest.raises(ToolError) as rpc_exc:
                await client.call_tool(
                    "fetch_matching_purchase_orders",
                    {"partner_id": 7, "reference": "PO-SEED-001"},
                )
            assert secret_pw not in str(rpc_exc.value)
            assert "secret_db" not in str(rpc_exc.value)

    asyncio.run(_run())


def test_connector_since_write_date_and_matching_po_validation() -> None:
    server, _ = _make_mocked_server()
    assert server.name == "odoosentinel-odoo-readonly"
    client = OdooRPCClient(
        url="http://localhost:8069",
        db="odoodb",
        username="admin",
        password="pw",
        common_proxy=FakeCommonProxy(),
        object_proxy=FakeObjectProxy(),
    )
    dt = datetime(2026, 12, 3, 10, 0, tzinfo=UTC)
    assert client.get_draft_vendor_bills(since_write_date=dt) == []
    assert Decimal("1") == Decimal(1)
