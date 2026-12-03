"""Normalized Pydantic v2 models for Odoo 18 records."""

from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field


def to_decimal(value: Any, *, default: Decimal | None = None) -> Decimal:
    """Convert an Odoo numeric/XML-RPC value to Decimal without float precision loss."""
    if value is None or value is False:
        if default is not None:
            return default
        raise ValueError(f"Expected numeric value, got {value!r}")
    if isinstance(value, bool):
        raise ValueError(f"Boolean is not a valid Decimal: {value!r}")
    if isinstance(value, Decimal):
        return value
    if isinstance(value, (int, float, str)):
        return Decimal(str(value))
    raise ValueError(f"Unsupported type for Decimal conversion: {type(value).__name__}")


def odoo_optional_str(value: Any) -> str | None:
    """Normalize Odoo's False/None to None, preserving string values."""
    if value is None or value is False:
        return None
    return str(value)


def parse_many2one(value: Any) -> tuple[int, str | None]:
    """Normalize an Odoo many2one value ([id, name], id, or False) to (id, name)."""
    if value is None or value is False:
        return (0, None)
    if isinstance(value, (list, tuple)) and len(value) >= 1:
        record_id = int(value[0])
        display_name = odoo_optional_str(value[1]) if len(value) > 1 else None
        return (record_id, display_name)
    if isinstance(value, int) and not isinstance(value, bool):
        return (value, None)
    raise ValueError(f"Invalid many2one value: {value!r}")


def parse_optional_many2one(value: Any) -> tuple[int | None, str | None]:
    """Normalize an optional Odoo many2one value to (id | None, name | None)."""
    if value is None or value is False:
        return (None, None)
    record_id, display_name = parse_many2one(value)
    return (record_id, display_name)


def parse_odoo_date(value: Any) -> date | None:
    """Normalize an Odoo date string (YYYY-MM-DD) or False to date | None."""
    if value is None or value is False:
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        return date.fromisoformat(value[:10])
    raise ValueError(f"Invalid Odoo date value: {value!r}")


def parse_odoo_datetime(value: Any) -> datetime | None:
    """Normalize an Odoo UTC datetime string or False to timezone-aware datetime | None."""
    if value is None or value is False:
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo is not None else value.replace(tzinfo=UTC)
    if isinstance(value, str):
        parsed = datetime.fromisoformat(value.replace(" ", "T"))
        return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)
    raise ValueError(f"Invalid Odoo datetime value: {value!r}")


class OdooHealthStatus(BaseModel):
    """Health check result for an Odoo XML-RPC endpoint."""

    model_config = ConfigDict(frozen=True)

    ok: bool
    url: str
    database: str
    server_version: str | None = None
    protocol_version: int | None = None
    authenticated: bool = False
    uid: int | None = None
    error: str | None = None


class OdooVendor(BaseModel):
    """Normalized Odoo vendor (res.partner)."""

    model_config = ConfigDict(frozen=True)

    id: int
    name: str
    email: str | None = None
    phone: str | None = None
    vat: str | None = None
    ref: str | None = None
    supplier_rank: int = 0
    active: bool = True

    @classmethod
    def from_odoo(cls, raw: dict[str, Any]) -> "OdooVendor":
        """Build an OdooVendor from an XML-RPC res.partner dictionary."""
        return cls(
            id=int(raw["id"]),
            name=str(raw["name"]),
            email=odoo_optional_str(raw.get("email")),
            phone=odoo_optional_str(raw.get("phone")),
            vat=odoo_optional_str(raw.get("vat")),
            ref=odoo_optional_str(raw.get("ref")),
            supplier_rank=int(raw.get("supplier_rank") or 0),
            active=bool(raw.get("active", True)),
        )


class OdooPurchaseOrderLine(BaseModel):
    """Normalized Odoo purchase order line (purchase.order.line)."""

    model_config = ConfigDict(frozen=True)

    id: int
    order_id: int | None = None
    product_id: int | None = None
    product_name: str | None = None
    name: str
    product_qty: Decimal
    qty_received: Decimal
    qty_invoiced: Decimal
    price_unit: Decimal
    price_subtotal: Decimal
    price_total: Decimal
    currency_id: int | None = None
    currency_name: str | None = None

    @classmethod
    def from_odoo(cls, raw: dict[str, Any]) -> "OdooPurchaseOrderLine":
        """Build an OdooPurchaseOrderLine from an XML-RPC purchase.order.line dictionary."""
        order_id, _ = parse_optional_many2one(raw.get("order_id"))
        product_id, product_name = parse_optional_many2one(raw.get("product_id"))
        currency_id, currency_name = parse_optional_many2one(raw.get("currency_id"))
        return cls(
            id=int(raw["id"]),
            order_id=order_id,
            product_id=product_id,
            product_name=product_name,
            name=str(raw.get("name") or ""),
            product_qty=to_decimal(raw.get("product_qty"), default=Decimal("0")),
            qty_received=to_decimal(raw.get("qty_received"), default=Decimal("0")),
            qty_invoiced=to_decimal(raw.get("qty_invoiced"), default=Decimal("0")),
            price_unit=to_decimal(raw.get("price_unit"), default=Decimal("0")),
            price_subtotal=to_decimal(raw.get("price_subtotal"), default=Decimal("0")),
            price_total=to_decimal(raw.get("price_total"), default=Decimal("0")),
            currency_id=currency_id,
            currency_name=currency_name,
        )


