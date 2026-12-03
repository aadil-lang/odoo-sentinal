"""Read-only XML-RPC connector for Odoo 18 Community."""

from __future__ import annotations

import http.client
import xmlrpc.client
from collections.abc import Sequence
from datetime import UTC, date, datetime
from typing import Any
from urllib.parse import urlparse

from sentinel.config import OdooSettings
from sentinel.exceptions import (
    OdooAuthenticationError,
    OdooConnectionError,
    OdooNotFoundError,
    OdooReadOnlyViolationError,
    OdooRPCError,
)
from sentinel.models.odoo import (
    OdooHealthStatus,
    OdooPurchaseOrder,
    OdooPurchaseOrderLine,
    OdooVendor,
    OdooVendorBill,
    OdooVendorBillLine,
)

READ_ONLY_METHODS: frozenset[str] = frozenset(
    {
        "check_access_rights",
        "fields_get",
        "name_get",
        "read",
        "search",
        "search_count",
        "search_read",
    }
)

VENDOR_FIELDS: tuple[str, ...] = (
    "id",
    "name",
    "email",
    "phone",
    "vat",
    "ref",
    "supplier_rank",
    "active",
)

PURCHASE_ORDER_FIELDS: tuple[str, ...] = (
    "id",
    "name",
    "partner_id",
    "partner_ref",
    "state",
    "invoice_status",
    "date_order",
    "currency_id",
    "amount_untaxed",
    "amount_tax",
    "amount_total",
    "order_line",
)

PURCHASE_ORDER_LINE_FIELDS: tuple[str, ...] = (
    "id",
    "order_id",
    "product_id",
    "name",
    "product_qty",
    "qty_received",
    "qty_invoiced",
    "price_unit",
    "price_subtotal",
    "price_total",
    "currency_id",
)

VENDOR_BILL_FIELDS: tuple[str, ...] = (
    "id",
    "name",
    "move_type",
    "state",
    "ref",
    "invoice_origin",
    "partner_id",
    "invoice_date",
    "invoice_date_due",
    "write_date",
    "currency_id",
    "amount_untaxed",
    "amount_tax",
    "amount_total",
    "amount_residual",
    "invoice_line_ids",
)

VENDOR_BILL_LINE_FIELDS: tuple[str, ...] = (
    "id",
    "move_id",
    "product_id",
    "name",
    "quantity",
    "price_unit",
    "discount",
    "price_subtotal",
    "price_total",
    "purchase_line_id",
    "currency_id",
)


class _TimeoutTransport(xmlrpc.client.Transport):
    """XML-RPC HTTP transport with an explicit socket timeout."""

    def __init__(self, timeout: int) -> None:
        super().__init__()
        self._timeout = timeout

    def make_connection(self, host: Any) -> http.client.HTTPConnection:
        conn = super().make_connection(host)
        conn.timeout = self._timeout
        return conn


class _TimeoutSafeTransport(xmlrpc.client.SafeTransport):
    """XML-RPC HTTPS transport with an explicit socket timeout."""

    def __init__(self, timeout: int) -> None:
        super().__init__()
        self._timeout = timeout

    def make_connection(self, host: Any) -> http.client.HTTPSConnection:
        conn = super().make_connection(host)
        conn.timeout = self._timeout
        return conn


def _format_odoo_utc_datetime(value: datetime | date | str) -> str:
    """Validate and format a date/datetime/ISO string to Odoo's UTC 'YYYY-MM-DD HH:MM:SS'."""
    if isinstance(value, str):
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("since_write_date must not be empty")
        if len(cleaned) == 10 and "T" not in cleaned and " " not in cleaned:
            parsed_date = date.fromisoformat(cleaned)
            dt = datetime(parsed_date.year, parsed_date.month, parsed_date.day, tzinfo=UTC)
        else:
            dt = datetime.fromisoformat(cleaned)
            dt = dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)
        return dt.strftime("%Y-%m-%d %H:%M:%S")
    if isinstance(value, datetime):
        dt = value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)
        return dt.strftime("%Y-%m-%d %H:%M:%S")
    if isinstance(value, date):
        return f"{value.isoformat()} 00:00:00"
    raise ValueError(f"Invalid since_write_date type: {type(value).__name__}")


def _build_transport(url: str, timeout: int) -> xmlrpc.client.Transport:
    scheme = urlparse(url).scheme.lower()
    if scheme == "https":
        return _TimeoutSafeTransport(timeout)
    if scheme == "http":
        return _TimeoutTransport(timeout)
    raise OdooConnectionError(f"Unsupported Odoo URL scheme: {scheme!r}")


