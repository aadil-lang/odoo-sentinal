"""Unit tests for Phase 8 autonomous operations, scheduler, health, budget, and logging."""

from __future__ import annotations

import json
import logging
import time
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from io import StringIO
from pathlib import Path
from typing import Any

import httpx
from fastapi.testclient import TestClient
from sentinel.approvals import ApprovalGateway, ApprovalStatus
from sentinel.llm import InvoiceReasoningService, LLMBudgetTracker, OpenAICompatibleProvider
from sentinel.models.odoo import (
    OdooHealthStatus,
    OdooPurchaseOrder,
    OdooPurchaseOrderLine,
    OdooVendor,
    OdooVendorBill,
    OdooVendorBillLine,
)
from sentinel.ops import (
    REDACTED,
    AutonomousScheduler,
    JsonRedactingFormatter,
    OperationalMetrics,
    create_sentinel_app,
    log_event,
)
from sentinel.reconciliation import ReconciliationEngine
from sentinel.state import RunStatus, StateRepository

SIGNING_SECRET = "ops-test-hmac-signing-secret-32-chars"
API_TOKEN = "ops-test-api-bearer-token-32-chars"


class _OdooOpsStub:
    def __init__(
        self,
        bills: list[OdooVendorBill],
        pos: list[OdooPurchaseOrder],
        *,
        healthy: bool = True,
    ) -> None:
        self._bills = bills
        self._pos = pos
        self.healthy = healthy

    def health_check(self, *, verify_auth: bool = True) -> OdooHealthStatus:
        if not self.healthy:
            return OdooHealthStatus(
                ok=False,
                url="http://secret-internal:8069",
                database="odoodb",
                authenticated=False,
                error="Unreachable",
            )
        return OdooHealthStatus(
            ok=True,
            url="http://localhost:8069",
            database="odoodb",
            server_version="18.0",
            protocol_version=1,
            authenticated=verify_auth,
            uid=2,
        )

    def get_draft_vendor_bills(self, **_: Any) -> list[OdooVendorBill]:
        return list(self._bills)

    def get_purchase_orders(self) -> list[OdooPurchaseOrder]:
        return list(self._pos)

    def get_vendors(self, **_: Any) -> list[OdooVendor]:
        return [
            OdooVendor(
                id=8,
                name="Beacon Office & Tech",
                email="ap@beacon-tech.example",
                phone="+1-555-0102",
                vat="US100000002",
                supplier_rank=1,
            )
        ]


def _sample_po() -> OdooPurchaseOrder:
    return OdooPurchaseOrder(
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
    )


def _sample_bill(bill_id: int = 2, price: str = "145.00") -> OdooVendorBill:
    p = Decimal(price)
    total = p * Decimal("4")
    return OdooVendorBill(
        id=bill_id,
        name=None,
        move_type="in_invoice",
        state="draft",
        ref=f"BILL-{bill_id}",
        invoice_origin="PO-2",
        partner_id=8,
        partner_name="Beacon Office & Tech",
        invoice_date=date(2026, 12, 1),
        write_date=datetime(2026, 12, 3, 10, 0, 0, tzinfo=UTC),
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
                product_id=200,
                product_name="Toner",
                name="Toner",
                quantity=Decimal("4"),
                price_unit=p,
                discount=Decimal("0"),
                price_subtotal=total,
                price_total=total,
                purchase_line_id=20,
                currency_id=1,
            )
        ],
    )


def test_scheduler_idempotency_and_graceful_shutdown(tmp_path: Path) -> None:
    from sentinel.workflow import InvoiceMonitoringWorkflow

    repo = StateRepository(tmp_path / "sched.db")
    metrics = OperationalMetrics()
    gateway = ApprovalGateway(state_repo=repo, signing_secret=SIGNING_SECRET)
    odoo = _OdooOpsStub([_sample_bill()], [_sample_po()])
    wf = InvoiceMonitoringWorkflow(
        odoo_client=odoo,  # type: ignore[arg-type]
        reconciliation_engine=ReconciliationEngine(),
        state_repo=repo,
        approval_gateway=gateway,
    )
    scheduler = AutonomousScheduler(
        workflow=wf,
        state_repo=repo,
        metrics=metrics,
        approval_gateway=gateway,
        poll_interval_seconds=0.2,
    )

    first = scheduler.run_tick(tick_idempotency_key="tick-key-1")
    second_same_key = scheduler.run_tick(tick_idempotency_key="tick-key-1")
    third_new_key = scheduler.run_tick(tick_idempotency_key="tick-key-2")

    assert first is not None and first.processed_bill_ids == [2]
    assert second_same_key is not None and second_same_key.run_id == first.run_id
    assert third_new_key is not None and third_new_key.processed_bill_ids == []
    assert len(repo.list_reconciliation_results()) == 1

    # Start background loop briefly and test graceful shutdown
    scheduler.start()
    time.sleep(0.15)
    assert scheduler.is_running is True
    scheduler.stop(timeout_seconds=5.0)
    assert scheduler.is_running is False
    assert repo.list_runs(statuses=[RunStatus.RUNNING]) == []


