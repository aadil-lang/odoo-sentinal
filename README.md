# OdooSentinel
### Autonomous ERP Monitoring & Reconciliation Agent

OdooSentinel is a continuously operating, Dockerized Python background agent that monitors **Odoo 18 Community**, discovers draft vendor invoices, reconciles them against purchase orders using deterministic `Decimal` arithmetic, investigates discrepancies with optional privacy-guarded AI reasoning, and initiates human approval workflows.

It is designed as an **unattended background daemon**, not a chatbot or manually triggered script: an internal scheduler runs periodic monitoring cycles, persists durable workflow state in SQLite WAL, prevents duplicate invoice processing, and recovers interrupted workflows automatically on restart.

> **Core design principle:** automate continuous ERP investigation and decision support without granting an AI agent permission to post accounting entries or mutate vendor records.

---

## See OdooSentinel in Action

- **Primary Demo — Autonomous Scheduler Execution:** [recordings/odoosentinel_autonomous_scheduler_demo.mp4](recordings/odoosentinel_autonomous_scheduler_demo.mp4) (`38.10s`, live narrated terminal capture)
  - Shows the running `odoosentinal-sentinel-1` container (`SENTINEL_POLL_INTERVAL_SECONDS=10` temporary override) independently waking on its scheduled timer without any manual workflow command, discovering staged synthetic draft bill `BILL-SCHED-AUTO-001` (`bill_id=9`), reconciling it as `MATCHED` against `PO-SEED-002`, persisting SQLite WAL state and `/metrics`, and idempotently skipping it on the next scheduled cycle 10 seconds later.
- **Full End-to-End Verification Recording:** [recordings/odoosentinel_e2e_demo.mp4](recordings/odoosentinel_e2e_demo.mp4) (`108.20s`, live narrated terminal capture)
  - Covers Docker service health, read-only lookup of the 5 seeded Odoo draft vendor bills, all 5 reconciliation classifications via `scripts/demo_e2e.py`, live `PrivacyShield` + transient `gemini-3.5-flash-lite` reasoning (`api_key=[REDACTED]`) alongside prompt-injection guardrail fallback (`deterministic_fallback`), `HMAC-SHA256` human approval/rejection with `HTTP 409` replay defense, container restart `/readyz` readiness, and interrupted-run recovery with all 5 source Odoo bills unmodified.

---

## Continuous Autonomous Execution

When running via Docker Compose (`python -m sentinel.ops.service`), FastAPI lifespan management starts a dedicated background thread (`sentinel-scheduler` in `AutonomousScheduler`) that executes continuously without manual intervention:

```mermaid
flowchart LR
    S["Container Start / Restart"] --> R["recover_on_startup(): Interrupt Stale Runs, Release Locks, Expire Approvals, Resume Recoverable Runs"]
    R --> T["Wait for Interval (SENTINEL_POLL_INTERVAL_SECONDS=60 default)"]
    T --> D["1-2. Scheduler Tick & Invoice Discovery (Odoo write_date checkpoint)"]
    D --> C["3. Atomic Idempotent Claim (bill_id + write_date in SQLite WAL)"]
    C --> K["4. Deterministic Decimal Reconciliation"]
    K --> L["5. Optional PrivacyShield + Bounded LLM (or deterministic_fallback)"]
    L --> A["6-7. Approval Request (if flagged) & Persist Result / Audit Events"]
    A --> T
```

