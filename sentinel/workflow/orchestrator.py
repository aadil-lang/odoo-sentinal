"""LangGraph invoice-monitoring workflow orchestrator."""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.graph import END, START, StateGraph

from sentinel.approvals.gateway import ApprovalGateway, requires_human_approval
from sentinel.approvals.models import (
    ApprovalPublicView,
    ApprovalStatus,
    IssuedApprovalRequest,
)
from sentinel.exceptions import OdooSentinelError
from sentinel.integrations.odoo_rpc import OdooRPCClient
from sentinel.llm.service import InvoiceReasoningService, deterministic_fallback
from sentinel.models.odoo import OdooPurchaseOrder, OdooVendor, OdooVendorBill
from sentinel.reconciliation.engine import ReconciliationEngine
from sentinel.reconciliation.models import BillReconciliationResult
from sentinel.state.models import (
    InvoiceState,
    RunStatus,
    ensure_utc,
    make_invoice_idempotency_key,
)
from sentinel.state.repository import StateRepository
from sentinel.workflow.state import WorkflowExecutionSummary, WorkflowGraphState


@dataclass
class _RunRuntimeContext:
    """Ephemeral in-memory objects for a single execution (kept out of graph checkpoints)."""

    bills_by_id: dict[int, OdooVendorBill] = field(default_factory=dict)
    ordered_bills: list[OdooVendorBill] = field(default_factory=list)
    purchase_orders: list[OdooPurchaseOrder] = field(default_factory=list)
    vendors_by_id: dict[int, OdooVendor] = field(default_factory=dict)
    prior_stub_bills: list[OdooVendorBill] = field(default_factory=list)
    pending_results: dict[int, BillReconciliationResult] = field(default_factory=dict)
    persisted_results: list[BillReconciliationResult] = field(default_factory=list)
    last_persisted_bill_id: int | None = None
    last_persisted_idem_key: str | None = None
    issued_approvals: list[IssuedApprovalRequest] = field(default_factory=list)
    completed_steps: set[str] = field(default_factory=set)