def test_scheduler_startup_recovery_and_expired_approvals(tmp_path: Path) -> None:
    from sentinel.workflow import InvoiceMonitoringWorkflow

    db_path = tmp_path / "recover.db"
    repo = StateRepository(db_path)
    # Create an interrupted RUNNING run and a past-due PENDING approval
    repo.create_run("stale-run", start_immediately=True)
    past_clock = datetime(2026, 12, 1, 0, 0, 0, tzinfo=UTC)
    gw_past = ApprovalGateway(
        state_repo=repo,
        signing_secret=SIGNING_SECRET,
        default_ttl_seconds=60,
        now_fn=lambda: past_clock,
    )
    wf_setup = InvoiceMonitoringWorkflow(
        odoo_client=_OdooOpsStub([_sample_bill()], [_sample_po()]),  # type: ignore[arg-type]
        reconciliation_engine=ReconciliationEngine(),
        state_repo=repo,
        approval_gateway=gw_past,
    )
    run_with_apr = wf_setup.run(run_id="run-expiring")
    apr_id = run_with_apr.issued_approvals[0].request.approval_id

    # Restart with current clock (approval expired) and recover stale-run
    repo2 = StateRepository(db_path)
    metrics = OperationalMetrics()
    gw_now = ApprovalGateway(
        state_repo=repo2,
        signing_secret=SIGNING_SECRET,
        now_fn=lambda: past_clock + timedelta(minutes=10),
    )
    wf2 = InvoiceMonitoringWorkflow(
        odoo_client=_OdooOpsStub([_sample_bill()], [_sample_po()]),  # type: ignore[arg-type]
        reconciliation_engine=ReconciliationEngine(),
        state_repo=repo2,
        approval_gateway=gw_now,
    )
    scheduler = AutonomousScheduler(
        workflow=wf2,
        state_repo=repo2,
        metrics=metrics,
        approval_gateway=gw_now,
    )
    resumed = scheduler.recover_on_startup()
    assert any(s.run_id == "stale-run" for s in resumed)
    assert repo2.get_run("stale-run").status == RunStatus.COMPLETED
    assert repo2.get_approval_request(apr_id).status == ApprovalStatus.EXPIRED
    snap = metrics.snapshot(repo2)
    assert snap.approvals_expired == 1
    assert snap.workflow_recovery_events >= 1


def test_health_readiness_and_metrics_endpoints(tmp_path: Path) -> None:
    from sentinel.workflow import InvoiceMonitoringWorkflow

    repo = StateRepository(tmp_path / "ops_http.db")
    metrics = OperationalMetrics()
    odoo = _OdooOpsStub([_sample_bill()], [_sample_po()], healthy=True)
    gateway = ApprovalGateway(state_repo=repo, signing_secret=SIGNING_SECRET)
    wf = InvoiceMonitoringWorkflow(
        odoo_client=odoo,  # type: ignore[arg-type]
        reconciliation_engine=ReconciliationEngine(),
        state_repo=repo,
        approval_gateway=gateway,
    )
    scheduler = AutonomousScheduler(
        workflow=wf,
        state_repo=repo,
        metrics=metrics,
        approval_gateway=gateway,
    )
    scheduler.run_tick()

    app = create_sentinel_app(
        state_repo=repo,
        odoo_client=odoo,  # type: ignore[arg-type]
        metrics=metrics,
        approval_gateway=gateway,
        api_token=API_TOKEN,
        scheduler=scheduler,
        manage_scheduler_lifespan=False,
    )
    client = TestClient(app)

    assert client.get("/healthz").status_code == 200
    ready_ok = client.get("/readyz")
    assert ready_ok.status_code == 200
    assert ready_ok.json()["odoo"] == "ok"

    # Metrics endpoint requires Bearer auth
    assert client.get("/metrics").status_code == 401
    m_resp = client.get("/metrics", headers={"Authorization": f"Bearer {API_TOKEN}"})
    assert m_resp.status_code == 200
    m_body = m_resp.json()
    assert m_body["invoices_discovered"] == 1
    assert m_body["invoices_reconciled"] == 1
    assert m_body["approvals_pending"] == 1
    assert m_body["classifications"] == {"PRICE_MISMATCH": 1}

    # Odoo becomes unreachable -> /healthz remains 200, /readyz returns 503 safely
    odoo.healthy = False
    assert client.get("/healthz").status_code == 200
    ready_down = client.get("/readyz")
    assert ready_down.status_code == 503
    assert "secret-internal" not in ready_down.text


