"""Unit, security, and concurrency tests for the Phase 7 Human Approval Gateway."""

from __future__ import annotations

import json
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sentinel.approvals import (
    ApprovalConfigError,
    ApprovalDecision,
    ApprovalDecisionSubmission,
    ApprovalExpiredError,
    ApprovalGateway,
    ApprovalReplayError,
    ApprovalStaleInvoiceError,
    ApprovalStatus,
    ApprovalTokenError,
    create_approval_app,
)
from sentinel.models.odoo import (
    OdooPurchaseOrder,
    OdooPurchaseOrderLine,
    OdooVendor,
    OdooVendorBill,
    OdooVendorBillLine,
)
from sentinel.reconciliation import ReconciliationEngine
from sentinel.state import InvoiceState, RunStatus, StateRepository
from sentinel.workflow import InvoiceMonitoringWorkflow

SIGNING_SECRET = "test-only-hmac-signing-secret-at-least-32-chars"
API_TOKEN = "test-only-api-bearer-token-32-chars"


def _vendor() -> OdooVendor:
    return OdooVendor(
        id=8,
        name="Beacon Office & Tech",
        email="ap@beacon-tech.example",
        phone="+1-555-0102",
        vat="US100000002",
        ref="SEED-VEND-002",
        supplier_rank=1,
        active=True,
    )


def _pos() -> list[OdooPurchaseOrder]:
    return [
        OdooPurchaseOrder(
            id=1,
            name="PO-1",
            partner_id=8,
            partner_name="Beacon Office & Tech",
            state="purchase",
            currency_id=1,
            currency_name="USD",
            amount_untaxed=Decimal("500.00"),
            amount_tax=Decimal("0.00"),
            amount_total=Decimal("500.00"),
            lines=[
                OdooPurchaseOrderLine(
                    id=10,
                    order_id=1,
                    product_id=100,
                    product_name="Bearing",
                    name="Bearing",
                    product_qty=Decimal("10"),
                    qty_received=Decimal("0"),
                    qty_invoiced=Decimal("0"),
                    price_unit=Decimal("50.00"),
                    price_subtotal=Decimal("500.00"),
                    price_total=Decimal("500.00"),
                    currency_id=1,
                )
            ],
        ),
        OdooPurchaseOrder(
            id=2,
            name="PO-2",
            partner_id=8,
            partner_name="Beacon Office & Tech",
            state="purchase",
            currency_id=1,
            currency_name="USD",
            amount_untaxed=Decimal("480.00"),
            amount_tax=Decimal("0.00"),
            amount_total=Decimal("480.00"),
            lines=[
                OdooPurchaseOrderLine(
                    id=20,
                    order_id=2,
                    product_id=200,
                    product_name="Toner",
                    name="Toner",
                    product_qty=Decimal("4"),
                    qty_received=Decimal("0"),
                    qty_invoiced=Decimal("0"),
                    price_unit=Decimal("120.00"),
                    price_subtotal=Decimal("480.00"),
                    price_total=Decimal("480.00"),
                    currency_id=1,
                )
            ],
        ),
    ]


def _bill(
    *,
    bill_id: int,
    ref: str,
    origin: str | None,
    po_line_id: int | None,
    product_id: int,
    qty: str,
    price: str,
    write_date: datetime | None = None,
) -> OdooVendorBill:
    q = Decimal(qty)
    p = Decimal(price)
    total = q * p
    return OdooVendorBill(
        id=bill_id,
        name=None,
        move_type="in_invoice",
        state="draft",
        ref=ref,
        invoice_origin=origin,
        partner_id=8,
        partner_name="Beacon Office & Tech",
        invoice_date=date(2026, 12, 1),
        write_date=write_date or datetime(2026, 12, 3, 10, 0, 0, tzinfo=UTC),
        currency_id=1,
        currency_name="USD",
        amount_untaxed=total,
        amount_tax=Decimal("0.00"),
        amount_total=total,
        amount_residual=total,
        lines=[
            OdooVendorBillLine(
                id=bill_id * 10,
                move_id=bill_id,
                product_id=product_id,
                product_name=f"Prod {product_id}",
                name=f"Line {bill_id}",
                quantity=q,
                price_unit=p,
                discount=Decimal("0"),
                price_subtotal=total,
                price_total=total,
                purchase_line_id=po_line_id,
                currency_id=1,
            )
        ],
    )