class OdooPurchaseOrder(BaseModel):
    """Normalized Odoo purchase order (purchase.order)."""

    model_config = ConfigDict(frozen=True)

    id: int
    name: str
    partner_id: int | None = None
    partner_name: str | None = None
    partner_ref: str | None = None
    state: str
    invoice_status: str | None = None
    date_order: datetime | None = None
    currency_id: int | None = None
    currency_name: str | None = None
    amount_untaxed: Decimal
    amount_tax: Decimal
    amount_total: Decimal
    lines: list[OdooPurchaseOrderLine] = Field(default_factory=list)

    @classmethod
    def from_odoo(
        cls,
        raw: dict[str, Any],
        lines: list[OdooPurchaseOrderLine] | None = None,
    ) -> "OdooPurchaseOrder":
        """Build an OdooPurchaseOrder from an XML-RPC purchase.order dictionary."""
        partner_id, partner_name = parse_optional_many2one(raw.get("partner_id"))
        currency_id, currency_name = parse_optional_many2one(raw.get("currency_id"))
        return cls(
            id=int(raw["id"]),
            name=str(raw["name"]),
            partner_id=partner_id,
            partner_name=partner_name,
            partner_ref=odoo_optional_str(raw.get("partner_ref")),
            state=str(raw.get("state") or ""),
            invoice_status=odoo_optional_str(raw.get("invoice_status")),
            date_order=parse_odoo_datetime(raw.get("date_order")),
            currency_id=currency_id,
            currency_name=currency_name,
            amount_untaxed=to_decimal(raw.get("amount_untaxed"), default=Decimal("0")),
            amount_tax=to_decimal(raw.get("amount_tax"), default=Decimal("0")),
            amount_total=to_decimal(raw.get("amount_total"), default=Decimal("0")),
            lines=lines or [],
        )


class OdooVendorBillLine(BaseModel):
    """Normalized Odoo vendor bill invoice line (account.move.line)."""

    model_config = ConfigDict(frozen=True)

    id: int
    move_id: int | None = None
    product_id: int | None = None
    product_name: str | None = None
    name: str | None = None
    quantity: Decimal
    price_unit: Decimal
    discount: Decimal
    price_subtotal: Decimal
    price_total: Decimal
    purchase_line_id: int | None = None
    currency_id: int | None = None
    currency_name: str | None = None

    @classmethod
    def from_odoo(cls, raw: dict[str, Any]) -> "OdooVendorBillLine":
        """Build an OdooVendorBillLine from an XML-RPC account.move.line dictionary."""
        move_id, _ = parse_optional_many2one(raw.get("move_id"))
        product_id, product_name = parse_optional_many2one(raw.get("product_id"))
        purchase_line_id, _ = parse_optional_many2one(raw.get("purchase_line_id"))
        currency_id, currency_name = parse_optional_many2one(raw.get("currency_id"))
        return cls(
            id=int(raw["id"]),
            move_id=move_id,
            product_id=product_id,
            product_name=product_name,
            name=odoo_optional_str(raw.get("name")),
            quantity=to_decimal(raw.get("quantity"), default=Decimal("0")),
            price_unit=to_decimal(raw.get("price_unit"), default=Decimal("0")),
            discount=to_decimal(raw.get("discount"), default=Decimal("0")),
            price_subtotal=to_decimal(raw.get("price_subtotal"), default=Decimal("0")),
            price_total=to_decimal(raw.get("price_total"), default=Decimal("0")),
            purchase_line_id=purchase_line_id,
            currency_id=currency_id,
            currency_name=currency_name,
        )


class OdooVendorBill(BaseModel):
    """Normalized Odoo draft vendor bill (account.move: in_invoice, draft)."""

    model_config = ConfigDict(frozen=True)

    id: int
    name: str | None = None
    move_type: Literal["in_invoice"]
    state: Literal["draft"]
    ref: str | None = None
    invoice_origin: str | None = None
    partner_id: int | None = None
    partner_name: str | None = None
    invoice_date: date | None = None
    invoice_date_due: date | None = None
    write_date: datetime | None = None
    currency_id: int | None = None
    currency_name: str | None = None
    amount_untaxed: Decimal
    amount_tax: Decimal
    amount_total: Decimal
    amount_residual: Decimal
    lines: list[OdooVendorBillLine] = Field(default_factory=list)

    @classmethod
    def from_odoo(
        cls,
        raw: dict[str, Any],
        lines: list[OdooVendorBillLine] | None = None,
    ) -> "OdooVendorBill":
        """Build an OdooVendorBill from an XML-RPC account.move dictionary."""
        partner_id, partner_name = parse_optional_many2one(raw.get("partner_id"))
        currency_id, currency_name = parse_optional_many2one(raw.get("currency_id"))
        return cls(
            id=int(raw["id"]),
            name=odoo_optional_str(raw.get("name")),
            move_type=raw["move_type"],
            state=raw["state"],
            ref=odoo_optional_str(raw.get("ref")),
            invoice_origin=odoo_optional_str(raw.get("invoice_origin")),
            partner_id=partner_id,
            partner_name=partner_name,
            invoice_date=parse_odoo_date(raw.get("invoice_date")),
            invoice_date_due=parse_odoo_date(raw.get("invoice_date_due")),
            write_date=parse_odoo_datetime(raw.get("write_date")),
            currency_id=currency_id,
            currency_name=currency_name,
            amount_untaxed=to_decimal(raw.get("amount_untaxed"), default=Decimal("0")),
            amount_tax=to_decimal(raw.get("amount_tax"), default=Decimal("0")),
            amount_total=to_decimal(raw.get("amount_total"), default=Decimal("0")),
            amount_residual=to_decimal(raw.get("amount_residual"), default=Decimal("0")),
            lines=lines or [],
        )
