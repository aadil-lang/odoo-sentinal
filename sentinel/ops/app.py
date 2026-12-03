"""FastAPI operational service combining health, readiness, metrics, and approvals."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from fastapi import Depends, FastAPI, status
from fastapi.responses import JSONResponse

from sentinel.approvals.api import build_bearer_auth_dependency, create_approval_router
from sentinel.approvals.gateway import ApprovalGateway
from sentinel.integrations.odoo_rpc import OdooRPCClient
from sentinel.ops.metrics import MetricsSnapshot, OperationalMetrics
from sentinel.ops.scheduler import AutonomousScheduler
from sentinel.state.repository import StateRepository


def create_sentinel_app(
    *,
    state_repo: StateRepository,
    odoo_client: OdooRPCClient,
    metrics: OperationalMetrics,
    approval_gateway: ApprovalGateway,
    api_token: str,
    scheduler: AutonomousScheduler | None = None,
    manage_scheduler_lifespan: bool = True,
) -> FastAPI:
    """Build the unified Sentinel HTTP service with health, readiness, metrics, and approvals."""
    require_bearer_auth = build_bearer_auth_dependency(api_token)

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        if manage_scheduler_lifespan and scheduler is not None:
            scheduler.start()
        try:
            yield
        finally:
            if manage_scheduler_lifespan and scheduler is not None:
                scheduler.stop()

    app = FastAPI(
        title="OdooSentinel Operations & Approval Gateway",
        version="0.1.0",
        docs_url=None,
        redoc_url=None,
        lifespan=lifespan,
    )

    @app.get("/healthz")
    def healthz() -> JSONResponse:
        try:
            pragmas = state_repo.get_pragmas()
            sqlite_ok = pragmas.get("foreign_keys") == 1
        except Exception:
            sqlite_ok = False
        code = status.HTTP_200_OK if sqlite_ok else status.HTTP_503_SERVICE_UNAVAILABLE
        return JSONResponse(
            status_code=code,
            content={
                "status": "ok" if sqlite_ok else "degraded",
                "service": "odoosentinel",
                "sqlite": "ok" if sqlite_ok else "error",
            },
        )

    @app.get("/readyz")
    def readyz() -> JSONResponse:
        sqlite_ok = False
        try:
            pragmas = state_repo.get_pragmas()
            sqlite_ok = pragmas.get("foreign_keys") == 1
        except Exception:
            sqlite_ok = False

        odoo_ok = False
        odoo_version: str | None = None
        try:
            health = odoo_client.health_check(verify_auth=True)
            odoo_ok = health.ok and health.authenticated
            odoo_version = health.server_version
        except Exception:
            odoo_ok = False

        ready = sqlite_ok and odoo_ok
        code = status.HTTP_200_OK if ready else status.HTTP_503_SERVICE_UNAVAILABLE
        payload: dict[str, Any] = {
            "status": "ready" if ready else "not_ready",
            "sqlite": "ok" if sqlite_ok else "error",
            "odoo": "ok" if odoo_ok else "unreachable",
            "odoo_version": odoo_version,
            "scheduler_running": scheduler.is_running if scheduler is not None else False,
        }
        return JSONResponse(status_code=code, content=payload)

    @app.get(
        "/metrics",
        response_model=MetricsSnapshot,
        dependencies=[Depends(require_bearer_auth)],
    )
    def get_metrics() -> MetricsSnapshot:
        return metrics.snapshot(state_repo)

    app.include_router(create_approval_router(approval_gateway, api_token=api_token))
    return app