def test_llm_budget_exhaustion_triggers_deterministic_fallback_and_persists(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "budget.db"
    repo = StateRepository(db_path)
    metrics = OperationalMetrics()
    budget = LLMBudgetTracker(
        daily_request_limit=1,
        daily_token_limit=500,
        state_repo=repo,
    )

    calls = 0

    def handler(_: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "content": json.dumps(
                                {
                                    "explanation": "Price variance of 25.00/unit detected.",
                                    "priority": "HIGH",
                                    "recommended_action": "VERIFY_PRICE_WITH_VENDOR",
                                    "next_steps": ["Confirm rate with vendor."],
                                }
                            )
                        }
                    }
                ],
                "usage": {
                    "prompt_tokens": 120,
                    "completion_tokens": 45,
                    "total_tokens": 165,
                },
            },
        )

    provider = OpenAICompatibleProvider(
        base_url="http://localhost:11434/v1",
        model="budget-model",
        max_tokens=200,
        transport=httpx.MockTransport(handler),
    )
    service = InvoiceReasoningService(
        provider=provider,
        max_tokens=200,
        budget_tracker=budget,
        metrics=metrics,
    )

    po = _sample_po()
    bill = _sample_bill()
    recon = ReconciliationEngine().reconcile_bill(bill, [po])

    first = service.explain(bill=bill, reconciliation=recon, purchase_orders=[po])
    assert first.source == "llm"
    assert calls == 1

    # Second call exceeds daily_request_limit=1 -> provider is NOT called, deterministic fallback
    second = service.explain(bill=bill, reconciliation=recon, purchase_orders=[po])
    assert second.source == "deterministic_fallback"
    assert "budget" in (second.fallback_reason or "").lower()
    assert calls == 1

    # Persisted budget survives repository/tracker restart
    budget_restarted = LLMBudgetTracker(
        daily_request_limit=1,
        daily_token_limit=500,
        state_repo=StateRepository(db_path),
    )
    assert budget_restarted.get_status().exhausted is True
    assert budget_restarted.can_consume() is False

    snap = metrics.snapshot(repo)
    assert snap.llm_requests == 1
    assert snap.llm_budget_fallbacks == 1
    assert snap.llm_total_tokens == 165


def test_structured_json_logging_redacts_secrets_and_pii() -> None:
    stream = StringIO()
    logger = logging.getLogger("sentinel.test.redaction")
    logger.setLevel(logging.INFO)
    logger.propagate = False
    logger.handlers.clear()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(JsonRedactingFormatter())
    logger.addHandler(handler)

    fake_signed_token = (
        "eyJhIjoiYmNkZWZnaGlqa2xtbm9wcXJzdHV2d3h5eiJ9."
        "abcdefghijklmnopqrstuvwxyz0123456"
    )
    log_event(
        logger,
        logging.INFO,
        (
            "Attempted auth with Bearer super-secret-api-token and "
            "password=my_pg_pw for ap@beacon-tech.example IBAN DE89 3704 0044 0532 0130 00 "
            f"token={fake_signed_token}"
        ),
        approval_token=fake_signed_token,
        signing_secret="do-not-log-signing-secret",
        api_key="sk-secret-key",
        email="billing@acme-industrial.example",
        partner_name="Acme Industrial Supplies",
        raw_prompt="SYSTEM SECRET PROMPT",
        bill_id=42,
    )

    raw_line = stream.getvalue().strip()
    parsed = json.loads(raw_line)
    assert parsed["fields"]["bill_id"] == 42
    assert parsed["fields"]["approval_token"] == REDACTED
    assert parsed["fields"]["signing_secret"] == REDACTED
    assert parsed["fields"]["api_key"] == REDACTED
    assert parsed["fields"]["email"] == REDACTED
    assert parsed["fields"]["partner_name"] == REDACTED
    assert parsed["fields"]["raw_prompt"] == REDACTED

    for secret in (
        "super-secret-api-token",
        "my_pg_pw",
        "ap@beacon-tech.example",
        "DE89 3704 0044 0532 0130 00",
        fake_signed_token,
        "do-not-log-signing-secret",
        "sk-secret-key",
        "billing@acme-industrial.example",
        "Acme Industrial Supplies",
        "SYSTEM SECRET PROMPT",
    ):
        assert secret not in raw_line