1. **Scheduler independently initiates a monitoring cycle:** `AutonomousScheduler._loop()` wakes after `SENTINEL_POLL_INTERVAL_SECONDS` (`60`s default) and calls `run_tick()` under a non-overlapping mutex (`_tick_lock`).
2. **Agent discovers eligible vendor invoices:** Queries Odoo 18 over strictly read-only XML-RPC for `account.move` records with `move_type='in_invoice'` and `state='draft'`, bounded by the persisted UTC polling checkpoint.
3. **Each invoice is claimed using durable idempotency controls:** Registers `(bill_id, write_date)` and acquires an atomic SQLite `BEGIN IMMEDIATE` claim lock; previously processed versions are skipped.
4. **Deterministic reconciliation identifies its status:** Compares lines, quantities, prices, discounts, currencies, and references against purchase orders and prior bills (`MATCHED`, `PRICE_MISMATCH`, `QUANTITY_MISMATCH`, `DUPLICATE`, `UNMATCHED`, or `REVIEW_REQUIRED`).
5. **Optional privacy-guarded LLM reasoning provides bounded assessments:** Disabled by default (`SENTINEL_LLM_ENABLED=false`). When enabled, `PrivacyShield` tokenizes vendor PII and verifies sanitization in memory before calling an OpenAI-compatible model; failures, prompt injections, or daily budget caps trigger `deterministic_fallback()`.
6. **Exceptions enter the human-approval workflow:** High-risk or mismatched bills receive an expiring, single-use `HMAC-SHA256` approval request bound to the bill ID, `write_date`, reconciliation digest, and recommended action.
7. **Results and audit events are persisted:** Stores outcomes and append-only lifecycle events in SQLite WAL and advances the polling checkpoint only when all candidate bills in the batch are safely persisted.
8. **The service waits for the next scheduled cycle:** Subsequent ticks skip unchanged bills idempotently and automatically re-process only bills whose Odoo `write_date` changes; container restarts invoke `recover_on_startup()` first.

> **Scheduled daemon vs. manual commands:** Autonomous daemon cycles run inside `odoosentinal-sentinel-1` (`python -m sentinel.ops.service`) and log under `"logger": "sentinel.ops.scheduler"` (`"message": "Completed scheduled workflow tick"`). Commands such as `python -m sentinel.cli run-once` and `scripts/demo_e2e.py` are strictly manual inspection and verification entrypoints.

---

## Architecture

```mermaid
flowchart TD
    A["Odoo 18 Community (PostgreSQL 16)"] --> B["Read-only Odoo RPC Client (sentinel/integrations/odoo_rpc.py)"]
    B --> C["Standalone FastMCP Server (mcp_odoo/server.py - External MCP Clients)"]
    B --> D["LangGraph Workflow (sentinel/workflow/orchestrator.py)"]
    E["Autonomous Scheduler (sentinel/ops/scheduler.py)"] --> D

    D --> F["Deterministic Reconciliation Engine (sentinel/reconciliation/engine.py)"]
    F --> G{"SENTINEL_LLM_ENABLED?"}
    G -->|"true"| H["Privacy Shield (sentinel/privacy/shield.py)"]
    H --> I["Bounded LLM Reasoning & Budget Tracker (sentinel/llm/)"]
    G -->|"false (default) / error / budget exhausted"| J["Deterministic Fallback"]
    I --> K["Human Approval Gateway (sentinel/approvals/gateway.py)"]
    J --> K

    D --> L["SQLite WAL State & Recovery Store (sentinel/state/repository.py)"]
    K --> L

    E --> M["Operational Metrics & Redacted JSON Logs (sentinel/ops/)"]
    D --> M
    I --> M
    M --> N["FastAPI Operational & Approval Service (sentinel/ops/app.py)"]
    L --> N
```

- **Standalone MCP vs. Internal Workflow:** [mcp_odoo/server.py](mcp_odoo/server.py) exposes three strictly read-only MCP tools (`fetch_draft_vendor_bills`, `fetch_vendor_profile`, `fetch_matching_purchase_orders`) for external MCP clients. The internal LangGraph workflow (`InvoiceMonitoringWorkflow`) calls `OdooRPCClient` directly rather than routing through the standalone MCP server.

---

## Autonomous Execution Evidence

Automated unit/integration tests and `scripts/demo_e2e.py` validate individual subsystems and scripted workflows, but they do **not** independently prove unattended scheduler triggering. Scheduler evidence below comes directly from the running `odoosentinal-sentinel-1` daemon and its recording.

