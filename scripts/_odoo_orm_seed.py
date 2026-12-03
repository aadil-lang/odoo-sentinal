"""Repeatable Odoo 18 ORM seed script executed inside `odoo shell`.

Creates:
- 3 vendors (res.partner with supplier_rank=1)
- 3 confirmed purchase orders (purchase.order)
- 5 draft vendor bills (account.move: move_type='in_invoice', state='draft'):
  1. Clean match against PO-SEED-001
  2. Price discrepancy against PO-SEED-002
  3. Quantity discrepancy against PO-SEED-003
  4. Duplicate vendor reference (BILL-ACME-1001)
  5. Unmatched vendor bill (no PO link)
- 3 control account.move records to validate exclusion in integration tests:
  - 1 posted vendor bill (CTRL-POSTED-001)
  - 1 cancelled vendor bill (CTRL-CANCEL-001)
  - 1 draft customer invoice (CTRL-CUST-001)
"""

from __future__ import annotations

import os
from typing import Any

# Injected by `odoo shell`
odoo_env: Any = globals()["env"]


def ensure_user_credentials(username: str, password: str) -> None:
    user = odoo_env["res.users"].search([("login", "=", username)], limit=1)
    if not user:
        raise RuntimeError(f"Odoo user {username!r} not found")
    if password:
        user.write({"password": password})


def ensure_chart_of_accounts() -> None:
    company = odoo_env.company
    purchase_journal = odoo_env["account.journal"].search(
        [("type", "=", "purchase"), ("company_id", "=", company.id)],
        limit=1,
    )
    if not purchase_journal:
        odoo_env["account.chart.template"].try_loading("generic_coa", company=company)


def get_or_create_partner(values: dict[str, Any]) -> Any:
    partner_model = odoo_env["res.partner"]
    existing = partner_model.search([("ref", "=", values["ref"])], limit=1)
    if existing:
        return existing
    return partner_model.create(values)


def get_or_create_product(values: dict[str, Any]) -> Any:
    product_model = odoo_env["product.product"]
    existing = product_model.search([("default_code", "=", values["default_code"])], limit=1)
    if existing:
        return existing
    return product_model.create(values)


def get_or_create_purchase_order(
    *,
    name: str,
    partner: Any,
    partner_ref: str,
    product: Any,
    quantity: float,
    price_unit: float,
    description: str,
) -> Any:
    po_model = odoo_env["purchase.order"]
    existing = po_model.search([("name", "=", name)], limit=1)
    if existing:
        if existing.state in ("draft", "sent", "to approve"):
            existing.button_confirm()
        return existing

    po = po_model.create(
        {
            "name": name,
            "partner_id": partner.id,
            "partner_ref": partner_ref,
            "order_line": [
                (
                    0,
                    0,
                    {
                        "product_id": product.id,
                        "name": description,
                        "product_qty": quantity,
                        "price_unit": price_unit,
                        "taxes_id": [(5, 0, 0)],
                    },
                )
            ],
        }
    )
    po.button_confirm()
    return po


def get_or_create_move(
    *,
    tag: str,
    move_type: str,
    partner: Any,
    ref: str,
    invoice_date: str,
    invoice_origin: str | None,
    line_vals: list[dict[str, Any]],
    target_state: str = "draft",
) -> Any:
    move_model = odoo_env["account.move"]
    existing = move_model.search([("narration", "like", tag)], limit=1)
    if existing:
        return existing

    journal_type = "purchase" if move_type == "in_invoice" else "sale"
    journal = odoo_env["account.journal"].search(
        [("type", "=", journal_type), ("company_id", "=", odoo_env.company.id)],
        limit=1,
    )
    if not journal:
        raise RuntimeError(f"No {journal_type!r} journal found for company {odoo_env.company.name}")

    vals: dict[str, Any] = {
        "move_type": move_type,
        "partner_id": partner.id,
        "journal_id": journal.id,
        "ref": ref,
        "invoice_date": invoice_date,
        "narration": tag,
        "invoice_line_ids": [(0, 0, lv) for lv in line_vals],
    }
    if invoice_origin:
        vals["invoice_origin"] = invoice_origin

    move = move_model.create(vals)
    if target_state == "posted":
        move.action_post()
    elif target_state == "cancel":
        move.button_cancel()
    return move


