# Agentic DevOps Copilot - Architecture

## Overview

The Agentic DevOps Copilot is a multi-agent AI system built on Azure that automates the incident response lifecycle: from alert ingestion to root cause analysis, fix proposal, SRE safety review, and change management with human-in-the-loop approval.

## Architecture Diagram

```text
+------------------+     +------------+     +--------------+     +---------------+     +----------------+
|  Azure Monitor / | --> |   Alert    | --> |     RCA      | --> |   Code Fix    | --> |  SRE Reviewer  |
|  Webhook Alert   |     |  Ingestor  |     |    Agent     |     |    Agent      |     |    Agent       |
|  (or Demo Mode)  |     |   Agent    |     | (Azure OAI)  |     | (OAI + GitHub)|     | (OAI + Policy) |
+------------------+     +------------+     +--------------+     +---------------+     +----------------+
                                                                                                 |
                                                                                                 v
                                                                                      +-------------------+
                                                                                      |  Change Manager   |
                                                                                      |     Agent         |
                                                                                      | (Gates + CI/CD)   |
                                                                                      +-------------------+
                                                                                                 |
                                                                                                 v
                                                                                      +-------------------+
                                                                                      | IncidentStateStore|
                                                                                      | (Cosmos / JSON)   |
                                                                                      +-------------------+
```

## Components

### Agents
1. **Alert Ingestor (`agents/alert_ingestor/agent.py`)**
   - Normalizes Azure Monitor / webhook payloads into structured `Incident` objects.
   - Polls Azure Monitor alerts and Application Insights exceptions when credentials are configured.
   - Falls back cleanly to synthetic demo incidents when running offline.
2. **Root Cause Analysis (`agents/rca_agent/agent.py`)**
   - Queries Log Analytics with sanitized KQL parameters (`_sanitize_service_name`, bounded `timedelta`).
   - Uses Azure OpenAI (`gpt-4o`) for structured JSON RCA, with deterministic fallback when offline.
3. **Code Fix (`agents/code_fix_agent/agent.py`)**
   - Generates rollback/patch proposals via Azure OpenAI (or deterministic fallback in demo mode).
   - Creates collision-resistant Git branches (`build_fix_branch_name`) and GitHub PRs when configured.
4. **SRE Reviewer (`agents/sre_reviewer/agent.py`)**
   - Evaluates risk score, SLO impact, blast radius, compliance, and scans patches for dangerous patterns (`rm -rf`, `DROP TABLE`, hardcoded secrets, `--force`).
   - Enforces `RISK_THRESHOLD` (`low`: 30, `medium`: 60, `high`: 85), compliance, and platform-wide blast radius gates.
5. **Change Manager (`agents/change_manager/agent.py`)**
   - Enforces SRE approval and automation level (`notify-only`, `semi-auto`, `full-auto`).
   - In live `semi-auto` mode, pauses in `pending_approval` until approved via API or CLI `--auto-approve`.
   - Triggers `.github/workflows/deploy.yml` and merges PRs safely when `pr.mergeable is True`.

### Orchestration & Persistence
- **Sync orchestrator:** `workflows/orchestrator.py` (`AgenticDevOpsOrchestrator`)
- **Async orchestrator:** `orchestrator/orchestrator.py` (`DevOpsCopilotOrchestrator`)
- **State store:** `integrations/state_store.py` (`IncidentStateStore`) — uses Azure Cosmos DB when `COSMOS_ENDPOINT` and `COSMOS_KEY` are set, otherwise persists atomically to local JSON (`STATE_STORE_PATH`, default `state/incidents.json`).

### API Server (`api/server.py`)
| Method | Endpoint | Purpose |
|--------|----------|---------|
| `GET` | `/health` | Liveness probe: service status, store backend, and demo mode flag (public) |
| `GET` | `/ready` | Readiness probe: verifies state store accessibility (`200` / `503`, public) |
| `GET` | `/metrics` | Prometheus text exposition metrics (auth-guarded) |
| `POST` | `/webhook/alert` | Run the 5-agent workflow on an incoming alert JSON (`reprocess` optional; cannot bypass human approval; idempotent on duplicates) |
| `GET` | `/incidents` | Paginated list of stored incident records (`limit` 1–200, `offset` ≥ 0, auth-guarded) |
| `GET` | `/incidents/lookup?incident_id=...` | Fetch an incident by raw ARM resource ID (auth-guarded) |
| `GET` | `/incidents/{incident_key}` | Fetch a single incident by URL-safe `incident_key` (auth-guarded) |
| `POST` | `/incidents/{incident_key}/approve` | Approve a pending rollout with optional `reviewer`/`reason` audit body (`409` on invalid state) |
| `POST` | `/incidents/{incident_key}/reject` | Reject a pending rollout with optional `reviewer`/`reason` audit body (`409` on invalid state) |
| `POST` | `/incidents/{incident_key}/recover` | Recover a stale `processing`/`approving`/`rejecting` claim after `CLAIM_LEASE_SECONDS` (or `?force=true`); moves records with recorded side effects to `partial_failure` |

