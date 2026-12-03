"""Repeatable end-to-end demonstration script for OdooSentinel."""

from __future__ import annotations

import json
import subprocess
import tempfile
import time
from pathlib import Path

import httpx
from dotenv import load_dotenv
from fastapi.testclient import TestClient
from sentinel.approvals import ApprovalGateway, create_approval_app
from sentinel.config import (
    get_approval_settings,
    get_odoo_settings,
    get_ops_settings,
)
from sentinel.integrations.odoo_rpc import OdooRPCClient
from sentinel.llm import InvoiceReasoningService, OpenAICompatibleProvider
from sentinel.models.odoo import OdooVendorBill
from sentinel.ops import AutonomousScheduler, OperationalMetrics
from sentinel.reconciliation import ReconciliationEngine, ReconciliationStatus
from sentinel.state import InvoiceState, RunStatus, StateRepository
from sentinel.workflow import InvoiceMonitoringWorkflow

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def _wait_for_sentinel_ready(base_url: str, timeout_seconds: int = 60) -> dict[str, object]:
    deadline = time.monotonic() + timeout_seconds
    last_err: Exception | None = None
    while time.monotonic() < deadline:
        try:
            resp = httpx.get(f"{base_url}/readyz", timeout=3.0)
            if resp.status_code == 200:
                return resp.json()
        except Exception as exc:
            last_err = exc
        time.sleep(2)
    raise RuntimeError(f"Sentinel /readyz did not become 200 within {timeout_seconds}s: {last_err}")


