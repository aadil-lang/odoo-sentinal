"""Docker-backed integration tests for the LangGraph invoice-monitoring workflow."""

from __future__ import annotations

from pathlib import Path

import pytest
from langgraph.checkpoint.memory import InMemorySaver
from sentinel.config import get_odoo_settings
from sentinel.integrations.odoo_rpc import OdooRPCClient
from sentinel.reconciliation import ReconciliationEngine, ReconciliationStatus
from sentinel.state import InvoiceState, RunStatus, StateRepository
from sentinel.workflow import InvoiceMonitoringWorkflow

pytestmark = pytest.mark.integration


def test_workflow_integration_processes_seeded_odoo_and_avoids_duplicates_on_rerun(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "workflow_integration.db"
    odoo_client = OdooRPCClient.from_settings(get_odoo_settings())
    engine = ReconciliationEngine()

    repo1 = StateRepository(db_path)
    wf1 = InvoiceMonitoringWorkflow(
        odoo_client=odoo_client,
        reconciliation_engine=engine,
        state_repo=repo1,
        checkpointer=InMemorySaver(),
    )

    first = wf1.run(run_id="int-run-1")
    assert first.run_status == RunStatus.COMPLETED
    assert len(first.discovered_bill_ids) == 5
    assert len(first.processed_bill_ids) == 5
    assert first.skipped_bill_ids == []
    assert first.failed_bill_ids == []
    assert first.checkpoint_advanced is True

    statuses = {r.status for r in first.results}
    assert statuses == {
        ReconciliationStatus.MATCHED,
        ReconciliationStatus.PRICE_MISMATCH,
        ReconciliationStatus.QUANTITY_MISMATCH,
        ReconciliationStatus.DUPLICATE,
        ReconciliationStatus.UNMATCHED,
    }
    for bill_id in first.discovered_bill_ids:
        assert repo1.get_invoice_state(bill_id).state == InvoiceState.RECONCILED

    # Simulate process restart on the same SQLite database and rerun
    repo2 = StateRepository(db_path)
    wf2 = InvoiceMonitoringWorkflow(
        odoo_client=odoo_client,
        reconciliation_engine=engine,
        state_repo=repo2,
        checkpointer=InMemorySaver(),
    )
    second = wf2.run(run_id="int-run-2")
    assert second.run_status == RunStatus.COMPLETED
    assert second.processed_bill_ids == []
    assert sorted(second.skipped_bill_ids) == sorted(first.discovered_bill_ids)
    assert second.checkpoint_advanced is False
    assert len(repo2.list_reconciliation_results()) == 5
