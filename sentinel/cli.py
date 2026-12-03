"""CLI entrypoints for OdooSentinel (Phase 0: connectivity & inspection)."""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence

from sentinel.config import get_odoo_settings
from sentinel.exceptions import OdooSentinelError
from sentinel.integrations.odoo_rpc import OdooRPCClient


def _run_once(client: OdooRPCClient) -> int:
    health = client.health_check(verify_auth=True)
    if not health.ok:
        print(
            json.dumps({"status": "error", "health": health.model_dump(mode="json")}, indent=2),
            file=sys.stderr,
        )
        return 1

    vendors = client.get_vendors()
    purchase_orders = client.get_purchase_orders()
    draft_bills = client.get_draft_vendor_bills()

    payload = {
        "health": health.model_dump(mode="json"),
        "counts": {
            "vendors": len(vendors),
            "purchase_orders": len(purchase_orders),
            "draft_vendor_bills": len(draft_bills),
        },
        "vendors": [v.model_dump(mode="json") for v in vendors],
        "purchase_orders": [po.model_dump(mode="json") for po in purchase_orders],
        "draft_vendor_bills": [bill.model_dump(mode="json") for bill in draft_bills],
    }
    print(json.dumps(payload, indent=2))
    return 0


def _health(client: OdooRPCClient) -> int:
    health = client.health_check(verify_auth=True)
    print(json.dumps(health.model_dump(mode="json"), indent=2))
    return 0 if health.ok else 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="sentinel",
        description="OdooSentinel Phase 0 read-only Odoo 18 connectivity CLI",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)
    subparsers.add_parser("health", help="Check Odoo 18 connectivity and authentication")
    subparsers.add_parser(
        "run-once",
        help="Verify connectivity and fetch vendors, purchase orders, and draft vendor bills",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    settings = get_odoo_settings()
    client = OdooRPCClient.from_settings(settings)

    try:
        if args.command == "health":
            return _health(client)
        if args.command == "run-once":
            return _run_once(client)
    except OdooSentinelError as exc:
        print(json.dumps({"status": "error", "error": str(exc)}, indent=2), file=sys.stderr)
        return 1

    parser.print_help()
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