class OdooRPCClient:
    """Read-only XML-RPC client for retrieving Odoo 18 vendors, POs, and draft vendor bills."""

    def __init__(
        self,
        url: str,
        db: str,
        username: str,
        password: str,
        *,
        timeout: int = 30,
        common_proxy: Any | None = None,
        object_proxy: Any | None = None,
    ) -> None:
        self.url = url.rstrip("/")
        self.db = db
        self.username = username
        self._password = password
        self.timeout = timeout
        self._uid: int | None = None

        if common_proxy is not None and object_proxy is not None:
            self._common = common_proxy
            self._models = object_proxy
        else:
            transport_common = _build_transport(self.url, timeout)
            transport_models = _build_transport(self.url, timeout)
            self._common = xmlrpc.client.ServerProxy(
                f"{self.url}/xmlrpc/2/common",
                transport=transport_common,
                allow_none=True,
            )
            self._models = xmlrpc.client.ServerProxy(
                f"{self.url}/xmlrpc/2/object",
                transport=transport_models,
                allow_none=True,
            )

    @classmethod
    def from_settings(cls, settings: OdooSettings) -> OdooRPCClient:
        """Create a client from an OdooSettings configuration object."""
        return cls(
            url=settings.odoo_url,
            db=settings.odoo_db,
            username=settings.odoo_username,
            password=settings.odoo_password,
            timeout=settings.odoo_timeout_seconds,
        )

    def _call_common(self, method: str, *args: Any) -> Any:
        try:
            fn = getattr(self._common, method)
            return fn(*args)
        except xmlrpc.client.Fault as exc:
            raise OdooRPCError(
                f"Odoo common.{method} fault ({exc.faultCode}): {exc.faultString}"
            ) from exc
        except (
            xmlrpc.client.ProtocolError,
            xmlrpc.client.ResponseError,
            http.client.HTTPException,
            OSError,
        ) as exc:
            raise OdooConnectionError(f"Failed to reach Odoo at {self.url}: {exc}") from exc

    def server_version(self) -> dict[str, Any]:
        """Retrieve server version metadata from /xmlrpc/2/common."""
        result = self._call_common("version")
        if not isinstance(result, dict):
            raise OdooRPCError(f"Unexpected version payload: {result!r}")
        return result

    def authenticate(self, *, force: bool = False) -> int:
        """Authenticate against Odoo XML-RPC and return the numeric user ID."""
        if self._uid is not None and not force:
            return self._uid

        if not self.username or not self._password:
            raise OdooAuthenticationError("Odoo username and password must be provided")

        uid = self._call_common("authenticate", self.db, self.username, self._password, {})
        if isinstance(uid, bool) or not isinstance(uid, int) or uid <= 0:
            self._uid = None
            raise OdooAuthenticationError(
                f"Authentication failed for user {self.username!r} on database {self.db!r}"
            )
        self._uid = uid
        return uid

    def health_check(self, *, verify_auth: bool = True) -> OdooHealthStatus:
        """Check Odoo connectivity, server version, and optionally authentication."""
        try:
            version_info = self.server_version()
        except (OdooConnectionError, OdooRPCError) as exc:
            return OdooHealthStatus(
                ok=False,
                url=self.url,
                database=self.db,
                authenticated=False,
                error=str(exc),
            )

        server_version = version_info.get("server_version")
        protocol_version = version_info.get("protocol_version")
        if not verify_auth:
            return OdooHealthStatus(
                ok=True,
                url=self.url,
                database=self.db,
                server_version=str(server_version) if server_version is not None else None,
                protocol_version=int(protocol_version) if protocol_version is not None else None,
                authenticated=False,
                uid=None,
            )

        try:
            uid = self.authenticate(force=True)
        except (OdooAuthenticationError, OdooConnectionError, OdooRPCError) as exc:
            return OdooHealthStatus(
                ok=False,
                url=self.url,
                database=self.db,
                server_version=str(server_version) if server_version is not None else None,
                protocol_version=int(protocol_version) if protocol_version is not None else None,
                authenticated=False,
                uid=None,
                error=str(exc),
            )

        return OdooHealthStatus(
            ok=True,
            url=self.url,
            database=self.db,
            server_version=str(server_version) if server_version is not None else None,
            protocol_version=int(protocol_version) if protocol_version is not None else None,
            authenticated=True,
            uid=uid,
        )

    def _execute_kw(
        self,
        model: str,
        method: str,
        args: Sequence[Any],
        kwargs: dict[str, Any] | None = None,
    ) -> Any:
        if method not in READ_ONLY_METHODS:
            raise OdooReadOnlyViolationError(
                f"Method {method!r} is forbidden on read-only OdooRPCClient"
            )

        uid = self.authenticate()
        try:
            return self._models.execute_kw(
                self.db,
                uid,
                self._password,
                model,
                method,
                list(args),
                kwargs or {},
            )
        except xmlrpc.client.Fault as exc:
            fault_lower = exc.faultString.lower()
            if "access denied" in fault_lower or "session expired" in fault_lower:
                raise OdooAuthenticationError(
                    f"Odoo access denied on {model}.{method}: {exc.faultString}"
                ) from exc
            raise OdooRPCError(
                f"Odoo RPC fault on {model}.{method} ({exc.faultCode}): {exc.faultString}"
            ) from exc
        except (
            xmlrpc.client.ProtocolError,
            xmlrpc.client.ResponseError,
            http.client.HTTPException,
            OSError,
        ) as exc:
            raise OdooConnectionError(
                f"Connection error during {model}.{method} against {self.url}: {exc}"
            ) from exc

    def _search_read(
        self,
        model: str,
        domain: list[Any],
        fields: Sequence[str],
        *,
        limit: int | None = None,
        order: str = "id asc",
    ) -> list[dict[str, Any]]:
        kwargs: dict[str, Any] = {"fields": list(fields), "order": order}
        if limit is not None:
            kwargs["limit"] = limit
        result = self._execute_kw(model, "search_read", [domain], kwargs)
        if not isinstance(result, list):
            raise OdooRPCError(
                f"Expected list from {model}.search_read, got {type(result).__name__}"
            )
        return result

    def _read_by_ids(
        self,
        model: str,
        ids: Sequence[int],
        fields: Sequence[str],
    ) -> list[dict[str, Any]]:
        if not ids:
            return []
        result = self._execute_kw(model, "read", [list(ids)], {"fields": list(fields)})
        if not isinstance(result, list):
            raise OdooRPCError(f"Expected list from {model}.read, got {type(result).__name__}")
        return result

    def get_vendor(self, vendor_id: int) -> OdooVendor:
        """Fetch a single vendor (res.partner) by ID."""
        if isinstance(vendor_id, bool) or not isinstance(vendor_id, int) or vendor_id <= 0:
            raise ValueError("vendor_id must be a positive integer")
        records = self._search_read(
            "res.partner",
            [("id", "=", vendor_id)],
            VENDOR_FIELDS,
            limit=1,
        )
        if not records:
            raise OdooNotFoundError(f"Vendor with id={vendor_id} not found")
        return OdooVendor.from_odoo(records[0])

    def get_vendors(
        self,
        *,
        only_suppliers: bool = True,
        limit: int | None = None,
    ) -> list[OdooVendor]:
        """List vendors from res.partner."""
        domain: list[Any] = [("supplier_rank", ">", 0)] if only_suppliers else []
        records = self._search_read("res.partner", domain, VENDOR_FIELDS, limit=limit)
        return [OdooVendor.from_odoo(row) for row in records]

    def lookup_vendors(
        self,
        *,
        name: str | None = None,
        ref: str | None = None,
        vat: str | None = None,
        only_suppliers: bool = True,
    ) -> list[OdooVendor]:
        """Look up vendors matching name, ref, and/or VAT."""
        domain: list[Any] = []
        if only_suppliers:
            domain.append(("supplier_rank", ">", 0))
        if name:
            domain.append(("name", "ilike", name))
        if ref:
            domain.append(("ref", "=", ref))
        if vat:
            domain.append(("vat", "=", vat))
        records = self._search_read("res.partner", domain, VENDOR_FIELDS)
        return [OdooVendor.from_odoo(row) for row in records]

    def _fetch_po_lines_map(
        self,
        order_records: list[dict[str, Any]],
    ) -> dict[int, list[OdooPurchaseOrderLine]]:
        line_ids = [int(lid) for rec in order_records for lid in rec.get("order_line") or []]
        if not line_ids:
            return {}
        raw_lines = self._read_by_ids("purchase.order.line", line_ids, PURCHASE_ORDER_LINE_FIELDS)
        lines_by_order: dict[int, list[OdooPurchaseOrderLine]] = {}
        for raw_line in raw_lines:
            line = OdooPurchaseOrderLine.from_odoo(raw_line)
            if line.order_id is not None:
                lines_by_order.setdefault(line.order_id, []).append(line)
        return lines_by_order

    def get_purchase_order(self, po_id: int, *, include_lines: bool = True) -> OdooPurchaseOrder:
        """Fetch a single purchase order by ID."""
        records = self._search_read(
            "purchase.order",
            [("id", "=", po_id)],
            PURCHASE_ORDER_FIELDS,
            limit=1,
        )
        if not records:
            raise OdooNotFoundError(f"Purchase order with id={po_id} not found")
        lines_map = self._fetch_po_lines_map(records) if include_lines else {}
        rec = records[0]
        return OdooPurchaseOrder.from_odoo(rec, lines=lines_map.get(int(rec["id"]), []))

    def get_purchase_order_by_name(
        self,
        name: str,
        *,
        include_lines: bool = True,
    ) -> OdooPurchaseOrder:
        """Fetch a single purchase order by its reference name (e.g., PO00001)."""
        records = self._search_read(
            "purchase.order",
            [("name", "=", name)],
            PURCHASE_ORDER_FIELDS,
            limit=1,
        )
        if not records:
            raise OdooNotFoundError(f"Purchase order {name!r} not found")
        lines_map = self._fetch_po_lines_map(records) if include_lines else {}
        rec = records[0]
        return OdooPurchaseOrder.from_odoo(rec, lines=lines_map.get(int(rec["id"]), []))

    def get_purchase_orders(
        self,
        *,
        partner_id: int | None = None,
        states: Sequence[str] | None = None,
        include_lines: bool = True,
        limit: int | None = None,
    ) -> list[OdooPurchaseOrder]:
        """List purchase orders optionally filtered by vendor and/or state."""
        domain: list[Any] = []
        if partner_id is not None:
            domain.append(("partner_id", "=", partner_id))
        if states:
            domain.append(("state", "in", list(states)))

        records = self._search_read("purchase.order", domain, PURCHASE_ORDER_FIELDS, limit=limit)
        lines_map = self._fetch_po_lines_map(records) if include_lines else {}
        return [
            OdooPurchaseOrder.from_odoo(rec, lines=lines_map.get(int(rec["id"]), []))
            for rec in records
        ]

    def get_matching_purchase_orders(
        self,
        partner_id: int,
        reference: str,
        *,
        include_lines: bool = True,
    ) -> list[OdooPurchaseOrder]:
        """Look up purchase orders for a vendor matching PO name or vendor reference."""
        if isinstance(partner_id, bool) or not isinstance(partner_id, int) or partner_id <= 0:
            raise ValueError("partner_id must be a positive integer")
        if not isinstance(reference, str) or not reference.strip():
            raise ValueError("reference must be a non-empty string")

        clean_ref = reference.strip()
        domain: list[Any] = [
            ("partner_id", "=", partner_id),
            "|",
            ("name", "=", clean_ref),
            ("partner_ref", "=", clean_ref),
        ]
        records = self._search_read("purchase.order", domain, PURCHASE_ORDER_FIELDS)
        lines_map = self._fetch_po_lines_map(records) if include_lines else {}
        return [
            OdooPurchaseOrder.from_odoo(rec, lines=lines_map.get(int(rec["id"]), []))
            for rec in records
        ]

    def _fetch_bill_lines_map(
        self,
        bill_records: list[dict[str, Any]],
    ) -> dict[int, list[OdooVendorBillLine]]:
        line_ids = [int(lid) for rec in bill_records for lid in rec.get("invoice_line_ids") or []]
        if not line_ids:
            return {}
        raw_lines = self._read_by_ids("account.move.line", line_ids, VENDOR_BILL_LINE_FIELDS)
        lines_by_move: dict[int, list[OdooVendorBillLine]] = {}
        for raw_line in raw_lines:
            line = OdooVendorBillLine.from_odoo(raw_line)
            if line.move_id is not None:
                lines_by_move.setdefault(line.move_id, []).append(line)
        return lines_by_move

    def get_draft_vendor_bills(
        self,
        *,
        partner_id: int | None = None,
        since_write_date: datetime | date | str | None = None,
        include_lines: bool = True,
        limit: int | None = None,
    ) -> list[OdooVendorBill]:
        """Fetch account.move records with move_type='in_invoice' and state='draft'."""
        domain: list[Any] = [
            ("move_type", "=", "in_invoice"),
            ("state", "=", "draft"),
        ]
        if partner_id is not None:
            domain.append(("partner_id", "=", partner_id))
        if since_write_date is not None:
            domain.append(("write_date", ">=", _format_odoo_utc_datetime(since_write_date)))

        records = self._search_read("account.move", domain, VENDOR_BILL_FIELDS, limit=limit)
        lines_map = self._fetch_bill_lines_map(records) if include_lines else {}
        return [
            OdooVendorBill.from_odoo(rec, lines=lines_map.get(int(rec["id"]), []))
            for rec in records
        ]

    def get_draft_vendor_bill(
        self,
        bill_id: int,
        *,
        include_lines: bool = True,
    ) -> OdooVendorBill:
        """Retrieve a single draft vendor bill by ID; raises OdooNotFoundError otherwise."""
        domain: list[Any] = [
            ("id", "=", bill_id),
            ("move_type", "=", "in_invoice"),
            ("state", "=", "draft"),
        ]
        records = self._search_read("account.move", domain, VENDOR_BILL_FIELDS, limit=1)
        if not records:
            raise OdooNotFoundError(f"Draft vendor bill with id={bill_id} not found")
        lines_map = self._fetch_bill_lines_map(records) if include_lines else {}
        rec = records[0]
        return OdooVendorBill.from_odoo(rec, lines=lines_map.get(int(rec["id"]), []))
