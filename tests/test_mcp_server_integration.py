"""Docker-backed integration tests for the scoped FastMCP server."""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

import pytest
from fastmcp import Client
from fastmcp.client.transports import StdioTransport
from fastmcp.exceptions import ToolError
from mcp_odoo.server import create_server
from sentinel.config import get_odoo_settings
from sentinel.integrations.odoo_rpc import OdooRPCClient

pytestmark = pytest.mark.integration


def test_mcp_integration_discovery_and_read_tools_match_connector() -> None:
    settings = get_odoo_settings()
    rpc_client = OdooRPCClient.from_settings(settings)
    server = create_server()

    expected_bills = [b.model_dump(mode="json") for b in rpc_client.get_draft_vendor_bills()]
    expected_vendors = rpc_client.get_vendors()
    acme = next(v for v in expected_vendors if v.ref == "SEED-VEND-001")
    expected_pos = [
        po.model_dump(mode="json")
        for po in rpc_client.get_matching_purchase_orders(acme.id, "PO-SEED-001")
    ]

    async def _run() -> None:
        async with Client(server) as client:
            tools = await client.list_tools()
            assert sorted(t.name for t in tools) == [
                "fetch_draft_vendor_bills",
                "fetch_matching_purchase_orders",
                "fetch_vendor_profile",
            ]

            bills_res = await client.call_tool("fetch_draft_vendor_bills", {})
            bills_data = bills_res.structured_content
            assert bills_data is not None
            assert bills_data["count"] == 5
            assert bills_data["bills"] == expected_bills

            # Verify since_write_date far in the future filters out existing bills
            future_res = await client.call_tool(
                "fetch_draft_vendor_bills",
                {"since_write_date": "2099-01-01T00:00:00Z"},
            )
            assert future_res.structured_content is not None
            assert future_res.structured_content["count"] == 0

            vendor_res = await client.call_tool("fetch_vendor_profile", {"partner_id": acme.id})
            assert vendor_res.structured_content is not None
            assert vendor_res.structured_content["vendor"] == acme.model_dump(mode="json")

            po_res = await client.call_tool(
                "fetch_matching_purchase_orders",
                {"partner_id": acme.id, "reference": "PO-SEED-001"},
            )
            assert po_res.structured_content is not None
            assert po_res.structured_content["count"] == 1
            assert po_res.structured_content["purchase_orders"] == expected_pos

            # Also match by vendor partner_ref
            po_by_ref = await client.call_tool(
                "fetch_matching_purchase_orders",
                {"partner_id": acme.id, "reference": "ACME-PO-101"},
            )
            assert po_by_ref.structured_content is not None
            assert po_by_ref.structured_content["purchase_orders"] == expected_pos

            # Missing vendor returns sanitized ToolError
            with pytest.raises(ToolError) as missing_exc:
                await client.call_tool("fetch_vendor_profile", {"partner_id": 999_999_999})
            assert "not found" in str(missing_exc.value).lower()

    asyncio.run(_run())


def test_mcp_integration_connection_failure_sanitized(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ODOO_URL", "http://127.0.0.1:59999")
    monkeypatch.setenv("ODOO_PASSWORD", "do_not_leak_this_secret")
    monkeypatch.setenv("ODOO_TIMEOUT_SECONDS", "2")
    server = create_server()

    async def _run() -> None:
        async with Client(server) as client:
            with pytest.raises(ToolError) as exc_info:
                await client.call_tool("fetch_draft_vendor_bills", {})
            msg = str(exc_info.value)
            assert "do_not_leak_this_secret" not in msg
            assert "59999" not in msg
            assert "unable to reach" in msg.lower()

    asyncio.run(_run())


def test_mcp_integration_stdio_server_startup_and_invocation() -> None:
    project_root = str(Path(__file__).resolve().parent.parent)
    transport = StdioTransport(
        command=sys.executable,
        args=["-m", "mcp_odoo.server"],
        cwd=project_root,
    )

    async def _run() -> None:
        async with Client(transport) as client:
            tools = await client.list_tools()
            assert sorted(t.name for t in tools) == [
                "fetch_draft_vendor_bills",
                "fetch_matching_purchase_orders",
                "fetch_vendor_profile",
            ]
            res = await client.call_tool("fetch_draft_vendor_bills", {})
            assert res.structured_content is not None
            assert res.structured_content["count"] == 5

    asyncio.run(_run())
