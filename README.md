# OdooSentinel
### Autonomous ERP Monitoring & Reconciliation Agent

OdooSentinel is a Dockerized Python service that autonomously monitors vendor invoices in **Odoo 18 Community**, reconciles them against purchase orders, detects discrepancies, and routes decisions requiring human oversight through a durable approval workflow.

It combines deterministic financial reconciliation with optional bounded LLM reasoning, privacy controls, persistent workflow state, and unattended scheduled execution.

**The central design principle:** automate investigation and decision support without handing an AI agent unrestricted control over financial operations.

---

## What it does

- **Monitors vendor invoices:** Periodically discovers draft vendor bills in Odoo.
- **Reconciles against purchase orders:** Compares vendors, references, line items, quantities, prices, currencies, and totals.
- **Detects discrepancies:** Identifies duplicates, unmatched invoices, price mismatches, quantity mismatches, and ambiguous cases.
- **Uses bounded LLM reasoning:** Optionally generates structured explanations and risk assessments while preserving deterministic reconciliation as the source of truth.
- **Protects sensitive information:** Applies deterministic PII detection, sanitization, verification, and fail-closed handling before external LLM requests.
- **Requests human approval:** Routes sensitive decisions through authenticated, signed, expiring, single-use approval tokens.
- **Recovers automatically:** Persists workflow state, recovers interrupted runs, and prevents duplicate processing.
- **Operates unattended:** Runs as a background Docker service with scheduled execution, health checks, metrics, and structured logs.

## Architecture

```mermaid
flowchart TD
    A["Odoo 18 Community"] --> B["Read-only Odoo RPC Client"]
    B --> C["FastMCP Server (External MCP Clients)"]
    B --> D["LangGraph Workflow"]
    E["Autonomous Scheduler"] --> D

    D --> F["Deterministic Reconciliation"]
    F --> G{"LLM Reasoning Enabled?"}
    G -->|Yes| H["Privacy Shield"]
    H --> I["Bounded LLM Reasoning"]
    G -->|No| J["Deterministic Fallback"]
    I --> K["Human Approval Gateway"]
    J --> K

    D --> L["SQLite Durable State"]
    K --> L

    D --> M["Operational Metrics & JSON Logging"]
    E --> M
    I --> M
    M --> N["FastAPI Operational Service"]
    L --> N
```

The FastMCP server is a separate, read-only interface for external MCP clients. The internal LangGraph workflow uses the Odoo RPC client directly.

### Execution flow

1. The scheduler triggers an idempotent monitoring run.
2. Sentinel discovers eligible draft vendor bills through the read-only Odoo connector.
3. The workflow claims each invoice using a durable idempotency key.
4. The deterministic reconciliation engine compares invoice data with matching purchase orders.
5. When LLM reasoning is enabled, the Privacy Shield sanitizes and verifies context before an external provider request.
6. The reasoning service produces a structured assessment. When LLM reasoning is disabled, unavailable, or exhausted by its budget, Sentinel uses deterministic fallback behavior.
7. Flagged invoices enter the human-approval workflow.
8. Results, decisions, and audit events are persisted.
9. Interrupted workflows are recovered on service restart.

## Engineering decisions

| Area | Implementation |
|---|---|
| Language | Python 3.12 |
| API and validation | FastAPI, Pydantic v2 |
| Agent orchestration | LangGraph |
| Tool integration | FastMCP |
| ERP integration | Odoo 18 XML-RPC |
| Operational state | SQLite with WAL |
| LLM integration | OpenAI-compatible provider |
| Containerization | Docker Compose |
| Testing | Pytest, Docker-backed integration tests |
| Code quality | Ruff |

### Reliability and safety

**Deterministic financial calculations**

Reconciliation uses Python `Decimal` rather than floating-point arithmetic. It checks relevant invoice and purchase-order fields, including currencies. LLM output cannot override deterministic discrepancy classifications or lower mandatory review requirements.

