"""Docker-backed integration test for workflow + Human Approval Gateway against Odoo 18."""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sentinel.approvals import ApprovalGateway, ApprovalStatus, create_approval_app
from sentinel.config import get_odoo_settings
from sentinel.integrations.odoo_rpc import OdooRPCClient
from sentinel.reconciliation import ReconciliationEngine
from sentinel.state import InvoiceState, RunStatus, StateRepository
from sentinel.workflow import InvoiceMonitoringWorkflow

pytestmark = pytest.mark.integration


def test_approval_gateway_integration_against_live_seeded_odoo(tmp_path: Path) -> None:
    signing_secret = "integration-hmac-signing-secret-32-chars"
    api_token = "integration-api-bearer-token-32-chars"

    repo = StateRepository(tmp_path / "phase7_int.db")
    gateway = ApprovalGateway(state_repo=repo, signing_secret=signing_secret)
    odoo_client = OdooRPCClient.from_settings(get_odoo_settings())
    wf = InvoiceMonitoringWorkflow(
        odoo_client=odoo_client,
        reconciliation_engine=ReconciliationEngine(),
        state_repo=repo,
        approval_gateway=gateway,
    )

    summary = wf.run(run_id="phase7-int-run")
    assert summary.run_status == RunStatus.AWAITING_APPROVAL
    assert len(summary.results) == 5
    # 1 clean MATCHED bill needs no approval; 4 flagged bills generate PENDING approvals
    assert len(summary.issued_approvals) == 4

    app = create_approval_app(gateway, api_token=api_token)
    client = TestClient(app)
    headers = {"Authorization": f"Bearer {api_token}"}

    # Decide first 3 via FastAPI; run remains AWAITING_APPROVAL while 4th is pending
    for idx, issued in enumerate(summary.issued_approvals[:-1]):
        decision = "REJECT" if idx == 0 else "APPROVE"
        resp = client.post(
            f"/approvals/{issued.request.approval_id}/decision",
            headers=headers,
            json={
                "approval_token": issued.approval_token,
                "decision": decision,
                "reviewer": "ap-integration-reviewer",
            },
        )
        assert resp.status_code == 200
        assert repo.get_run("phase7-int-run").status == RunStatus.AWAITING_APPROVAL

    # Decide final pending approval -> workflow resumes and completes
    last = summary.issued_approvals[-1]
    final_resp = client.post(
        f"/approvals/{last.request.approval_id}/decision",
        headers=headers,
        json={
            "approval_token": last.approval_token,
            "decision": "APPROVE",
            "reviewer": "ap-integration-reviewer",
        },
    )
    assert final_resp.status_code == 200
    assert repo.get_run("phase7-int-run").status == RunStatus.COMPLETED
    assert gateway.list_public_approvals(status=ApprovalStatus.PENDING) == []

    # Odoo source draft bills remain strictly untouched (still 5 draft bills in Odoo)
    assert len(odoo_client.get_draft_vendor_bills()) == 5
    assert repo.get_invoice_state(summary.issued_approvals[0].request.bill_id).state == (
        InvoiceState.REJECTED
    )