class _OdooStub:
    def __init__(self, bills: list[OdooVendorBill], pos: list[OdooPurchaseOrder]) -> None:
        self._bills = bills
        self._pos = pos

    def get_draft_vendor_bills(self, **_: Any) -> list[OdooVendorBill]:
        return list(self._bills)

    def get_purchase_orders(self) -> list[OdooPurchaseOrder]:
        return list(self._pos)

    def get_vendors(self, **_: Any) -> list[OdooVendor]:
        return [_vendor()]


def _matched_and_mismatch_bills() -> list[OdooVendorBill]:
    return [
        _bill(
            bill_id=1,
            ref="BILL-MATCH-1",
            origin="PO-1",
            po_line_id=10,
            product_id=100,
            qty="10",
            price="50.00",
        ),
        _bill(
            bill_id=2,
            ref="BILL-MISMATCH-2",
            origin="PO-2",
            po_line_id=20,
            product_id=200,
            qty="4",
            price="145.00",
        ),
    ]


def test_valid_approval_and_workflow_resumption_via_fastapi(tmp_path: Path) -> None:
    repo = StateRepository(tmp_path / "apr_valid.db")
    gateway = ApprovalGateway(state_repo=repo, signing_secret=SIGNING_SECRET)
    wf = InvoiceMonitoringWorkflow(
        odoo_client=_OdooStub(_matched_and_mismatch_bills(), _pos()),  # type: ignore[arg-type]
        reconciliation_engine=ReconciliationEngine(),
        state_repo=repo,
        approval_gateway=gateway,
    )

    summary = wf.run(run_id="run-apr-1")
    assert summary.run_status == RunStatus.AWAITING_APPROVAL
    assert len(summary.issued_approvals) == 1
    assert repo.get_invoice_state(1).state == InvoiceState.RECONCILED
    assert repo.get_invoice_state(2).state == InvoiceState.AWAITING_APPROVAL

    issued = summary.issued_approvals[0]
    approval_id = issued.request.approval_id
    app = create_approval_app(gateway, api_token=API_TOKEN)
    client = TestClient(app)
    headers = {"Authorization": f"Bearer {API_TOKEN}"}

    list_resp = client.get("/approvals", params={"status": "PENDING"}, headers=headers)
    assert list_resp.status_code == 200
    items = list_resp.json()
    assert len(items) == 1
    body_text = json.dumps(items)
    assert SIGNING_SECRET not in body_text
    assert issued.approval_token not in body_text
    assert "token_jti" not in body_text
    assert "token_hash" not in body_text
    assert "Beacon Office & Tech" not in body_text

    dec_resp = client.post(
        f"/approvals/{approval_id}/decision",
        headers=headers,
        json={
            "approval_token": issued.approval_token,
            "decision": "APPROVE",
            "reviewer": "ap-manager-1",
            "comment": "Approved after vendor confirmed rate.",
        },
    )
    assert dec_resp.status_code == 200
    dec_body = dec_resp.json()
    assert dec_body["status"] == "APPROVED"
    assert dec_body["decided_by"] == "ap-manager-1"

    assert repo.get_invoice_state(2).state == InvoiceState.APPROVED
    assert repo.get_run("run-apr-1").status == RunStatus.COMPLETED
    event_types = [e.event_type for e in repo.list_workflow_events(run_id="run-apr-1")]
    assert "APPROVAL_REQUESTED" in event_types
    assert "APPROVAL_APPROVED" in event_types
    assert "RUN_COMPLETED" in event_types