| Capability | Verifiable Repository / Runtime Evidence | Notes |
|---|---|---|
| **Independent scheduler triggering** | [recordings/odoosentinel_autonomous_scheduler_demo.mp4](recordings/odoosentinel_autonomous_scheduler_demo.mp4); `odoosentinal-sentinel-1` `sentinel.ops.scheduler` logs (`run-20261203T142921Z-c39d6c51` under `SENTINEL_POLL_INTERVAL_SECONDS=10` override, then `60`s steady-state ticks); [tests/test_ops_integration.py](tests/test_ops_integration.py) (`scheduler_running: True`, `/metrics` counters) | Observed without invoking `run-once` or `demo_e2e.py`; unit/demo runs excluded as scheduling proof |
| **Invoice discovery** | `OdooRPCClient.get_draft_vendor_bills()` restricting `account.move` to `move_type='in_invoice'` & `state='draft'`; [tests/test_odoo_integration.py](tests/test_odoo_integration.py); live daemon discovery of seeded bills + staged `BILL-SCHED-AUTO-001` | Read-only XML-RPC; control records (`CTRL-POSTED-001`, `CTRL-CANCEL-001`, `CTRL-CUST-001`) excluded |
| **Reconciliation and classification** | [tests/test_reconciliation_unit.py](tests/test_reconciliation_unit.py) (`11` tests), [tests/test_reconciliation_integration.py](tests/test_reconciliation_integration.py), `scripts/demo_e2e.py` (`DUPLICATE`, `MATCHED`, `PRICE_MISMATCH`, `QUANTITY_MISMATCH`, `UNMATCHED`) | Pure Python `Decimal` arithmetic; live daemon classified `BILL-SCHED-AUTO-001` as `MATCHED` |
| **Optional live LLM reasoning & deterministic fallback** | [tests/test_llm_reasoning_unit.py](tests/test_llm_reasoning_unit.py), [tests/test_llm_workflow_integration.py](tests/test_llm_workflow_integration.py), [tests/test_ops_unit.py](tests/test_ops_unit.py) (`llm_usage` budget fallback), [recordings/odoosentinel_e2e_demo.mp4](recordings/odoosentinel_e2e_demo.mp4) (`gemini-3.5-flash-lite` -> `source=llm` + injection rejection -> `deterministic_fallback`) | `SENTINEL_LLM_ENABLED=false` by default in `.env.example` / Compose |
| **Privacy verification** | [tests/test_privacy_shield_unit.py](tests/test_privacy_shield_unit.py) (`8` fail-closed tests) and live `PrivacyShield` check (`verify_sanitized: verified=True, tokens_issued=5`) in [recordings/odoosentinel_e2e_demo.mp4](recordings/odoosentinel_e2e_demo.mp4) | Token maps exist only in memory and are never persisted or logged |
| **Human approval & replay protection** | [tests/test_approvals_unit.py](tests/test_approvals_unit.py) (`7` tests covering HMAC tampering, `409` replay, `410` expiry, `409` stale `write_date`), [tests/test_approvals_integration.py](tests/test_approvals_integration.py), `scripts/demo_e2e.py` (`1` `REJECTED`, `3` `APPROVED`, `409` replay) | Approval transitions Sentinel state only; never posts bills in Odoo |
| **Persistent workflow state** | [tests/test_state_repository_unit.py](tests/test_state_repository_unit.py) (`9` tests verifying WAL mode, foreign keys, `BEGIN IMMEDIATE` claims, append-only `workflow_events`) & live `/app/data/sentinel_state.db` inspection in scheduler recording | Persisted across container restarts via `sentinel-state-data` volume |
| **Interrupted-run recovery** | [tests/test_ops_unit.py](tests/test_ops_unit.py) (`test_scheduler_startup_recovery_and_expired_approvals`), [tests/test_workflow_unit.py](tests/test_workflow_unit.py), and `scripts/demo_e2e.py` (`recovered_runs: ["demo-interrupted-run"]`, container restart `/readyz`) | `recover_on_startup()` releases stale claims and resumes safely |
| **Idempotent repeated execution** | [tests/test_workflow_integration.py](tests/test_workflow_integration.py), `scripts/demo_e2e.py` (`idempotent_repeat_processed: []`), and live scheduler tick `run-20261203T142932Z-e96d38f0` (`discovered: 1, processed: 0, skipped: 1`) | Keyed by `(bill_id, write_date)` idempotency keys |

