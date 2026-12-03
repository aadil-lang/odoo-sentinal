"""Autonomous container entrypoint running Sentinel scheduler + FastAPI gateway."""

from __future__ import annotations

import logging

import uvicorn

from sentinel.approvals.gateway import ApprovalGateway
from sentinel.config import (
    get_approval_settings,
    get_llm_settings,
    get_odoo_settings,
    get_ops_settings,
    get_state_settings,
)
from sentinel.integrations.odoo_rpc import OdooRPCClient
from sentinel.llm.budget import LLMBudgetTracker
from sentinel.llm.service import InvoiceReasoningService
from sentinel.ops.app import create_sentinel_app
from sentinel.ops.logging import configure_json_logging, log_event
from sentinel.ops.metrics import OperationalMetrics
from sentinel.ops.scheduler import AutonomousScheduler
from sentinel.reconciliation.engine import ReconciliationEngine
from sentinel.state.repository import StateRepository
from sentinel.workflow.orchestrator import InvoiceMonitoringWorkflow


def build_runtime_app():
    """Wire all Sentinel subsystems from environment settings."""
    odoo_settings = get_odoo_settings()
    state_settings = get_state_settings()
    llm_settings = get_llm_settings()
    approval_settings = get_approval_settings()
    ops_settings = get_ops_settings()

    logger = configure_json_logging(ops_settings.log_level)
    state_repo = StateRepository(state_settings.state_db_path)
    odoo_client = OdooRPCClient.from_settings(odoo_settings)
    metrics = OperationalMetrics()

    budget_tracker = LLMBudgetTracker(
        daily_request_limit=llm_settings.llm_daily_request_limit,
        daily_token_limit=llm_settings.llm_daily_token_limit,
        state_repo=state_repo,
    )
    reasoning_service = InvoiceReasoningService.from_settings(
        llm_settings,
        budget_tracker=budget_tracker,
        metrics=metrics,
    )
    approval_gateway = ApprovalGateway(
        state_repo=state_repo,
        signing_secret=approval_settings.approval_signing_secret,
        default_ttl_seconds=approval_settings.approval_ttl_seconds,
    )
    workflow = InvoiceMonitoringWorkflow(
        odoo_client=odoo_client,
        reconciliation_engine=ReconciliationEngine(),
        state_repo=state_repo,
        reasoning_service=reasoning_service,
        approval_gateway=approval_gateway,
    )
    scheduler = AutonomousScheduler(
        workflow=workflow,
        state_repo=state_repo,
        metrics=metrics,
        approval_gateway=approval_gateway,
        poll_interval_seconds=ops_settings.poll_interval_seconds,
    )
    app = create_sentinel_app(
        state_repo=state_repo,
        odoo_client=odoo_client,
        metrics=metrics,
        approval_gateway=approval_gateway,
        api_token=approval_settings.approval_api_token,
        scheduler=scheduler,
        manage_scheduler_lifespan=True,
    )
    log_event(
        logger,
        logging.INFO,
        "OdooSentinel runtime initialized",
        poll_interval_seconds=ops_settings.poll_interval_seconds,
        llm_enabled=llm_settings.llm_enabled,
    )
    return app, ops_settings


def main() -> None:
    """Run the autonomous Sentinel HTTP & scheduler service."""
    app, ops_settings = build_runtime_app()
    uvicorn.run(
        app,
        host=ops_settings.host,
        port=ops_settings.port,
        log_config=None,
    )


if __name__ == "__main__":
    main()