**Durable workflow execution**

Workflow runs, invoice claims, checkpoints, approval requests, and append-only audit events are stored persistently. Duplicate processing is prevented through idempotency checks.

**Privacy-first LLM requests**

When LLM reasoning is enabled, sensitive information is detected and replaced before external requests. Sanitized payloads are verified, and failures to establish privacy boundaries prevent external transmission. LLM reasoning is optional and disabled by default.

**Bounded human oversight**

Approval decisions are authenticated and cryptographically bound to the relevant invoice, workflow version, and recommended action. Stale, expired, or reused approvals are rejected.

**Restricted ERP permissions**

The Odoo integration is read-only. Sentinel does not post accounting entries, modify bank details, or perform arbitrary ERP mutations. Human approval does not grant the agent permission to post a financial entry.

## Verification

The completed implementation was verified across unit tests, Docker-backed integration tests, and a live end-to-end demonstration.

| Check | Result |
|---|---:|
| Ruff | Passed |
| Unit tests | 71 passed |
| Integration tests | 15 passed |
| End-to-end demo | Exit code 0 |
| Docker services | 3 healthy |

The end-to-end demonstration verified:

- Clean invoice reconciliation.
- Price and quantity discrepancy detection.
- Duplicate and unmatched invoice classification.
- Prompt-injection resistance with deterministic fallback.
- Human approval and rejection, including replay rejection.
- Interrupted workflow recovery.
- Idempotent repeated execution.
- Container restart readiness through `/readyz`.
- Original Odoo draft bill count remaining unchanged at five.

## Running locally

### Prerequisites

- Docker Desktop with Docker Compose
- Python 3.12
- `uv`

### 1. Configure environment variables

```bash
cp .env.example .env
```

Populate the required secrets in `.env`:

- `POSTGRES_PASSWORD`
- `ODOO_PASSWORD`
- `SENTINEL_APPROVAL_SIGNING_SECRET` (at least 16 characters)
- `SENTINEL_APPROVAL_API_TOKEN` (at least 12 characters)

Configure LLM provider credentials and enable reasoning only if you want to test external LLM integration.

### 2. Install project dependencies

```bash
uv sync --group dev
```

### 3. Start the services

```bash
docker compose up -d --build
```

### 4. Seed Odoo demo data

```bash
uv run python scripts/seed_odoo.py
```

The repeatable seed script prepares the vendors, purchase orders, and five draft vendor bills required by the demonstration.

### 5. Run the end-to-end demonstration

```bash
uv run --no-sync python scripts/demo_e2e.py
```

### 6. Run verification

```bash
uv run --no-sync ruff check sentinel mcp_odoo scripts tests
uv run --no-sync pytest -m "not integration" -v
uv run --no-sync pytest -m integration -v
```

The integration suite requires the Docker-backed Odoo and Sentinel services to be available.

### Operational endpoints

| Endpoint | Purpose |
|---|---|
| `GET /healthz` | Service health |
| `GET /readyz` | Readiness checks |
| `GET /metrics` | Authenticated operational metrics |
| `GET /approvals` | List approval requests |
| `GET /approvals/{approval_id}` | Retrieve an approval request |
| `POST /approvals/{approval_id}/decision` | Submit an approval decision |

See `.env.example` for configuration options and the `Makefile` for available operational commands.

## Project boundaries

OdooSentinel is an autonomous monitoring, reconciliation, and decision-support service—not an autonomous accounting system.

It deliberately does not:

- Post vendor bills or create general-ledger entries.
- Modify vendor bank information.
- Delete or unlink ERP records.
- Treat LLM output as authorization.
- Send unverified sensitive payloads to external providers.

These are intentional safety boundaries, not unfinished automation features.

---

**OdooSentinel demonstrates how autonomous AI workflows can interact with real business systems while remaining observable, recoverable, privacy-conscious, and accountable.**