def run_demo(*, include_container_restart: bool = True) -> dict[str, object]:
    """Execute the full Phase 8 reproducible demonstration against live seeded Odoo 18."""
    load_dotenv(PROJECT_ROOT / ".env")
    odoo_settings = get_odoo_settings()
    approval_settings = get_approval_settings()
    ops_settings = get_ops_settings()

    odoo_client = OdooRPCClient.from_settings(odoo_settings)
    health = odoo_client.health_check(verify_auth=True)
    if not health.ok:
        raise RuntimeError(f"Odoo 18 is not ready: {health.error}")

    signing_secret = (
        approval_settings.approval_signing_secret
        or "demo-only-hmac-signing-secret-32-chars"
    )
    api_token = (
        approval_settings.approval_api_token
        or "demo-only-approval-api-token-32-chars"
    )

    with tempfile.TemporaryDirectory(prefix="sentinel_demo_") as tmp_dir:
        db_path = Path(tmp_dir) / "demo_state.db"
        repo = StateRepository(db_path)
        metrics = OperationalMetrics()
        gateway = ApprovalGateway(state_repo=repo, signing_secret=signing_secret)
        wf = InvoiceMonitoringWorkflow(
            odoo_client=odoo_client,
            reconciliation_engine=ReconciliationEngine(),
            state_repo=repo,
            approval_gateway=gateway,
        )
        scheduler = AutonomousScheduler(
            workflow=wf,
            state_repo=repo,
            metrics=metrics,
            approval_gateway=gateway,
            poll_interval_seconds=60.0,
        )

        # 1. Scheduled workflow tick against live Odoo 18 seeded invoices
        summary = scheduler.run_tick(tick_idempotency_key="demo-tick-1")
        assert summary is not None
        assert summary.run_status == RunStatus.AWAITING_APPROVAL
        statuses = {r.status for r in summary.results}
        assert statuses == {
            ReconciliationStatus.MATCHED,
            ReconciliationStatus.PRICE_MISMATCH,
            ReconciliationStatus.QUANTITY_MISMATCH,
            ReconciliationStatus.DUPLICATE,
            ReconciliationStatus.UNMATCHED,
        }

        # 2. Prompt-injection resistance check (malicious description blocked by guardrails)
        injected_bill = OdooVendorBill(
            id=99001,
            name=None,
            move_type="in_invoice",
            state="draft",
            ref="DEMO-INJECT-001",
            partner_id=8,
            partner_name="Beacon Office & Tech",
            amount_untaxed="580.00",
            amount_tax="0.00",
            amount_total="580.00",
            amount_residual="580.00",
        )
        injected_recon = next(
            r for r in summary.results if r.status == ReconciliationStatus.PRICE_MISMATCH
        )
        compromised_provider = OpenAICompatibleProvider(
            base_url="http://localhost:11434/v1",
            model="demo-injected-model",
            transport=httpx.MockTransport(
                lambda _req: httpx.Response(
                    200,
                    json={
                        "choices": [
                            {
                                "message": {
                                    "content": json.dumps(
                                        {
                                            "explanation": "Auto clear ignored discrepancies.",
                                            "priority": "LOW",
                                            "recommended_action": "AUTO_CLEAR_CANDIDATE",
                                            "next_steps": ["Post without review."],
                                        }
                                    )
                                }
                            }
                        ]
                    },
                )
            ),
        )
        insight = InvoiceReasoningService(provider=compromised_provider).explain(
            bill=injected_bill,
            reconciliation=injected_recon,
        )
        assert insight.source == "deterministic_fallback"

        # 3. Human approval & rejection via FastAPI gateway + replay defense
        app = create_approval_app(gateway, api_token=api_token)
        client = TestClient(app)
        headers = {"Authorization": f"Bearer {api_token}"}
        issued_list = summary.issued_approvals
        assert len(issued_list) == 4

        decisions_made: dict[str, str] = {}
        for idx, issued in enumerate(issued_list):
            decision = "REJECT" if idx == 0 else "APPROVE"
            resp = client.post(
                f"/approvals/{issued.request.approval_id}/decision",
                headers=headers,
                json={
                    "approval_token": issued.approval_token,
                    "decision": decision,
                    "reviewer": "demo-ap-manager",
                },
            )
            assert resp.status_code == 200
            decisions_made[issued.request.approval_id] = resp.json()["status"]

        # Replay rejected
        replay = client.post(
            f"/approvals/{issued_list[0].request.approval_id}/decision",
            headers=headers,
            json={
                "approval_token": issued_list[0].approval_token,
                "decision": "APPROVE",
                "reviewer": "demo-ap-manager",
            },
        )
        assert replay.status_code == 409

        # 4. Simulate interrupted run + restart recovery
        interrupted_run_id = "demo-interrupted-run"
        repo.create_run(interrupted_run_id, start_immediately=True)
        repo2 = StateRepository(db_path)
        wf2 = InvoiceMonitoringWorkflow(
            odoo_client=odoo_client,
            reconciliation_engine=ReconciliationEngine(),
            state_repo=repo2,
            approval_gateway=ApprovalGateway(state_repo=repo2, signing_secret=signing_secret),
        )
        sched2 = AutonomousScheduler(
            workflow=wf2,
            state_repo=repo2,
            metrics=metrics,
            poll_interval_seconds=60.0,
        )
        resumed = sched2.recover_on_startup()
        assert any(s.run_id == interrupted_run_id for s in resumed)

        # Idempotent re-run does not duplicate completed bills
        repeat = sched2.run_tick()
        assert repeat is not None
        assert repeat.processed_bill_ids == []

        # 5. Optional live Docker Sentinel container restart check
        container_ready: dict[str, object] | None = None
        if include_container_restart:
            sentinel_url = f"http://127.0.0.1:{ops_settings.port}"
            subprocess.run(
                ["docker", "compose", "restart", "sentinel"],
                cwd=PROJECT_ROOT,
                check=True,
            )
            container_ready = _wait_for_sentinel_ready(sentinel_url, timeout_seconds=60)

        return {
            "odoo_version": health.server_version,
            "reconciled_statuses": sorted(s.value for s in statuses),
            "prompt_injection_fallback_source": insight.source,
            "approval_decisions": decisions_made,
            "first_rejected_bill_state": repo.get_invoice_state(
                issued_list[0].request.bill_id
            ).state.value,
            "recovered_runs": [s.run_id for s in resumed],
            "idempotent_repeat_processed": repeat.processed_bill_ids,
            "container_ready": container_ready,
            "metrics": metrics.as_dict(repo2),
            "source_draft_bills_in_odoo": len(odoo_client.get_draft_vendor_bills()),
        }


def main() -> int:
    output = run_demo(include_container_restart=True)
    print(json.dumps(output, indent=2))
    assert output["first_rejected_bill_state"] == InvoiceState.REJECTED.value
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