### Suite Totals (Verified Baseline)

- **Ruff lint** (`uv run --no-sync ruff check sentinel mcp_odoo scripts tests`): `All checks passed!`
- **Unit suite** (`uv run --no-sync pytest -m "not integration" -v`): `71 passed, 15 deselected`
- **Integration suite** (`uv run --no-sync pytest -m integration -v`): `15 passed, 71 deselected`
- **End-to-end demo script** (`uv run --no-sync python scripts/demo_e2e.py`): exited `0` (`5` unmodified draft vendor bills in Odoo)
- **Docker Compose stack**: `3` healthy containers (`db`, `odoo`, `sentinel`)

---

## Reliability, Safety, and Project Boundaries

- **Deterministic Financial Authority:** Reconciliation uses `Decimal` exclusively (including `require_currency_match=True`). LLM outputs cannot modify amounts, quantities, or reconciliation classifications, and cannot lower review requirements.
- **Privacy-First External Requests:** When `SENTINEL_LLM_ENABLED=true`, `PrivacyShield` detects and replaces vendor names, emails, phones, tax IDs, IBANs, and bank accounts in memory and enforces `verify_sanitized()` before external transmission.
- **Strictly Read-Only ERP Permissions:** `OdooRPCClient` restricts execution to `READ_ONLY_METHODS` (`search`, `search_read`, `read`, `search_count`, `fields_get`, `name_get`, `check_access_rights`). Human approval does **not** grant Sentinel permission to post vendor bills, create general-ledger entries, modify vendor bank details, or delete Odoo records.
- **Operational Hardening:** Runs as non-root container user (`uid=10001`), strips secrets and PII from JSON logs (`JsonRedactingFormatter`), requires Bearer auth on `/metrics` and `/approvals*`, and handles graceful shutdown while preserving SQLite WAL integrity.

---

## Technology Stack

| Area | Implementation |
|---|---|
| Language & tooling | Python `3.12` (`>=3.12,<3.13`), `uv`, Ruff, Pytest |
| API & validation | FastAPI, Pydantic v2, `pydantic-settings` |
| Agent orchestration | LangGraph (`StateGraph`) |
| Standalone MCP server | FastMCP ([mcp_odoo/server.py](mcp_odoo/server.py), read-only stdio) |
| ERP integration | Odoo 18 Community via XML-RPC |
| Operational state | SQLite with WAL mode & foreign keys |
| Optional LLM adapter | OpenAI-compatible HTTP client (`httpx`), disabled by default |
| Containerization | Docker Compose (`postgres:16-alpine`, `odoo:18.0`, non-root `sentinel`) |

---

## Quick Start

### Prerequisites