def test_rejection_and_unauthorized_or_forged_requests(tmp_path: Path) -> None:
    with pytest.raises(ApprovalConfigError):
        ApprovalGateway(state_repo=StateRepository(tmp_path / "weak.db"), signing_secret="short")

    repo = StateRepository(tmp_path / "apr_rej.db")
    gateway = ApprovalGateway(state_repo=repo, signing_secret=SIGNING_SECRET)
    wf = InvoiceMonitoringWorkflow(
        odoo_client=_OdooStub([_matched_and_mismatch_bills()[1]], _pos()),  # type: ignore[arg-type]
        reconciliation_engine=ReconciliationEngine(),
        state_repo=repo,
        approval_gateway=gateway,
    )
    summary = wf.run(run_id="run-rej-1")
    issued = summary.issued_approvals[0]
    app = create_approval_app(gateway, api_token=API_TOKEN)
    client = TestClient(app)

    # Unauthorized HTTP requests rejected
    assert client.get("/approvals").status_code == 401
    assert client.get("/approvals", headers={"Authorization": "Bearer wrong"}).status_code == 401

    # Client cannot inject status/amount fields
    bad_payload = client.post(
        f"/approvals/{issued.request.approval_id}/decision",
        headers={"Authorization": f"Bearer {API_TOKEN}"},
        json={
            "approval_token": issued.approval_token,
            "decision": "APPROVE",
            "reviewer": "attacker",
            "status": "APPROVED",
        },
    )
    assert bad_payload.status_code == 422

    # Valid rejection completes workflow safely
    rej_resp = client.post(
        f"/approvals/{issued.request.approval_id}/decision",
        headers={"Authorization": f"Bearer {API_TOKEN}"},
        json={
            "approval_token": issued.approval_token,
            "decision": "REJECT",
            "reviewer": "ap-lead",
            "comment": "Overbilled price rejected.",
        },
    )
    assert rej_resp.status_code == 200
    assert rej_resp.json()["status"] == "REJECTED"
    assert repo.get_invoice_state(2).state == InvoiceState.REJECTED
    assert repo.get_run("run-rej-1").status == RunStatus.COMPLETED


def test_signature_tampering_replay_and_cross_approval_rejection(tmp_path: Path) -> None:
    repo = StateRepository(tmp_path / "apr_tamper.db")
    gateway = ApprovalGateway(state_repo=repo, signing_secret=SIGNING_SECRET)
    bills = [
        _bill(
            bill_id=10,
            ref="BILL-10",
            origin="PO-2",
            po_line_id=20,
            product_id=200,
            qty="4",
            price="145.00",
        ),
        _bill(
            bill_id=11,
            ref="BILL-11",
            origin="PO-2",
            po_line_id=20,
            product_id=200,
            qty="4",
            price="155.00",
        ),
    ]
    wf = InvoiceMonitoringWorkflow(
        odoo_client=_OdooStub(bills, _pos()),  # type: ignore[arg-type]
        reconciliation_engine=ReconciliationEngine(),
        state_repo=repo,
        approval_gateway=gateway,
    )
    summary = wf.run(run_id="run-tamper")
    apr_a, apr_b = summary.issued_approvals[0], summary.issued_approvals[1]

    app = create_approval_app(gateway, api_token=API_TOKEN)
    client = TestClient(app)
    headers = {"Authorization": f"Bearer {API_TOKEN}"}

    # 1. Tampered signature
    tampered = apr_a.approval_token[:-1] + ("A" if apr_a.approval_token[-1] != "A" else "B")
    r_tamper = client.post(
        f"/approvals/{apr_a.request.approval_id}/decision",
        headers=headers,
        json={"approval_token": tampered, "decision": "APPROVE", "reviewer": "ap-1"},
    )
    assert r_tamper.status_code == 403

    # 2. Cross-approval token swap
    r_swap = client.post(
        f"/approvals/{apr_b.request.approval_id}/decision",
        headers=headers,
        json={"approval_token": apr_a.approval_token, "decision": "APPROVE", "reviewer": "ap-1"},
    )
    assert r_swap.status_code == 403

    # 3. Valid single-use decision succeeds once, replay fails with 409
    r_ok = client.post(
        f"/approvals/{apr_a.request.approval_id}/decision",
        headers=headers,
        json={"approval_token": apr_a.approval_token, "decision": "APPROVE", "reviewer": "ap-1"},
    )
    assert r_ok.status_code == 200
    r_replay = client.post(
        f"/approvals/{apr_a.request.approval_id}/decision",
        headers=headers,
        json={"approval_token": apr_a.approval_token, "decision": "APPROVE", "reviewer": "ap-1"},
    )
    assert r_replay.status_code == 409


