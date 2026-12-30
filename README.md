# 🤖 Agentic DevOps Copilot

> **AI-powered multi-agent system for automating incident response, root cause analysis, safety review, and controlled deployments on Azure**

[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](https://opensource.org/licenses/MIT)
[![Azure](https://img.shields.io/badge/Azure-0078D4?logo=microsoft-azure&logoColor=white)](https://azure.microsoft.com)
[![Python 3.10+](https://img.shields.io/badge/Python-3.10%2B-blue?logo=python&logoColor=white)](https://www.python.org/)

## 🎯 Overview

**Agentic DevOps Copilot** chains five specialized AI agents to take a production alert from detection to root cause analysis, remediation proposal, SRE safety review, and gated rollout—with **human-in-the-loop approval** and **offline demo mode** so you can run and test the entire workflow with zero Azure credentials.

```text
Alert Ingestor ──▶ RCA Agent ──▶ Code Fix Agent ──▶ SRE Reviewer ──▶ Change Manager
                                                                            │
                                                                            ▼
                                                                IncidentStateStore
                                                             (Cosmos DB or local JSON)
```

## 📦 Project Structure

```text
agentic-devops-copilot/
├── agents/
│   ├── alert_ingestor/       # Normalizes Azure Monitor / webhook alerts
│   ├── rca_agent/            # Sanitized KQL log queries + Azure OpenAI RCA
│   ├── code_fix_agent/       # Fix proposal generation + GitHub PR creation
│   ├── sre_reviewer/         # Risk, SLO, security-pattern & compliance gate
│   └── change_manager/       # Approval gates, workflow dispatch, safe PR merge
├── api/
│   └── server.py             # FastAPI webhook & REST approval API
├── integrations/
│   └── state_store.py        # Cosmos DB + atomic local JSON state store
├── orchestrator/
│   └── orchestrator.py       # Async wrapper around AgenticDevOpsOrchestrator
├── workflows/
│   └── orchestrator.py       # Sync 5-stage pipeline orchestrator
├── infra/
│   └── main.bicep            # Resource-group-scoped Azure Bicep template
├── tests/
│   └── test_pipeline.py      # Unit, policy, orchestrator, API & CLI tests
├── docs/
│   └── architecture.md       # Detailed architecture & API reference
├── .github/workflows/
│   ├── ci.yml                # Lint, tests, Bicep validation, Docker build
│   └── deploy.yml            # workflow_dispatch deployment target
├── Dockerfile
├── main.py                   # CLI entry point (demo / webhook / auto / server)
├── requirements.txt
└── setup.py
```

## 🚀 Quick Start

```bash
# Install dependencies
pip install -r requirements.txt

# Copy environment template (optional for demo mode)
cp .env.example .env

# 1. Offline synthetic demo (no Azure credentials required)
python main.py --mode demo

# 2. Simulated Azure Monitor webhook payload
python main.py --mode webhook --demo

# 3. Live Azure Monitor polling (requires .env Azure & OpenAI creds)
python main.py --mode auto

# 4. FastAPI webhook & approval server
python main.py --mode server --host 0.0.0.0 --port 8080
```

### Key CLI Flags

| Flag | Default | Description |
|------|---------|-------------|
| `--mode` | `demo` | `demo`, `webhook`, `auto`, or `server` |
| `--output` | `workflow_result.json` | Path for workflow result JSON |
| `--host` / `--port` | `0.0.0.0` / `8080` | Server bind address in `server` mode |
| `--auto-approve` | `false` | Explicitly approve the human gate for the run |
| `--demo` | `false` | Force offline demo mode even if Azure env vars are set |
| `-v`, `--verbose` | `false` | Enable debug logging |

### API Endpoints

- `GET /health` — liveness probe (public)
- `GET /ready` — readiness probe checking state store accessibility (`200` / `503`, public)
- `GET /metrics` — Prometheus metrics (`devops_copilot_*`, auth-guarded)
- `POST /webhook/alert` — trigger pipeline with an Azure Monitor alert JSON body (idempotent on duplicates; optional `?reprocess=true`; cannot bypass human approval)
- `GET /incidents` — paginated list of persisted incidents (`limit=50`, max `200`, `offset=0`, auth-guarded)
- `GET /incidents/lookup?incident_id=...` — fetch an incident by full ARM resource ID (auth-guarded)
- `GET /incidents/{incident_key}` — fetch a single incident by URL-safe key (auth-guarded)
- `POST /incidents/{incident_key}/approve` — approve a pending rollout (optional `{ "reviewer", "reason" }` body; returns `409` on invalid state)
- `POST /incidents/{incident_key}/reject` — reject a pending rollout (optional `{ "reviewer", "reason" }` body; returns `409` on invalid state)
- `POST /incidents/{incident_key}/recover` — recover a stale `processing`/`approving`/`rejecting` claim after `CLAIM_LEASE_SECONDS` (or `?force=true`; preserves side-effect evidence as `partial_failure`, auth-guarded by `APPROVAL_TOKEN`)

## 🧪 Testing & Linting

```bash
pytest tests/ -v
flake8 . --max-complexity=10 --max-line-length=127
```

## 🔒 Safety & Governance

- **Strict live/demo separation** — live mode fails fast when required Azure/OpenAI credentials or `WEBHOOK_SECRET` are missing (unless `ALLOW_UNAUTHENTICATED_API=true` for local dev), never fabricates fake incidents/RCAs/patches, and fails closed if SRE review errors occur.
- **No silent webhook bypass & separation of duties** — `POST /webhook/alert` never accepts approval overrides. Configure a distinct `APPROVAL_TOKEN` (`X-Approval-Token`) so webhook senders holding `WEBHOOK_SECRET` cannot approve their own remediations. Even `full-auto` requires human approval for `high` risk or conditional reviews.
- **Merge-before-deploy ordering** — when a remediation PR exists, `ChangeManagerAgent` merges the PR first and skips deployment if the merge fails (never deploys an unmerged branch silently).
- **Idempotency & audit trail** — duplicate alerts and existing PR branches are reused safely; every workflow and decision writes a structured `audit_log` entry with correlation ID, actor, and reason.
- **KQL sanitization & prompt boundaries** — service names and time windows are validated before querying Log Analytics; untrusted alert/log/patch inputs are delimited as data inside LLM prompts.
- **Secret redaction** — structured logs automatically redact bearer tokens, `gh*_` tokens, `sk-*` keys, `InstrumentationKey`, and common credential keys.
- **Defense-in-depth screening** — `SREReviewerAgent` blocks known destructive commands, sensitive target paths (`.env`, `.github/workflows/`, `.pem`/`.key`), and hardcoded secrets (not a substitute for human review and branch protection).
- **Single-process store caveat** — local JSON (`state/incidents.json`) is for single-process/demo use; configure Azure Cosmos DB (`COSMOS_ENDPOINT` + `COSMOS_KEY`, optionally `REQUIRE_COSMOS_DB=true`) for multi-replica deployments. When Cosmos DB is configured (or partially configured), initialization errors fail loudly instead of falling back silently to local JSON.
- **CI/CD & supply chain** — `.github/workflows/deploy.yml` passes inputs via `env:` to prevent shell injection. `.github/workflows/agy-review.yml` pins `actions/checkout` and `rsamborski/run-agy-sdk` to verified commit SHAs, uses `${{ github.token }}` with `persist-credentials: false`, sets `trust-workspace: 'false'`, and skips untrusted fork PRs.

## ☁️ Azure Deployment

```bash
az group create --name rg-agentic-devops --location eastus
az deployment group create \
  --resource-group rg-agentic-devops \
  --template-file infra/main.bicep \
  --parameters environmentName=dev
```

## 📄 License

This project is licensed under the MIT License - see the [LICENSE](LICENSE) file for details.

## 👥 Author

**Rajashekar Chennoji**  
[GitHub](https://github.com/chennojirajashekar) · rajshekarchennoji@gmail.com