### Safety, Security & Operational Limitations
- **Live vs. demo separation:** In live mode (`demo_mode=False`), missing Azure/OpenAI credentials fail fast at startup, OpenAI errors in RCA/Code Fix raise explicit errors (no fabricated outputs), and SRE review failures **fail closed** (`approved=False`). In live mode, API endpoints (except `/health` and `/ready`) fail closed (`503`) unless `WEBHOOK_SECRET` is configured (or `ALLOW_UNAUTHENTICATED_API=true` is explicitly set for local dev).
- **Human-in-the-loop & audit trail:** Automated webhooks cannot bypass human approval. Set a distinct `APPROVAL_TOKEN` (`X-Approval-Token`) for `/approve` and `/reject` so alert senders using `WEBHOOK_SECRET` cannot self-approve. Even `full-auto` enforces human approval when `risk_level == "high"` or `conditions` are non-empty. When a PR exists, `ChangeManagerAgent` merges it before dispatching deployment and skips deploy if the merge fails. Every state transition appends an entry to `audit_log` with timestamp, actor, correlation ID, and reason.
- **State store & concurrency:** The local JSON store (`state/incidents.json`) is single-process/host only. Multi-replica production deployments **must** configure Azure Cosmos DB (`COSMOS_ENDPOINT` + `COSMOS_KEY`, optionally `REQUIRE_COSMOS_DB=true`). When Cosmos DB is configured or partially configured, initialization fails loudly instead of silently falling back to local disk. Orchestrator transitions use per-incident locks and optimistic CAS claims (`_version` locally, `_etag` with `IfNotModified` in Cosmos DB) to prevent duplicate executions, merges, and deployments.
- **Defense-in-depth screening:** Regex checks in `SREReviewerAgent` are defense-in-depth only and are **not** a substitute for human code review, branch protection, and sandboxed testing.
- **Third-party review workflow:** `.github/workflows/agy-review.yml` pins `actions/checkout` and `rsamborski/run-agy-sdk` to verified 40-char commit SHAs, uses least-privilege `${{ github.token }}` (`contents: read`, `pull-requests: write`, `persist-credentials: false`), sets `trust-workspace: 'false'`, and skips fork PRs.
- **Secret redaction:** `observability/logging.py` masks bearer tokens, `gh*_` tokens, `sk-*` keys, `InstrumentationKey`, and common key/value credential fields before logging.

### Observability & Resilience
- **Structured logging (`observability/logging.py`):** optional JSON logs (`LOG_FORMAT=json` or `--json-logs`) with `X-Correlation-ID` propagated across middleware and log records.
- **Metrics (`observability/metrics.py`):** thread-safe registry exporting workflow counts, stage durations, approval decisions, and retry counts via `GET /metrics`.
- **Retries (`integrations/resilience.py`):** bounded exponential backoff (`MAX_RETRY_ATTEMPTS`) for Azure Monitor alert polling and Azure OpenAI calls.
- **URL-safe keys (`integrations/state_store.py`):** `make_incident_key()` converts ARM resource IDs with slashes into collision-resistant URL-safe keys for REST routes and Cosmos DB partition keys.

## Infrastructure (`infra/main.bicep`)

Resource-group-scoped Bicep template accepting `location`, `environmentName` (`dev`/`staging`/`prod`), `projectName`, `openAIModelName`, `openAIModelVersion`, `deployContainerApp`, and `containerImage`. Provisions:
- Log Analytics Workspace
- Application Insights
- Azure OpenAI Service + GPT-4o deployment
- Storage Account (TLS 1.2, HTTPS only)
- Key Vault (RBAC enabled)
- Optional Azure Container Apps Environment + API Container App with `/health` liveness and `/ready` readiness probes (`deployContainerApp=true`)

## CI/CD Workflows
- **`.github/workflows/ci.yml`**: `flake8`, `pytest`, local `az bicep build` validation, optional Azure RG-scoped validation when secrets are present, and Docker image build.
- **`.github/workflows/deploy.yml`**: `workflow_dispatch` hook triggered by `ChangeManagerAgent` (`incident_id`, `fix_type`).