def test_expiry_marks_expired_and_rejects_decision(tmp_path: Path) -> None:
    clock = [datetime(2026, 12, 3, 12, 0, 0, tzinfo=UTC)]
    repo = StateRepository(tmp_path / "apr_exp.db")
    gateway = ApprovalGateway(
        state_repo=repo,
        signing_secret=SIGNING_SECRET,
        default_ttl_seconds=300,
        now_fn=lambda: clock[0],
    )
    wf = InvoiceMonitoringWorkflow(
        odoo_client=_OdooStub([_matched_and_mismatch_bills()[1]], _pos()),  # type: ignore[arg-type]
        reconciliation_engine=ReconciliationEngine(),
        state_repo=repo,
        approval_gateway=gateway,
    )
    summary = wf.run(run_id="run-exp")
    issued = summary.issued_approvals[0]

    # Advance time past TTL
    clock[0] = clock[0] + timedelta(seconds=301)

    with pytest.raises(ApprovalExpiredError):
        gateway.submit_decision(
            issued.request.approval_id,
            ApprovalDecisionSubmission(
                approval_token=issued.approval_token,
                decision=ApprovalDecision.APPROVE,
                reviewer="ap-1",
            ),
        )

    # Also test sweep method on another expired approval
    clock[0] = datetime(2026, 12, 3, 12, 0, 0, tzinfo=UTC)
    assert repo.get_approval_request(issued.request.approval_id).status == ApprovalStatus.PENDING
    clock[0] = clock[0] + timedelta(seconds=301)
    swept = gateway.expire_stale_approvals()
    assert issued.request.approval_id in swept
    assert repo.get_approval_request(issued.request.approval_id).status == ApprovalStatus.EXPIRED


def test_stale_invoice_version_rejects_old_approval(tmp_path: Path) -> None:
    repo = StateRepository(tmp_path / "apr_stale.db")
    gateway = ApprovalGateway(state_repo=repo, signing_secret=SIGNING_SECRET)
    bill_v1 = _matched_and_mismatch_bills()[1]
    wf = InvoiceMonitoringWorkflow(
        odoo_client=_OdooStub([bill_v1], _pos()),  # type: ignore[arg-type]
        reconciliation_engine=ReconciliationEngine(),
        state_repo=repo,
        approval_gateway=gateway,
    )
    summary = wf.run(run_id="run-stale")
    issued = summary.issued_approvals[0]

    # Simulate Odoo write_date changing after approval was issued
    bill_v2 = bill_v1.model_copy(
        update={"write_date": datetime(2026, 12, 4, 9, 0, 0, tzinfo=UTC)}
    )
    repo.register_or_refresh_invoice(bill_v2, run_id="run-stale")

    with pytest.raises(ApprovalStaleInvoiceError):
        gateway.submit_decision(
            issued.request.approval_id,
            ApprovalDecisionSubmission(
                approval_token=issued.approval_token,
                decision=ApprovalDecision.APPROVE,
                reviewer="ap-1",
            ),
        )


