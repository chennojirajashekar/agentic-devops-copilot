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
| `GET` | `/health` | Service health, store backend, and demo mode flag |
| `POST` | `/webhook/alert` | Run the 5-agent workflow on an incoming alert JSON |
| `GET` | `/incidents` | List stored incident workflow records |
| `GET` | `/incidents/{incident_id}` | Fetch a single incident record |
| `POST` | `/incidents/{incident_id}/approve` | Approve a pending incident rollout |
| `POST` | `/incidents/{incident_id}/reject` | Reject a pending incident rollout |

## Infrastructure (`infra/main.bicep`)

Resource-group-scoped Bicep template accepting `location`, `environmentName` (`dev`/`staging`/`prod`), `projectName`, `openAIModelName`, and `openAIModelVersion`. Provisions:
- Log Analytics Workspace
- Application Insights
- Azure OpenAI Service + GPT-4o deployment
- Storage Account (TLS 1.2, HTTPS only)
- Key Vault (RBAC enabled)

## CI/CD Workflows
- **`.github/workflows/ci.yml`**: `flake8`, `pytest`, local `az bicep build` validation, optional Azure RG-scoped validation when secrets are present, and Docker image build.
- **`.github/workflows/deploy.yml`**: `workflow_dispatch` hook triggered by `ChangeManagerAgent` (`incident_id`, `fix_type`).