class InvoiceMonitoringWorkflow:
    """Coordinates OdooRPCClient, ReconciliationEngine, and StateRepository via LangGraph."""

    def __init__(
        self,
        *,
        odoo_client: OdooRPCClient,
        reconciliation_engine: ReconciliationEngine,
        state_repo: StateRepository,
        reasoning_service: InvoiceReasoningService | None = None,
        approval_gateway: ApprovalGateway | None = None,
        source_name: str = "odoo_draft_vendor_bills",
        checkpointer: BaseCheckpointSaver[Any] | None = None,
    ) -> None:
        self.odoo_client = odoo_client
        self.reconciliation_engine = reconciliation_engine
        self.state_repo = state_repo
        self.reasoning_service = reasoning_service
        self.approval_gateway = approval_gateway
        if self.approval_gateway is not None:
            self.approval_gateway.set_decision_callback(self.resume_after_approval)
        self.source_name = source_name
        self.checkpointer = checkpointer
        self._contexts: dict[str, _RunRuntimeContext] = {}
        self.graph = self._build_graph()

    def _build_graph(self) -> Any:
        builder: StateGraph[WorkflowGraphState] = StateGraph(WorkflowGraphState)
        builder.add_node("discover_invoices", self._node_discover_invoices)
        builder.add_node("register_invoices", self._node_register_invoices)
        builder.add_node("claim_invoice", self._node_claim_invoice)
        builder.add_node("reconcile_invoice", self._node_reconcile_invoice)
        builder.add_node("persist_result", self._node_persist_result)
        builder.add_node("reason_invoice", self._node_reason_invoice)
        builder.add_node("finalize_run", self._node_finalize_run)

        builder.add_edge(START, "discover_invoices")
        builder.add_conditional_edges(
            "discover_invoices",
            self._route_after_discover,
            {
                "register_invoices": "register_invoices",
                "finalize_run": "finalize_run",
            },
        )
        builder.add_conditional_edges(
            "register_invoices",
            self._route_next_invoice,
            {
                "claim_invoice": "claim_invoice",
                "finalize_run": "finalize_run",
            },
        )
        builder.add_conditional_edges(
            "claim_invoice",
            self._route_after_claim,
            {
                "reconcile_invoice": "reconcile_invoice",
                "claim_invoice": "claim_invoice",
                "finalize_run": "finalize_run",
            },
        )
        builder.add_conditional_edges(
            "reconcile_invoice",
            self._route_after_reconcile,
            {
                "persist_result": "persist_result",
                "claim_invoice": "claim_invoice",
                "finalize_run": "finalize_run",
            },
        )
        builder.add_conditional_edges(
            "persist_result",
            self._route_after_persist,
            {
                "reason_invoice": "reason_invoice",
                "claim_invoice": "claim_invoice",
                "finalize_run": "finalize_run",
            },
        )
        builder.add_conditional_edges(
            "reason_invoice",
            self._route_next_invoice,
            {
                "claim_invoice": "claim_invoice",
                "finalize_run": "finalize_run",
            },
        )
        builder.add_edge("finalize_run", END)

        return builder.compile(checkpointer=self.checkpointer)

    def _get_context(self, run_id: str) -> _RunRuntimeContext:
        return self._contexts[run_id]

    def _node_discover_invoices(self, state: WorkflowGraphState) -> dict[str, Any]:
        run_id = state["run_id"]
        ctx = self._get_context(run_id)
        checkpoint = self.state_repo.get_polling_checkpoint(self.source_name)
        since_dt = checkpoint.last_write_date if checkpoint is not None else None
        checkpoint_since = ensure_utc(since_dt).isoformat() if since_dt is not None else None

        try:
            bills = self.odoo_client.get_draft_vendor_bills(since_write_date=since_dt)
            ordered_bills = sorted(
                bills,
                key=lambda b: (b.invoice_date or date.max, b.id),
            )
            purchase_orders = self._load_relevant_purchase_orders(ordered_bills)
            vendors_by_id = self._load_relevant_vendors(ordered_bills)
        except OdooSentinelError as exc:
            return {
                "checkpoint_since": checkpoint_since,
                "discovery_failed": True,
                "run_status": RunStatus.FAILED.value,
                "error_message": f"Odoo discovery failed: {exc}",
            }

        ctx.ordered_bills = ordered_bills
        ctx.bills_by_id = {b.id: b for b in ordered_bills}
        ctx.purchase_orders = purchase_orders
        ctx.vendors_by_id = vendors_by_id
        ctx.prior_stub_bills = self._build_prior_stub_bills(exclude_ids=set(ctx.bills_by_id))

        write_dates = [ensure_utc(b.write_date) for b in ordered_bills if b.write_date is not None]
        max_wd = max(write_dates).isoformat() if write_dates else None

        self.state_repo.mark_step_completed(
            run_id,
            "discover_invoices",
            {"discovered_count": len(ordered_bills), "checkpoint_since": checkpoint_since},
        )
        return {
            "checkpoint_since": checkpoint_since,
            "discovery_failed": False,
            "candidate_bill_ids": [b.id for b in ordered_bills],
            "max_observed_write_date": max_wd,
        }

    def _load_relevant_purchase_orders(
        self,
        bills: list[OdooVendorBill],
    ) -> list[OdooPurchaseOrder]:
        if not bills:
            return []
        return self.odoo_client.get_purchase_orders()

    def _load_relevant_vendors(
        self,
        bills: list[OdooVendorBill],
    ) -> dict[int, OdooVendor]:
        if not bills or (self.reasoning_service is None and self.approval_gateway is None):
            return {}
        if hasattr(self.odoo_client, "get_vendors"):
            return {v.id: v for v in self.odoo_client.get_vendors(only_suppliers=False)}
        return {}

    def _build_prior_stub_bills(self, *, exclude_ids: set[int]) -> list[OdooVendorBill]:
        """Build lightweight historical bill stubs from persisted results for duplicate checks."""
        prior_results = self.state_repo.list_reconciliation_results()
        stubs: list[OdooVendorBill] = []
        seen_ids: set[int] = set(exclude_ids)
        for res in prior_results:
            if res.bill_id in seen_ids:
                continue
            seen_ids.add(res.bill_id)
            stubs.append(
                OdooVendorBill(
                    id=res.bill_id,
                    name=None,
                    move_type="in_invoice",
                    state="draft",
                    ref=res.bill_ref,
                    partner_id=res.partner_id,
                    partner_name=res.partner_name,
                    amount_untaxed=res.bill_amount_total,
                    amount_tax=Decimal("0"),
                    amount_total=res.bill_amount_total,
                    amount_residual=res.bill_amount_total,
                )
            )
        return stubs

    def _node_register_invoices(self, state: WorkflowGraphState) -> dict[str, Any]:
        run_id = state["run_id"]
        ctx = self._get_context(run_id)
        eligible: list[int] = []
        skipped: list[int] = list(state["skipped_bill_ids"])

        for bill_id in state["candidate_bill_ids"]:
            bill = ctx.bills_by_id[bill_id]
            inv_record = self.state_repo.register_or_refresh_invoice(bill, run_id=run_id)
            step_name = f"reconcile_bill:{bill_id}"
            if inv_record.state in (InvoiceState.RECONCILED, InvoiceState.SKIPPED) or (
                step_name in ctx.completed_steps and inv_record.state != InvoiceState.DISCOVERED
            ):
                if bill_id not in skipped:
                    skipped.append(bill_id)
                continue
            eligible.append(bill_id)

        self.state_repo.mark_step_completed(
            run_id,
            "register_invoices",
            {"eligible_count": len(eligible), "skipped_count": len(skipped)},
        )
        return {
            "eligible_bill_ids": eligible,
            "skipped_bill_ids": skipped,
            "current_index": 0,
        }

    def _node_claim_invoice(self, state: WorkflowGraphState) -> dict[str, Any]:
        run_id = state["run_id"]
        ctx = self._get_context(run_id)
        idx = state["current_index"]
        bill_id = state["eligible_bill_ids"][idx]
        bill = ctx.bills_by_id[bill_id]
        idem_key = make_invoice_idempotency_key(bill.id, bill.write_date)

        claim = self.state_repo.claim_invoice(
            bill_id,
            run_id,
            idem_key,
            partner_id=bill.partner_id,
            bill_ref=bill.ref,
            write_date=bill.write_date,
        )
        if not claim.claimed:
            skipped = [*state["skipped_bill_ids"], bill_id]
            return {
                "current_bill_id": bill_id,
                "current_idempotency_key": idem_key,
                "current_claimed": False,
                "current_reconciled": False,
                "current_reconciliation_status": None,
                "current_error": None,
                "skipped_bill_ids": skipped,
                "current_index": idx + 1,
            }

        return {
            "current_bill_id": bill_id,
            "current_idempotency_key": idem_key,
            "current_claimed": True,
            "current_reconciled": False,
            "current_reconciliation_status": None,
            "current_error": None,
        }

    def _node_reconcile_invoice(self, state: WorkflowGraphState) -> dict[str, Any]:
        run_id = state["run_id"]
        ctx = self._get_context(run_id)
        bill_id = state["current_bill_id"]
        assert bill_id is not None
        bill = ctx.bills_by_id[bill_id]

        try:
            bill_key = (bill.invoice_date or date.max, bill.id)
            earlier_in_batch = [
                b
                for b in ctx.ordered_bills
                if (b.invoice_date or date.max, b.id) < bill_key
            ]
            prior_bills = [*ctx.prior_stub_bills, *earlier_in_batch]
            result = self.reconciliation_engine.reconcile_bill(
                bill,
                ctx.purchase_orders,
                prior_bills=prior_bills,
            )
            ctx.pending_results[bill_id] = result
            return {
                "current_reconciled": True,
                "current_reconciliation_status": result.status.value,
                "current_error": None,
            }
        except Exception as exc:
            error_msg = f"Reconciliation failed for bill_id={bill_id}: {exc}"
            self.state_repo.fail_invoice(bill_id, run_id, error_msg)
            return {
                "current_reconciled": False,
                "current_reconciliation_status": None,
                "current_error": error_msg,
                "failed_bill_ids": [*state["failed_bill_ids"], bill_id],
                "current_index": state["current_index"] + 1,
            }

    def _node_persist_result(self, state: WorkflowGraphState) -> dict[str, Any]:
        run_id = state["run_id"]
        ctx = self._get_context(run_id)
        bill_id = state["current_bill_id"]
        idem_key = state["current_idempotency_key"]
        assert bill_id is not None and idem_key is not None

        result = ctx.pending_results.pop(bill_id, None)
        if result is None:
            error_msg = f"Missing reconciliation result for bill_id={bill_id}"
            self.state_repo.fail_invoice(bill_id, run_id, error_msg)
            return {
                "current_error": error_msg,
                "failed_bill_ids": [*state["failed_bill_ids"], bill_id],
                "current_index": state["current_index"] + 1,
            }

        try:
            self.state_repo.record_reconciliation_result(
                run_id,
                result,
                idem_key,
                mark_step=True,
            )
        except Exception as exc:
            error_msg = f"Persistence failed for bill_id={bill_id}: {exc}"
            self.state_repo.fail_invoice(bill_id, run_id, error_msg)
            return {
                "current_error": error_msg,
                "failed_bill_ids": [*state["failed_bill_ids"], bill_id],
                "current_index": state["current_index"] + 1,
            }

        ctx.persisted_results.append(result)
        ctx.last_persisted_bill_id = bill_id
        ctx.last_persisted_idem_key = idem_key
        return {
            "processed_bill_ids": [*state["processed_bill_ids"], bill_id],
            "current_error": None,
            "current_index": state["current_index"] + 1,
        }

    def _node_reason_invoice(self, state: WorkflowGraphState) -> dict[str, Any]:
        if self.reasoning_service is None and self.approval_gateway is None:
            return {}
        run_id = state["run_id"]
        ctx = self._get_context(run_id)
        bill_id = ctx.last_persisted_bill_id
        idem_key = ctx.last_persisted_idem_key
        if bill_id is None or idem_key is None or not ctx.persisted_results:
            return {}

        result = ctx.persisted_results[-1]
        if result.bill_id != bill_id:
            return {}

        bill = ctx.bills_by_id[bill_id]
        vendor = ctx.vendors_by_id.get(bill.partner_id) if bill.partner_id is not None else None
        matched_pos = [po for po in ctx.purchase_orders if po.id in result.matched_po_ids]

        try:
            if self.reasoning_service is not None:
                insight = self.reasoning_service.explain(
                    bill=bill,
                    reconciliation=result,
                    vendor=vendor,
                    purchase_orders=matched_pos,
                )
            else:
                insight = deterministic_fallback(
                    result,
                    fallback_reason="Approval gate deterministic summary",
                )
            self.state_repo.record_triage_insight(run_id, insight, idem_key)

            if self.approval_gateway is not None and requires_human_approval(result, insight):
                issued = self.approval_gateway.request_approval(
                    run_id=run_id,
                    bill=bill,
                    reconciliation=result,
                    insight=insight,
                )
                ctx.issued_approvals.append(issued)
        except Exception:
            pass
        return {}

    def _node_finalize_run(self, state: WorkflowGraphState) -> dict[str, Any]:
        run_id = state["run_id"]
        failed_ids = state["failed_bill_ids"]

        if state["discovery_failed"] or failed_ids:
            err = state["error_message"] or (
                f"One or more invoices failed during run: {failed_ids}"
            )
            self.state_repo.transition_run(
                run_id,
                RunStatus.FAILED,
                error_message=err,
            )
            return {
                "checkpoint_advanced": False,
                "run_status": RunStatus.FAILED.value,
                "error_message": err,
            }

        all_batch_persisted = self._all_candidates_safely_persisted(state["candidate_bill_ids"])
        checkpoint_advanced = False
        max_wd_iso = state["max_observed_write_date"]
        new_cursor: str | None = None

        if all_batch_persisted and max_wd_iso is not None:
            max_wd = ensure_utc(datetime.fromisoformat(max_wd_iso))
            existing_cp = self.state_repo.get_polling_checkpoint(self.source_name)
            if existing_cp is None or max_wd > existing_cp.last_write_date:
                saved = self.state_repo.save_polling_checkpoint(
                    max_wd,
                    source_name=self.source_name,
                    run_id=run_id,
                )
                checkpoint_advanced = True
                new_cursor = saved.last_write_date.isoformat()

        pending_approvals = self.state_repo.list_approval_requests(
            run_id=run_id,
            status=ApprovalStatus.PENDING,
        )
        target_run_status = (
            RunStatus.AWAITING_APPROVAL if pending_approvals else RunStatus.COMPLETED
        )
        self.state_repo.mark_step_completed(
            run_id,
            "finalize_run",
            {
                "processed": state["processed_bill_ids"],
                "skipped": state["skipped_bill_ids"],
                "checkpoint_advanced": checkpoint_advanced,
                "pending_approvals": len(pending_approvals),
            },
        )
        self.state_repo.transition_run(
            run_id,
            target_run_status,
            checkpoint_cursor=new_cursor,
        )
        return {
            "checkpoint_advanced": checkpoint_advanced,
            "run_status": target_run_status.value,
            "error_message": None,
        }

    def _all_candidates_safely_persisted(self, candidate_bill_ids: list[int]) -> bool:
        safe_states = {
            InvoiceState.RECONCILED,
            InvoiceState.SKIPPED,
            InvoiceState.AWAITING_APPROVAL,
            InvoiceState.APPROVED,
            InvoiceState.REJECTED,
        }
        for bill_id in candidate_bill_ids:
            inv = self.state_repo.get_invoice_state(bill_id)
            if inv.state not in safe_states:
                return False
        return True

    @staticmethod
    def _route_after_discover(state: WorkflowGraphState) -> str:
        return "finalize_run" if state["discovery_failed"] else "register_invoices"

    @staticmethod
    def _route_next_invoice(state: WorkflowGraphState) -> str:
        if state["current_index"] < len(state["eligible_bill_ids"]):
            return "claim_invoice"
        return "finalize_run"

    @staticmethod
    def _route_after_claim(state: WorkflowGraphState) -> str:
        if state["current_claimed"]:
            return "reconcile_invoice"
        if state["current_index"] < len(state["eligible_bill_ids"]):
            return "claim_invoice"
        return "finalize_run"

    def _route_after_persist(self, state: WorkflowGraphState) -> str:
        if state["current_error"] is None and (
            self.reasoning_service is not None or self.approval_gateway is not None
        ):
            return "reason_invoice"
        return self._route_next_invoice(state)

    @staticmethod
    def _route_after_reconcile(state: WorkflowGraphState) -> str:
        if state["current_reconciled"] and state["current_error"] is None:
            return "persist_result"
        if state["current_index"] < len(state["eligible_bill_ids"]):
            return "claim_invoice"
        return "finalize_run"

    def run(
        self,
        *,
        run_id: str | None = None,
        idempotency_key: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> WorkflowExecutionSummary:
        """Start and execute a new workflow run (or return existing completed run)."""
        ts = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
        resolved_run_id = run_id or f"run-{ts}-{uuid.uuid4().hex[:8]}"
        run_rec = self.state_repo.create_run(
            resolved_run_id,
            workflow_name="invoice_monitoring",
            idempotency_key=idempotency_key,
            metadata=metadata,
            start_immediately=True,
        )
        if run_rec.status in (RunStatus.COMPLETED, RunStatus.AWAITING_APPROVAL):
            results = self.state_repo.list_reconciliation_results(run_id=run_rec.run_id)
            insights = self.state_repo.list_triage_insights(run_id=run_rec.run_id)
            approvals = [
                ApprovalPublicView.from_record(a)
                for a in self.state_repo.list_approval_requests(run_id=run_rec.run_id)
            ]
            cp = self.state_repo.get_polling_checkpoint(self.source_name)
            return WorkflowExecutionSummary(
                run_id=run_rec.run_id,
                run_status=run_rec.status,
                checkpoint_since=cp.last_write_date.isoformat() if cp else None,
                checkpoint_advanced=False,
                new_checkpoint=cp.last_write_date.isoformat() if cp else None,
                results=results,
                insights=insights,
                approvals=approvals,
            )
        if run_rec.status in (RunStatus.INTERRUPTED, RunStatus.FAILED):
            return self.resume(run_rec.run_id)

        return self._execute_graph(run_rec.run_id, completed_steps=set())

    def resume_after_approval(self, run_id: str) -> WorkflowExecutionSummary:
        """Resume a workflow run after an approval/rejection decision is committed."""
        run_rec = self.state_repo.get_run(run_id)
        if run_rec.status == RunStatus.AWAITING_APPROVAL:
            self.state_repo.transition_run(run_id, RunStatus.RUNNING)
            pending = self.state_repo.list_approval_requests(
                run_id=run_id,
                status=ApprovalStatus.PENDING,
            )
            if pending:
                run_rec = self.state_repo.transition_run(run_id, RunStatus.AWAITING_APPROVAL)
            else:
                approvals = self.state_repo.list_approval_requests(run_id=run_id)
                self.state_repo.mark_step_completed(
                    run_id,
                    "approval_resolution",
                    {"decisions": {a.approval_id: a.status.value for a in approvals}},
                )
                run_rec = self.state_repo.transition_run(run_id, RunStatus.COMPLETED)

        results = self.state_repo.list_reconciliation_results(run_id=run_id)
        insights = self.state_repo.list_triage_insights(run_id=run_id)
        approvals = [
            ApprovalPublicView.from_record(a)
            for a in self.state_repo.list_approval_requests(run_id=run_id)
        ]
        cp = self.state_repo.get_polling_checkpoint(self.source_name)
        return WorkflowExecutionSummary(
            run_id=run_id,
            run_status=run_rec.status,
            checkpoint_since=cp.last_write_date.isoformat() if cp else None,
            checkpoint_advanced=False,
            new_checkpoint=cp.last_write_date.isoformat() if cp else None,
            results=results,
            insights=insights,
            approvals=approvals,
        )

    def resume(self, run_id: str) -> WorkflowExecutionSummary:
        """Resume an interrupted or failed workflow run from its last safe state."""
        resume_summary = self.state_repo.resume_run(run_id)
        return self._execute_graph(
            run_id,
            completed_steps=set(resume_summary.completed_steps),
        )

    def _execute_graph(
        self,
        run_id: str,
        *,
        completed_steps: set[str],
    ) -> WorkflowExecutionSummary:
        ctx = _RunRuntimeContext(completed_steps=completed_steps)
        self._contexts[run_id] = ctx

        initial_state: WorkflowGraphState = {
            "run_id": run_id,
            "checkpoint_since": None,
            "discovery_failed": False,
            "candidate_bill_ids": [],
            "eligible_bill_ids": [],
            "current_index": 0,
            "current_bill_id": None,
            "current_idempotency_key": None,
            "current_claimed": False,
            "current_reconciled": False,
            "current_reconciliation_status": None,
            "current_error": None,
            "processed_bill_ids": [],
            "skipped_bill_ids": [],
            "failed_bill_ids": [],
            "max_observed_write_date": None,
            "checkpoint_advanced": False,
            "run_status": RunStatus.RUNNING.value,
            "error_message": None,
        }

        invoke_config: dict[str, Any] = {"recursion_limit": 500}
        if self.checkpointer is not None:
            invoke_config["configurable"] = {"thread_id": run_id}
        try:
            final_state: WorkflowGraphState = self.graph.invoke(initial_state, config=invoke_config)
            issued_approvals = list(ctx.issued_approvals)
        finally:
            self._contexts.pop(run_id, None)

        cp = self.state_repo.get_polling_checkpoint(self.source_name)
        results = self.state_repo.list_reconciliation_results(run_id=run_id)
        insights = self.state_repo.list_triage_insights(run_id=run_id)
        approvals = [
            ApprovalPublicView.from_record(a)
            for a in self.state_repo.list_approval_requests(run_id=run_id)
        ]
        return WorkflowExecutionSummary(
            run_id=run_id,
            run_status=RunStatus(final_state["run_status"]),
            checkpoint_since=final_state["checkpoint_since"],
            checkpoint_advanced=final_state["checkpoint_advanced"],
            new_checkpoint=cp.last_write_date.isoformat() if cp else None,
            discovered_bill_ids=final_state["candidate_bill_ids"],
            processed_bill_ids=final_state["processed_bill_ids"],
            skipped_bill_ids=final_state["skipped_bill_ids"],
            failed_bill_ids=final_state["failed_bill_ids"],
            results=results,
            insights=insights,
            approvals=approvals,
            issued_approvals=issued_approvals,
            error_message=final_state["error_message"],
        )