def test_concurrent_approval_decisions_allow_only_single_consumption(tmp_path: Path) -> None:
    db_path = tmp_path / "apr_concurrent.db"
    repo = StateRepository(db_path)
    gateway = ApprovalGateway(state_repo=repo, signing_secret=SIGNING_SECRET)
    wf = InvoiceMonitoringWorkflow(
        odoo_client=_OdooStub([_matched_and_mismatch_bills()[1]], _pos()),  # type: ignore[arg-type]
        reconciliation_engine=ReconciliationEngine(),
        state_repo=repo,
        approval_gateway=gateway,
    )
    summary = wf.run(run_id="run-conc")
    issued = summary.issued_approvals[0]

    workers = 8
    barrier = threading.Barrier(workers)

    def _try_approve(idx: int) -> str:
        worker_repo = StateRepository(db_path)
        worker_gw = ApprovalGateway(state_repo=worker_repo, signing_secret=SIGNING_SECRET)
        barrier.wait(timeout=10)
        try:
            worker_gw.submit_decision(
                issued.request.approval_id,
                ApprovalDecisionSubmission(
                    approval_token=issued.approval_token,
                    decision=ApprovalDecision.APPROVE,
                    reviewer=f"reviewer-{idx}",
                ),
                resume_workflow=False,
            )
            return "OK"
        except ApprovalReplayError:
            return "REPLAY"

    with ThreadPoolExecutor(max_workers=workers) as pool:
        outcomes = list(pool.map(_try_approve, range(workers)))

    assert outcomes.count("OK") == 1
    assert outcomes.count("REPLAY") == workers - 1


def test_pending_approvals_survive_restart_and_resume_workflow(tmp_path: Path) -> None:
    db_path = tmp_path / "apr_restart.db"
    repo1 = StateRepository(db_path)
    gw1 = ApprovalGateway(state_repo=repo1, signing_secret=SIGNING_SECRET)
    wf1 = InvoiceMonitoringWorkflow(
        odoo_client=_OdooStub([_matched_and_mismatch_bills()[1]], _pos()),  # type: ignore[arg-type]
        reconciliation_engine=ReconciliationEngine(),
        state_repo=repo1,
        approval_gateway=gw1,
    )
    summary1 = wf1.run(run_id="run-restart")
    assert summary1.run_status == RunStatus.AWAITING_APPROVAL
    issued = summary1.issued_approvals[0]

    # Simulate full Sentinel process restart with fresh repo, gateway, and workflow
    repo2 = StateRepository(db_path)
    gw2 = ApprovalGateway(state_repo=repo2, signing_secret=SIGNING_SECRET)
    wf2 = InvoiceMonitoringWorkflow(
        odoo_client=_OdooStub([_matched_and_mismatch_bills()[1]], _pos()),  # type: ignore[arg-type]
        reconciliation_engine=ReconciliationEngine(),
        state_repo=repo2,
        approval_gateway=gw2,
    )
    pending = gw2.list_public_approvals(status=ApprovalStatus.PENDING)
    assert len(pending) == 1
    assert pending[0].approval_id == issued.request.approval_id

    decided = gw2.submit_decision(
        issued.request.approval_id,
        ApprovalDecisionSubmission(
            approval_token=issued.approval_token,
            decision=ApprovalDecision.APPROVE,
            reviewer="ap-after-restart",
        ),
    )
    assert decided.status == ApprovalStatus.APPROVED
    assert repo2.get_run("run-restart").status == RunStatus.COMPLETED
    assert wf2.resume_after_approval("run-restart").run_status == RunStatus.COMPLETED
    with pytest.raises(ApprovalTokenError):
        gw2.submit_decision(
            "wrong-id",
            ApprovalDecisionSubmission(
                approval_token="invalid.token_signature_payload",
                decision=ApprovalDecision.APPROVE,
                reviewer="ap",
            ),
        )
