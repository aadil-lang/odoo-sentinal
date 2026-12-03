"""Host entrypoint to initialize and seed the Dockerized Odoo 18 instance."""

from __future__ import annotations

import os
import subprocess
import sys
import time
import xmlrpc.client
from pathlib import Path

from dotenv import load_dotenv
from sentinel.config import get_odoo_settings

PROJECT_ROOT = Path(__file__).resolve().parent.parent
ORM_SEED_SCRIPT = PROJECT_ROOT / "scripts" / "_odoo_orm_seed.py"


def _run_compose(
    args: list[str],
    *,
    input_text: str | None = None,
) -> subprocess.CompletedProcess[str]:
    cmd = ["docker", "compose", *args]
    return subprocess.run(
        cmd,
        cwd=PROJECT_ROOT,
        input=input_text,
        text=True,
        check=True,
    )


def _wait_for_odoo_http(odoo_url: str, timeout_seconds: int = 120) -> None:
    deadline = time.monotonic() + timeout_seconds
    common = xmlrpc.client.ServerProxy(f"{odoo_url.rstrip('/')}/xmlrpc/2/common", allow_none=True)
    last_error: Exception | None = None
    while time.monotonic() < deadline:
        try:
            version = common.version()
            if isinstance(version, dict) and version.get("server_version"):
                return
        except Exception as exc:
            last_error = exc
        time.sleep(2)
    raise RuntimeError(f"Odoo did not become ready within {timeout_seconds}s: {last_error}")


def _database_exists(odoo_url: str, db_name: str) -> bool:
    db_proxy = xmlrpc.client.ServerProxy(f"{odoo_url.rstrip('/')}/xmlrpc/2/db", allow_none=True)
    dbs = db_proxy.list()
    return isinstance(dbs, list) and db_name in dbs


def _ensure_database_initialized(
    db_name: str,
    pg_user: str,
    pg_password: str,
    odoo_url: str,
) -> None:
    if _database_exists(odoo_url, db_name):
        return

    print(f"Initializing Odoo 18 database {db_name!r} with module 'purchase'...")
    _run_compose(
        [
            "exec",
            "-T",
            "odoo",
            "odoo",
            "-d",
            db_name,
            "--db_host=db",
            "--db_port=5432",
            f"--db_user={pg_user}",
            f"--db_password={pg_password}",
            "-i",
            "purchase",
            "--without-demo=all",
            "--stop-after-init",
        ]
    )


def main() -> int:
    load_dotenv(PROJECT_ROOT / ".env")
    settings = get_odoo_settings()

    pg_user = os.environ.get("POSTGRES_USER", "odoo")
    pg_password = os.environ.get("POSTGRES_PASSWORD")
    if not pg_password:
        print("Error: POSTGRES_PASSWORD must be set in .env or environment.", file=sys.stderr)
        return 1
    if not settings.odoo_password:
        print("Error: ODOO_PASSWORD must be set in .env or environment.", file=sys.stderr)
        return 1

    print(f"Waiting for Odoo HTTP endpoint at {settings.odoo_url}...")
    _wait_for_odoo_http(settings.odoo_url)

    _ensure_database_initialized(
        db_name=settings.odoo_db,
        pg_user=pg_user,
        pg_password=pg_password,
        odoo_url=settings.odoo_url,
    )

    seed_source = ORM_SEED_SCRIPT.read_text(encoding="utf-8")
    print(f"Running repeatable ORM seed against database {settings.odoo_db!r}...")
    _run_compose(
        [
            "exec",
            "-T",
            "-e",
            f"SENTINEL_ODOO_USER={settings.odoo_username}",
            "-e",
            f"SENTINEL_ODOO_PASSWORD={settings.odoo_password}",
            "odoo",
            "odoo",
            "shell",
            "-d",
            settings.odoo_db,
            "--db_host=db",
            "--db_port=5432",
            f"--db_user={pg_user}",
            f"--db_password={pg_password}",
            "--no-http",
        ],
        input_text=seed_source,
    )
    print("Seed completed successfully.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
