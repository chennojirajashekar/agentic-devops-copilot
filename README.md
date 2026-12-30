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

- `GET /health` — liveness probe (status, store backend, demo mode)
- `GET /ready` — readiness probe checking state store accessibility (`200` / `503`)
- `GET /metrics` — Prometheus metrics (`devops_copilot_*`)
- `POST /webhook/alert` — trigger pipeline with an Azure Monitor alert JSON body (`X-Webhook-Secret` when configured, `MAX_PAYLOAD_BYTES` limit)
- `GET /incidents` — list persisted incidents
- `GET /incidents/lookup?incident_id=...` — fetch an incident by full ARM resource ID
- `GET /incidents/{incident_key}` — fetch a single incident by URL-safe key
- `POST /incidents/{incident_key}/approve` — approve a pending rollout
- `POST /incidents/{incident_key}/reject` — reject a pending rollout

## 🧪 Testing & Linting

```bash
pytest tests/ -v
flake8 . --max-complexity=10 --max-line-length=127
```

## 🔒 Safety & Governance

- **KQL sanitization** restricts service names and clamps time windows before querying Log Analytics.
- **Security scanning** in `SREReviewerAgent` blocks patches containing destructive commands (`rm -rf`, `DROP TABLE`, `TRUNCATE TABLE`, `--force`) or hardcoded secrets.
- **Risk thresholds** enforce `RISK_THRESHOLD` (`low`: 30, `medium`: 60, `high`: 85), compliance checks, and platform-wide blast radius sign-off.
- **Approval gates** respect `AUTOMATION_LEVEL` (`notify-only`, `semi-auto`, `full-auto`) and `HUMAN_APPROVAL_REQUIRED`. In live `semi-auto` mode, rollouts pause in `pending_approval` until approved.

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
