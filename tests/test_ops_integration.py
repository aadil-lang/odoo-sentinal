"""Docker-backed integration tests for autonomous container operations and demo."""

from __future__ import annotations

import subprocess
from pathlib import Path

import httpx
import pytest
from scripts.demo_e2e import run_demo
from sentinel.config import get_approval_settings, get_ops_settings

pytestmark = pytest.mark.integration

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def test_sentinel_container_non_root_health_readiness_and_metrics() -> None:
    ops_settings = get_ops_settings()
    approval_settings = get_approval_settings()
    base_url = f"http://127.0.0.1:{ops_settings.port}"

    # Verify container runs as non-root user (uid=10001)
    id_proc = subprocess.run(
        ["docker", "compose", "exec", "-T", "sentinel", "id", "-u"],
        cwd=PROJECT_ROOT,
        capture_output=True,
        text=True,
        check=True,
    )
    assert id_proc.stdout.strip() == "10001"

    health_resp = httpx.get(f"{base_url}/healthz", timeout=5.0)
    assert health_resp.status_code == 200
    assert health_resp.json()["status"] == "ok"

    ready_resp = httpx.get(f"{base_url}/readyz", timeout=10.0)
    assert ready_resp.status_code == 200
    ready_body = ready_resp.json()
    assert ready_body["status"] == "ready"
    assert ready_body["odoo"] == "ok"
    assert ready_body["scheduler_running"] is True

    # Metrics and approvals require Bearer auth
    assert httpx.get(f"{base_url}/metrics", timeout=5.0).status_code == 401
    headers = {"Authorization": f"Bearer {approval_settings.approval_api_token}"}
    metrics_resp = httpx.get(f"{base_url}/metrics", headers=headers, timeout=5.0)
    assert metrics_resp.status_code == 200
    metrics_body = metrics_resp.json()
    # Background scheduler already discovered and reconciled the 5 seeded bills
    assert metrics_body["invoices_discovered"] >= 5
    assert metrics_body["workflow_runs_total"] >= 1


def test_repeatable_end_to_end_demo_against_live_stack() -> None:
    output = run_demo(include_container_restart=True)
    assert output["reconciled_statuses"] == [
        "DUPLICATE",
        "MATCHED",
        "PRICE_MISMATCH",
        "QUANTITY_MISMATCH",
        "UNMATCHED",
    ]
    assert output["prompt_injection_fallback_source"] == "deterministic_fallback"
    assert output["first_rejected_bill_state"] == "REJECTED"
    assert output["idempotent_repeat_processed"] == []
    assert output["source_draft_bills_in_odoo"] == 5
    assert output["container_ready"]["status"] == "ready"  # type: ignore[index]