- Docker Desktop / Docker Engine with Docker Compose v2
- Python `3.12` and [`uv`](https://docs.astral.sh/uv/)
- GNU Make (optional; direct `docker compose` / `uv` commands work everywhere)

### 1. Configure environment variables

```bash
cp .env.example .env
```

Set strong secrets in `.env`:

- `POSTGRES_PASSWORD`
- `ODOO_PASSWORD`
- `SENTINEL_APPROVAL_SIGNING_SECRET` (at least 16 characters)
- `SENTINEL_APPROVAL_API_TOKEN` (at least 12 characters)

`SENTINEL_LLM_ENABLED` remains `false` by default (deterministic fallback active).

### 2. Install local dependencies and start services

```bash
uv sync --group dev
docker compose up -d --build
# or: make up
```

### 3. Seed synthetic Odoo 18 demo data

```bash
uv run python scripts/seed_odoo.py
# or: make seed
```

Seeds 3 vendors, 3 confirmed POs, 5 draft vendor bills (clean match, price mismatch, quantity mismatch, duplicate reference, unmatched), and 3 excluded control records (`CTRL-POSTED-001`, `CTRL-CANCEL-001`, `CTRL-CUST-001`).

### 4. Observe autonomous daemon operation or run verification demo

```bash
# Verify readiness & watch scheduled daemon ticks
curl http://localhost:8080/healthz
curl http://localhost:8080/readyz
docker compose logs -f sentinel

# Or run the repeatable E2E demonstration script
uv run --no-sync python scripts/demo_e2e.py
```

---

## Configuration

| Variable | Default | Purpose |
|---|---|---|
| `POSTGRES_USER` / `POSTGRES_PASSWORD` / `POSTGRES_DB` | `odoo` / *(required)* / `postgres` | PostgreSQL 16 credentials |
| `ODOO_URL` / `ODOO_DB` / `ODOO_USERNAME` / `ODOO_PASSWORD` | `http://localhost:8069` / `odoodb` / `admin` / *(required)* | Odoo 18 XML-RPC target (`http://odoo:8069` in Compose) |
| `ODOO_TIMEOUT_SECONDS` | `30` | XML-RPC client timeout |
| `SENTINEL_STATE_DB_PATH` | `data/sentinel_state.db` | SQLite WAL store (`/app/data/sentinel_state.db` in container) |
| `SENTINEL_HOST` / `SENTINEL_PORT` | `0.0.0.0` / `8080` | FastAPI listen host and port |
| `SENTINEL_POLL_INTERVAL_SECONDS` | `60` | Autonomous scheduler polling interval (seconds) |
| `SENTINEL_LOG_LEVEL` | `INFO` | Redacted JSON log level |
| `SENTINEL_LLM_ENABLED` | `false` | Optional external LLM toggle (deterministic fallback when `false`) |
| `SENTINEL_LLM_PROVIDER` / `SENTINEL_LLM_BASE_URL` / `SENTINEL_LLM_MODEL` | `openai_compatible` / `http://localhost:11434/v1` / `llama3.1:8b` | OpenAI-compatible provider settings |
| `SENTINEL_LLM_API_KEY` | `""` | Provider API key (optional for local Ollama) |
| `SENTINEL_LLM_TIMEOUT_SECONDS` / `SENTINEL_LLM_MAX_RETRIES` / `SENTINEL_LLM_MAX_TOKENS` | `10.0` / `1` / `350` | Bounded per-request LLM limits |
| `SENTINEL_LLM_DAILY_REQUEST_LIMIT` / `SENTINEL_LLM_DAILY_TOKEN_LIMIT` | `200` / `100000` | Persisted daily LLM budget limits |
| `SENTINEL_APPROVAL_SIGNING_SECRET` | *(required, >= 16 chars)* | `HMAC-SHA256` secret for single-use approval tokens |
| `SENTINEL_APPROVAL_API_TOKEN` | *(required, >= 12 chars)* | Bearer token for `/metrics` and `/approvals*` |
| `SENTINEL_APPROVAL_TTL_SECONDS` | `3600` | Approval token expiration window (seconds) |

See [.env.example](.env.example) and [Makefile](Makefile) for full defaults and task shortcuts.

---

## Running Tests and Verification

```bash
uv run --no-sync ruff check sentinel mcp_odoo scripts tests
uv run --no-sync pytest -m "not integration" -v
uv run --no-sync pytest -m integration -v
uv run --no-sync python -m sentinel.cli health
uv run --no-sync python -m mcp_odoo.server
```

---

## Operational Endpoints

| Method & Endpoint | Auth | Purpose |
|---|---|---|
| `GET /healthz` | Public | Process and SQLite liveness (`200 ok` / `503 degraded`) |
| `GET /readyz` | Public | SQLite, Odoo XML-RPC auth, and active `scheduler_running` readiness (`200` / `503`) |
| `GET /metrics` | Bearer token | Operational counters and live SQLite approval gauges (`401` if unauthenticated) |
| `GET /approvals` | Bearer token | List approval requests (`status` and `run_id` filters; tokens never returned) |
| `GET /approvals/{approval_id}` | Bearer token | Retrieve sanitized metadata for a single approval request |
| `POST /approvals/{approval_id}/decision` | Bearer token | Submit `APPROVE` or `REJECT` with signed single-use token (`401`/`403`/`409`/`410`) |
