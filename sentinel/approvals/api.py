"""FastAPI approval gateway endpoints with Bearer auth and strict response sanitization."""

from __future__ import annotations

import hmac
from typing import Annotated

from fastapi import APIRouter, Depends, FastAPI, Header, HTTPException, Query, status

from sentinel.approvals.gateway import ApprovalGateway
from sentinel.approvals.models import (
    ApprovalConfigError,
    ApprovalDecisionSubmission,
    ApprovalExpiredError,
    ApprovalNotFoundError,
    ApprovalPublicView,
    ApprovalReplayError,
    ApprovalStaleInvoiceError,
    ApprovalStatus,
    ApprovalTokenError,
    ApprovalUnauthorizedError,
)

MIN_API_TOKEN_LEN = 12


def build_bearer_auth_dependency(api_token: str):
    """Build a FastAPI Bearer authentication dependency using constant-time comparison."""
    if not isinstance(api_token, str) or len(api_token.strip()) < MIN_API_TOKEN_LEN:
        raise ApprovalConfigError(
            f"Approval API token must be at least {MIN_API_TOKEN_LEN} characters."
        )
    expected_token = api_token

    def require_bearer_auth(authorization: str | None = Header(default=None)) -> None:
        if not authorization or not authorization.startswith("Bearer "):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Missing or malformed authorization header.",
            )
        provided = authorization.removeprefix("Bearer ").strip()
        if not provided or not hmac.compare_digest(provided, expected_token):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid API credentials.",
            )

    return require_bearer_auth


def create_approval_router(
    gateway: ApprovalGateway,
    *,
    api_token: str,
) -> APIRouter:
    """Create an authenticated APIRouter for approval listing and decision submission."""
    require_bearer_auth = build_bearer_auth_dependency(api_token)
    router = APIRouter(dependencies=[Depends(require_bearer_auth)])

    @router.get("/approvals", response_model=list[ApprovalPublicView])
    def list_approvals(
        approval_status: Annotated[ApprovalStatus | None, Query(alias="status")] = None,
        run_id: Annotated[str | None, Query()] = None,
    ) -> list[ApprovalPublicView]:
        return gateway.list_public_approvals(status=approval_status, run_id=run_id)

    @router.get("/approvals/{approval_id}", response_model=ApprovalPublicView)
    def get_approval(approval_id: str) -> ApprovalPublicView:
        try:
            return gateway.get_public_approval(approval_id)
        except ApprovalNotFoundError as exc:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Approval request not found.",
            ) from exc

    @router.post("/approvals/{approval_id}/decision", response_model=ApprovalPublicView)
    def submit_decision(
        approval_id: str,
        submission: ApprovalDecisionSubmission,
    ) -> ApprovalPublicView:
        try:
            record = gateway.submit_decision(approval_id, submission)
            return ApprovalPublicView.from_record(record)
        except ApprovalNotFoundError as exc:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Approval request not found.",
            ) from exc
        except ApprovalUnauthorizedError as exc:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Unauthorized approval request.",
            ) from exc
        except ApprovalTokenError as exc:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Invalid or tampered approval token.",
            ) from exc
        except ApprovalExpiredError as exc:
            raise HTTPException(
                status_code=status.HTTP_410_GONE,
                detail="Approval request has expired.",
            ) from exc
        except (ApprovalReplayError, ApprovalStaleInvoiceError) as exc:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Approval conflict: already consumed or invoice changed.",
            ) from exc

    return router


def create_approval_app(
    gateway: ApprovalGateway,
    *,
    api_token: str,
) -> FastAPI:
    """Create the standalone authenticated FastAPI approval gateway application."""
    app = FastAPI(
        title="OdooSentinel Human Approval Gateway",
        version="0.1.0",
        docs_url=None,
        redoc_url=None,
    )
    app.include_router(create_approval_router(gateway, api_token=api_token))
    return app