def run_seed() -> None:
    username = os.environ.get("SENTINEL_ODOO_USER", "admin")
    password = os.environ.get("SENTINEL_ODOO_PASSWORD", "")

    ensure_user_credentials(username, password)
    ensure_chart_of_accounts()

    # 1. Three Vendors
    v_acme = get_or_create_partner(
        {
            "name": "Acme Industrial Supplies",
            "ref": "SEED-VEND-001",
            "email": "billing@acme-industrial.example",
            "phone": "+1-555-0101",
            "vat": "US100000001",
            "supplier_rank": 1,
            "is_company": True,
        }
    )
    v_beacon = get_or_create_partner(
        {
            "name": "Beacon Office & Tech",
            "ref": "SEED-VEND-002",
            "email": "ap@beacon-tech.example",
            "phone": "+1-555-0102",
            "vat": "US100000002",
            "supplier_rank": 1,
            "is_company": True,
        }
    )
    v_cascade = get_or_create_partner(
        {
            "name": "Cascade Freight & Logistics",
            "ref": "SEED-VEND-003",
            "email": "invoices@cascade-freight.example",
            "phone": "+1-555-0103",
            "vat": "US100000003",
            "supplier_rank": 1,
            "is_company": True,
        }
    )

    # Control customer (supplier_rank=0) for out_invoice exclusion test
    c_customer = get_or_create_partner(
        {
            "name": "Northwind Retail Customer",
            "ref": "SEED-CUST-001",
            "email": "ap@northwind-retail.example",
            "supplier_rank": 0,
            "customer_rank": 1,
            "is_company": True,
        }
    )

    # 2. Products
    p_bearing = get_or_create_product(
        {
            "name": "Industrial Bearing Pack",
            "default_code": "SEED-PROD-001",
            "type": "consu",
            "purchase_ok": True,
            "sale_ok": True,
            "list_price": 50.0,
            "standard_price": 50.0,
        }
    )
    p_toner = get_or_create_product(
        {
            "name": "Laser Toner Cartridge",
            "default_code": "SEED-PROD-002",
            "type": "consu",
            "purchase_ok": True,
            "sale_ok": False,
            "list_price": 120.0,
            "standard_price": 120.0,
        }
    )
    p_freight = get_or_create_product(
        {
            "name": "Pallet Freight Service",
            "default_code": "SEED-PROD-003",
            "type": "service",
            "purchase_ok": True,
            "sale_ok": False,
            "list_price": 250.0,
            "standard_price": 250.0,
        }
    )
    p_calibration = get_or_create_product(
        {
            "name": "Calibration Kit",
            "default_code": "SEED-PROD-004",
            "type": "consu",
            "purchase_ok": True,
            "sale_ok": False,
            "list_price": 300.0,
            "standard_price": 300.0,
        }
    )

    # 3. Three Purchase Orders
    po1 = get_or_create_purchase_order(
        name="PO-SEED-001",
        partner=v_acme,
        partner_ref="ACME-PO-101",
        product=p_bearing,
        quantity=10.0,
        price_unit=50.0,
        description="Industrial Bearing Pack (10 units @ $50.00)",
    )
    po2 = get_or_create_purchase_order(
        name="PO-SEED-002",
        partner=v_beacon,
        partner_ref="BEACON-PO-202",
        product=p_toner,
        quantity=4.0,
        price_unit=120.0,
        description="Laser Toner Cartridge (4 units @ $120.00)",
    )
    po3 = get_or_create_purchase_order(
        name="PO-SEED-003",
        partner=v_cascade,
        partner_ref="CASCADE-PO-303",
        product=p_freight,
        quantity=2.0,
        price_unit=250.0,
        description="Pallet Freight Service (2 pallets @ $250.00)",
    )

    # 4. Five Draft Vendor Bills
    # Bill 1: Clean match to PO-SEED-001
    get_or_create_move(
        tag="SEED_TAG:BILL_CLEAN_MATCH",
        move_type="in_invoice",
        partner=v_acme,
        ref="BILL-ACME-1001",
        invoice_date="2026-12-01",
        invoice_origin=po1.name,
        line_vals=[
            {
                "product_id": p_bearing.id,
                "name": "Industrial Bearing Pack",
                "quantity": 10.0,
                "price_unit": 50.0,
                "purchase_line_id": po1.order_line[0].id,
                "tax_ids": [(5, 0, 0)],
            }
        ],
    )

    # Bill 2: Price discrepancy vs PO-SEED-002 (billed $145.00 vs PO $120.00)
    get_or_create_move(
        tag="SEED_TAG:BILL_PRICE_MISMATCH",
        move_type="in_invoice",
        partner=v_beacon,
        ref="BILL-BEACON-2001",
        invoice_date="2026-12-01",
        invoice_origin=po2.name,
        line_vals=[
            {
                "product_id": p_toner.id,
                "name": "Laser Toner Cartridge",
                "quantity": 4.0,
                "price_unit": 145.0,
                "purchase_line_id": po2.order_line[0].id,
                "tax_ids": [(5, 0, 0)],
            }
        ],
    )

    # Bill 3: Quantity discrepancy vs PO-SEED-003 (billed 3 vs PO 2)
    get_or_create_move(
        tag="SEED_TAG:BILL_QTY_MISMATCH",
        move_type="in_invoice",
        partner=v_cascade,
        ref="BILL-CASCADE-3001",
        invoice_date="2026-12-01",
        invoice_origin=po3.name,
        line_vals=[
            {
                "product_id": p_freight.id,
                "name": "Pallet Freight Service",
                "quantity": 3.0,
                "price_unit": 250.0,
                "purchase_line_id": po3.order_line[0].id,
                "tax_ids": [(5, 0, 0)],
            }
        ],
    )

    # Bill 4: Duplicate vendor reference (shares ref='BILL-ACME-1001' with Bill 1)
    get_or_create_move(
        tag="SEED_TAG:BILL_DUPLICATE_REF",
        move_type="in_invoice",
        partner=v_acme,
        ref="BILL-ACME-1001",
        invoice_date="2026-12-02",
        invoice_origin=po1.name,
        line_vals=[
            {
                "product_id": p_bearing.id,
                "name": "Industrial Bearing Pack (Duplicate Billing)",
                "quantity": 10.0,
                "price_unit": 50.0,
                "purchase_line_id": po1.order_line[0].id,
                "tax_ids": [(5, 0, 0)],
            }
        ],
    )

    # Bill 5: Unmatched invoice (no PO origin or purchase_line_id)
    get_or_create_move(
        tag="SEED_TAG:BILL_UNMATCHED",
        move_type="in_invoice",
        partner=v_acme,
        ref="BILL-UNMATCHED-9001",
        invoice_date="2026-12-02",
        invoice_origin=None,
        line_vals=[
            {
                "product_id": p_calibration.id,
                "name": "Ad-hoc Calibration Kit",
                "quantity": 1.0,
                "price_unit": 300.0,
                "tax_ids": [(5, 0, 0)],
            }
        ],
    )

    # 5. Control records (must NOT be returned by draft vendor bill queries)
    get_or_create_move(
        tag="SEED_TAG:CTRL_POSTED",
        move_type="in_invoice",
        partner=v_beacon,
        ref="CTRL-POSTED-001",
        invoice_date="2026-12-01",
        invoice_origin=None,
        line_vals=[
            {
                "product_id": p_toner.id,
                "name": "Posted Control Bill",
                "quantity": 1.0,
                "price_unit": 120.0,
                "tax_ids": [(5, 0, 0)],
            }
        ],
        target_state="posted",
    )
    get_or_create_move(
        tag="SEED_TAG:CTRL_CANCELLED",
        move_type="in_invoice",
        partner=v_cascade,
        ref="CTRL-CANCEL-001",
        invoice_date="2026-12-01",
        invoice_origin=None,
        line_vals=[
            {
                "product_id": p_freight.id,
                "name": "Cancelled Control Bill",
                "quantity": 1.0,
                "price_unit": 250.0,
                "tax_ids": [(5, 0, 0)],
            }
        ],
        target_state="cancel",
    )
    get_or_create_move(
        tag="SEED_TAG:CTRL_CUSTOMER",
        move_type="out_invoice",
        partner=c_customer,
        ref="CTRL-CUST-001",
        invoice_date="2026-12-01",
        invoice_origin=None,
        line_vals=[
            {
                "product_id": p_bearing.id,
                "name": "Customer Invoice Control",
                "quantity": 2.0,
                "price_unit": 50.0,
                "tax_ids": [(5, 0, 0)],
            }
        ],
        target_state="draft",
    )

    odoo_env.cr.commit()

    vendors_count = odoo_env["res.partner"].search_count([("supplier_rank", ">", 0)])
    po_count = odoo_env["purchase.order"].search_count([])
    draft_bills_count = odoo_env["account.move"].search_count(
        [("move_type", "=", "in_invoice"), ("state", "=", "draft")]
    )
    print(
        f"Seed summary -> vendors={vendors_count}, "
        f"purchase_orders={po_count}, draft_vendor_bills={draft_bills_count}"
    )


run_seed()
