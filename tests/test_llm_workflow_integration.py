"""Docker-backed integration test for LangGraph workflow + PrivacyShield + LLM reasoning."""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest
from langgraph.checkpoint.memory import InMemorySaver
from sentinel.config import get_odoo_settings
from sentinel.integrations.odoo_rpc import OdooRPCClient
from sentinel.llm import InvoiceReasoningService, OpenAICompatibleProvider
from sentinel.reconciliation import ReconciliationEngine
from sentinel.state import RunStatus, StateRepository
from sentinel.workflow import InvoiceMonitoringWorkflow

pytestmark = pytest.mark.integration


def test_workflow_with_llm_reasoning_against_live_odoo(tmp_path: Path) -> None:
    captured_requests: list[str] = []

    def mock_llm(request: httpx.Request) -> httpx.Response:
        raw_req = request.content.decode("utf-8")
        captured_requests.append(raw_req)
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "content": json.dumps(
                                {
                                    "explanation": (
                                        "Sanitized ERP triage explanation generated for bill."
                                    ),
                                    "priority": "HIGH",
                                    "recommended_action": "ESCALATE_MANUAL_REVIEW",
                                    "next_steps": [
                                        "Review discrepancy details in Odoo before approval."
                                    ],
                                }
                            )
                        }
                    }
                ]
            },
        )

    provider = OpenAICompatibleProvider(
        base_url="http://localhost:11434/v1",
        model="mock-integration-model",
        transport=httpx.MockTransport(mock_llm),
    )
    repo = StateRepository(tmp_path / "phase6_int.db")
    odoo_client = OdooRPCClient.from_settings(get_odoo_settings())
    wf = InvoiceMonitoringWorkflow(
        odoo_client=odoo_client,
        reconciliation_engine=ReconciliationEngine(),
        state_repo=repo,
        reasoning_service=InvoiceReasoningService(provider=provider),
        checkpointer=InMemorySaver(),
    )

    summary = wf.run(run_id="phase6-int-1")
    assert summary.run_status == RunStatus.COMPLETED
    assert len(summary.results) == 5
    assert len(summary.insights) == 5
    assert len(captured_requests) == 5

    # Live Odoo vendor PII must never appear in outbound LLM requests
    for sent in captured_requests:
        for pii in (
            "Acme Industrial Supplies",
            "Beacon Office & Tech",
            "Cascade Freight & Logistics",
            "billing@acme-industrial.example",
            "ap@beacon-tech.example",
            "invoices@cascade-freight.example",
            "US100000001",
            "US100000002",
            "US100000003",
        ):
            assert pii not in sent
