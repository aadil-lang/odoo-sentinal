"""Read-only FastMCP server exposing narrowly scoped OdooSentinel tools."""

from __future__ import annotations

from datetime import date, datetime
from typing import Any, NoReturn

from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from mcp.types import ToolAnnotations
from sentinel.config import get_odoo_settings
from sentinel.exceptions import (
    OdooAuthenticationError,
    OdooConnectionError,
    OdooNotFoundError,
    OdooReadOnlyViolationError,
    OdooRPCError,
    OdooSentinelError,
)
from sentinel.integrations.odoo_rpc import OdooRPCClient

READ_ONLY_ANNOTATIONS = ToolAnnotations(
    read_only_hint=True,
    destructive_hint=False,
    idempotent_hint=True,
    open_world_hint=False,
)

SERVER_INSTRUCTIONS = (
    "Strictly read-only MCP server for OdooSentinel. "
    "Permitted scope is limited exclusively to three operations: "
    "(1) fetch_draft_vendor_bills for account.move records with move_type='in_invoice' "
    "and state='draft', "
    "(2) fetch_vendor_profile for a single res.partner vendor by positive partner_id, and "
    "(3) fetch_matching_purchase_orders for purchase.order records matching a vendor partner_id "
    "and PO or vendor reference. "
    "Generic model queries, arbitrary RPC calls, and any write/create/update/delete/post "
    "operations are strictly prohibited."
)


def _validate_positive_int(value: Any, field_name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ToolError(f"Invalid {field_name}: must be a positive integer.")
    return value


def _validate_reference(value: Any) -> str:
    if not isinstance(value, str):
        raise ToolError("Invalid reference: must be a non-empty string.")
    cleaned = value.strip()
    if not cleaned or len(cleaned) > 128:
        raise ToolError("Invalid reference: must be between 1 and 128 non-whitespace characters.")
    return cleaned


def _validate_since_write_date(value: Any) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ToolError(
            "Invalid since_write_date: expected an ISO-8601 date or datetime string."
        )
    cleaned = value.strip()
    if not cleaned:
        raise ToolError("Invalid since_write_date: must not be empty or whitespace.")
    try:
        if len(cleaned) == 10 and "T" not in cleaned and " " not in cleaned:
            date.fromisoformat(cleaned)
        else:
            datetime.fromisoformat(cleaned)
    except ValueError as exc:
        raise ToolError(
            "Invalid since_write_date: expected ISO-8601 format "
            "(e.g. '2026-12-01' or '2026-12-01T10:00:00Z')."
        ) from exc
    return cleaned


def _raise_sanitized_odoo_error(exc: Exception) -> NoReturn:
    """Convert internal exceptions to safe ToolError messages without leaking secrets."""
    if isinstance(exc, ToolError):
        raise exc
    if isinstance(exc, OdooNotFoundError):
        raise ToolError("Requested Odoo record was not found.") from exc
    if isinstance(exc, OdooAuthenticationError):
        raise ToolError(
            "Odoo authentication failed; check server credential configuration."
        ) from exc
    if isinstance(exc, OdooConnectionError):
        raise ToolError("Unable to reach the Odoo service.") from exc
    if isinstance(exc, OdooReadOnlyViolationError):
        raise ToolError("Operation rejected: server is strictly read-only.") from exc
    if isinstance(exc, OdooRPCError):
        raise ToolError("Odoo RPC query failed.") from exc
    if isinstance(exc, OdooSentinelError):
        raise ToolError("Odoo integration error.") from exc
    if isinstance(exc, ValueError):
        raise ToolError("Invalid input parameter.") from exc
    raise ToolError("Unexpected internal error while querying Odoo.") from exc


def create_server(client: OdooRPCClient | None = None) -> FastMCP:
    """Create and configure the read-only OdooSentinel FastMCP server."""
    server = FastMCP(
        name="odoosentinel-odoo-readonly",
        instructions=SERVER_INSTRUCTIONS,
        mask_error_details=True,
        strict_input_validation=True,
    )

    def _get_client() -> OdooRPCClient:
        if client is not None:
            return client
        return OdooRPCClient.from_settings(get_odoo_settings())

    @server.tool(
        name="fetch_draft_vendor_bills",
        description=(
            "Read-only lookup of draft vendor bills (account.move where move_type='in_invoice' "
            "and state='draft'). Optionally filters to bills with write_date >= since_write_date "
            "(ISO-8601 date or UTC datetime). Never returns customer invoices, posted bills, "
            "or cancelled bills, and performs no mutations."
        ),
        annotations=READ_ONLY_ANNOTATIONS,
    )
    def fetch_draft_vendor_bills(since_write_date: str | None = None) -> dict[str, Any]:
        clean_since = _validate_since_write_date(since_write_date)
        try:
            odoo = _get_client()
            bills = odoo.get_draft_vendor_bills(since_write_date=clean_since)
            return {
                "count": len(bills),
                "since_write_date": clean_since,
                "bills": [bill.model_dump(mode="json") for bill in bills],
            }
        except Exception as exc:
            _raise_sanitized_odoo_error(exc)

    @server.tool(
        name="fetch_vendor_profile",
        description=(
            "Read-only lookup of a single vendor profile (res.partner) by positive integer "
            "partner_id. Permitted solely for retrieving normalized vendor metadata (name, email, "
            "phone, VAT, reference, supplier_rank, active). Performs no mutations."
        ),
        annotations=READ_ONLY_ANNOTATIONS,
    )
    def fetch_vendor_profile(partner_id: int) -> dict[str, Any]:
        clean_partner_id = _validate_positive_int(partner_id, "partner_id")
        try:
            odoo = _get_client()
            vendor = odoo.get_vendor(clean_partner_id)
            return {"vendor": vendor.model_dump(mode="json")}
        except Exception as exc:
            _raise_sanitized_odoo_error(exc)

    @server.tool(
        name="fetch_matching_purchase_orders",
        description=(
            "Read-only lookup of purchase orders (purchase.order) belonging to a specific "
            "vendor partner_id and matching the supplied PO name or vendor reference string. "
            "Permitted solely for invoice-to-PO reconciliation lookups. Performs no mutations."
        ),
        annotations=READ_ONLY_ANNOTATIONS,
    )
    def fetch_matching_purchase_orders(partner_id: int, reference: str) -> dict[str, Any]:
        clean_partner_id = _validate_positive_int(partner_id, "partner_id")
        clean_ref = _validate_reference(reference)
        try:
            odoo = _get_client()
            orders = odoo.get_matching_purchase_orders(
                partner_id=clean_partner_id,
                reference=clean_ref,
            )
            return {
                "count": len(orders),
                "partner_id": clean_partner_id,
                "reference": clean_ref,
                "purchase_orders": [po.model_dump(mode="json") for po in orders],
            }
        except Exception as exc:
            _raise_sanitized_odoo_error(exc)

    return server


mcp = create_server()


def main() -> None:
    """Run the scoped read-only FastMCP server over stdio transport."""
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
