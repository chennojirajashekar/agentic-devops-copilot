"""
Comprehensive test suite for the Agentic DevOps Copilot pipeline.
Run with: pytest tests/ -v
"""
import asyncio
import json
import time
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from agents.alert_ingestor.agent import AlertIngestorAgent, Incident
from agents.change_manager.agent import ChangeManagerAgent
from agents.code_fix_agent.agent import (
    CodeFixAgent,
    FixProposal,
    build_fix_branch_name,
)
from agents.rca_agent.agent import RCAAgent, RCAResult, _sanitize_service_name
from agents.sre_reviewer.agent import ReviewResult, SREReviewerAgent
from integrations.state_store import IncidentStateStore
from orchestrator.orchestrator import DevOpsCopilotOrchestrator
from workflows.orchestrator import AgenticDevOpsOrchestrator, WorkflowResult


def _sample_incident(incident_id="inc-001", service="payment-service"):
    return Incident(
        incident_id=incident_id,
        title="High Error Rate",
        severity="critical",
        service_name=service,
        description="HTTP 500 spike detected.",
    )


def _sample_rca(incident_id="inc-001"):
    return RCAResult(
        incident_id=incident_id,
        root_cause="Memory leak in payment-service",
        confidence="high",
        affected_component="heap",
        recommended_action="Rollback",
    )


def _sample_fix(
    incident_id="inc-001",
    fix_type="rollback",
    risk_level="low",
    patch_content="kubectl rollout undo deployment/payment-service",
    pr_number=0,
):
    return FixProposal(
        incident_id=incident_id,
        fix_type=fix_type,
        title="fix: rollback payment-service",
        description="Safe rollback",
        patch_content=patch_content,
        target_file="k8s/payment-service.yaml",
        risk_level=risk_level,
        pr_number=pr_number,
    )


def _sample_review(
    incident_id="inc-001",
    approved=True,
    risk_score=20,
    blast_radius="single-service",
    compliance_passed=True,
    security_concerns=None,
):
    return ReviewResult(
        incident_id=incident_id,
        approved=approved,
        risk_score=risk_score,
        risk_level="low" if risk_score <= 30 else "high",
        slo_impact="minor",
        blast_radius=blast_radius,
        security_concerns=security_concerns or [],
        compliance_passed=compliance_passed,
        reviewer_notes="Automated review.",
        recommendation="approve" if approved else "reject",
        conditions=[],
    )


class TestAlertIngestorAgent:
    def test_init_without_credentials_enters_demo_mode(self, monkeypatch):
        monkeypatch.delenv("AZURE_SUBSCRIPTION_ID", raising=False)
        agent = AlertIngestorAgent()
        assert agent.demo_mode is True
        incident = agent.ingest()
        assert incident.incident_id == "demo-incident-001"
        assert incident.severity == "critical"

    def test_parse_monitor_alert_severity_mapping(self):
        agent = AlertIngestorAgent(demo_mode=True)
        raw = {
            "properties": {
                "essentials": {
                    "alertRule": "LatencySpike",
                    "severity": "Sev2",
                    "targetResourceName": "orders-api",
                    "targetResourceIds": ["/subscriptions/s/resourceGroups/rg/orders-api"],
                    "description": "P95 > 2s",
                }
            }
        }
        inc = agent.ingest(raw)
        assert inc.severity == "high"
        assert inc.service_name == "orders-api"
        assert inc.incident_id.startswith("alert-")

    def test_poll_monitor_alerts_handles_token_error(self):
        agent = AlertIngestorAgent(demo_mode=True)
        agent.subscription_id = "sub-123"
        agent.credential = MagicMock()
        agent.credential.get_token.side_effect = RuntimeError("auth failed")
        assert agent._poll_monitor_alerts() == []

    def test_ingest_from_app_insights_skipped_in_demo_mode(self):
        agent = AlertIngestorAgent(demo_mode=True)
        assert agent.ingest_from_app_insights(query_hours=2) == []


class TestRCAAgent:
    def test_sanitize_service_name_strips_injection(self):
        dirty = "payment-service' | union * // --"
        assert _sanitize_service_name(dirty) == "payment-serviceunion--"

    def test_analyze_demo_mode_is_service_aware(self):
        agent = RCAAgent(demo_mode=True)
        inc = _sample_incident(service="billing-api")
        rca = agent.analyze(inc)
        assert rca.incident_id == inc.incident_id
        assert "billing-api" in rca.root_cause
        assert rca.confidence == "high"

    def test_openai_json_response_and_fallback(self):
        agent = RCAAgent(demo_mode=True)
        agent.demo_mode = False
        mock_client = MagicMock()
        mock_client.chat.completions.create.return_value = SimpleNamespace(
            choices=[
                SimpleNamespace(
                    message=SimpleNamespace(
                        content=json.dumps(
                            {
                                "root_cause": "DB pool exhaustion",
                                "confidence": "high",
                                "affected_component": "pg-pool",
                                "probable_commit": "abc123",
                                "error_pattern": "TimeoutError",
                                "recommended_action": "Increase max_connections",
                                "analysis_details": "Pool hit 100/100.",
                            }
                        )
                    )
                )
            ]
        )
        agent.openai_client = mock_client
        res = agent.analyze(_sample_incident())
        assert res.root_cause == "DB pool exhaustion"
        assert res.probable_commit == "abc123"

        # Live mode must fail loudly rather than returning a fabricated RCA
        mock_client.chat.completions.create.side_effect = RuntimeError("timeout")
        with pytest.raises(RuntimeError, match="timeout"):
            agent.analyze(_sample_incident(service="orders-svc"))


class TestCodeFixAgent:
    def test_build_fix_branch_name_handles_arm_ids(self):
        id1 = "/subscriptions/sub1/providers/Microsoft.AlertsManagement/alerts/alert-1"
        id2 = "/subscriptions/sub1/providers/Microsoft.AlertsManagement/alerts/alert-2"
        b1 = build_fix_branch_name(id1)
        b2 = build_fix_branch_name(id2)
        assert b1.startswith("fix/incident-alert-1-")
        assert b2.startswith("fix/incident-alert-2-")
        assert b1 != b2
        assert "//" not in b1

    def test_propose_fix_demo_mode(self):
        agent = CodeFixAgent(demo_mode=True)
        fix = agent.propose_fix(_sample_incident(service="checkout"), _sample_rca())
        assert fix.fix_type == "rollback"
        assert "checkout" in fix.title
        assert fix.pr_url == ""

    def test_create_github_pr_updates_existing_file(self):
        agent = CodeFixAgent(demo_mode=True)
        agent.demo_mode = False
        agent.repo_owner = "owner"
        agent.repo_name = "repo"
        repo = MagicMock()
        repo.get_branch.return_value = SimpleNamespace(commit=SimpleNamespace(sha="deadbeef"))
        repo.create_pull.return_value = SimpleNamespace(
            html_url="https://github.com/owner/repo/pull/42",
            number=42,
        )
        repo.get_contents.return_value = SimpleNamespace(sha="file-sha")

        class FakeGithubException(Exception):
            def __init__(self, status):
                super().__init__(f"status {status}")
                self.status = status

        repo.create_file.side_effect = FakeGithubException(422)
        agent.gh = MagicMock()
        agent.gh.get_repo.return_value = repo

        with patch("github.GithubException", FakeGithubException):
            proposal = agent._create_github_pr(
                _sample_fix(),
                _sample_incident(),
                _sample_rca(),
            )
        assert proposal.pr_number == 42
        assert proposal.pr_url.endswith("/pull/42")
        repo.update_file.assert_called_once()


class TestSREReviewerAgent:
    def test_rule_based_review_approves_safe_rollback(self):
        agent = SREReviewerAgent(demo_mode=True)
        result = agent.review(_sample_incident(), _sample_rca(), _sample_fix())
        assert result.approved is True
        assert result.risk_score <= 30
        assert result.compliance_passed is True

    @pytest.mark.parametrize(
        "dangerous_patch",
        [
            "rm -rf /var/lib/app",
            "DROP TABLE payments;",
            "api_key='sk-super-secret-value'",
        ],
    )
    def test_rule_based_review_rejects_dangerous_patch(self, dangerous_patch):
        agent = SREReviewerAgent(demo_mode=True)
        fix = _sample_fix(fix_type="code_patch", patch_content=dangerous_patch)
        result = agent.review(_sample_incident(), _sample_rca(), fix)
        assert result.approved is False
        assert result.compliance_passed is False
        assert len(result.security_concerns) >= 1

    def test_apply_policies_enforces_thresholds_and_blast_radius(self):
        agent = SREReviewerAgent(demo_mode=True)
        agent.risk_threshold = "medium"
        high_risk = _sample_review(approved=True, risk_score=70)
        assert agent._apply_policies(high_risk).approved is False

        platform = _sample_review(approved=True, risk_score=45, blast_radius="platform-wide")
        checked = agent._apply_policies(platform)
        assert checked.approved is False
        assert any("platform-wide" in c.lower() for c in checked.conditions)


class TestChangeManagerAgent:
    def test_rejects_when_sre_rejected(self):
        agent = ChangeManagerAgent(demo_mode=True)
        out = agent.orchestrate_rollout(
            _sample_incident(),
            _sample_fix(),
            _sample_review(approved=False),
            time.time(),
        )
        assert out.status == "rejected"
        assert out.deployment_triggered is False

    def test_notify_only_mode(self):
        agent = ChangeManagerAgent(demo_mode=True)
        agent.automation_level = "notify-only"
        out = agent.orchestrate_rollout(
            _sample_incident(),
            _sample_fix(),
            _sample_review(approved=True),
            time.time(),
        )
        assert out.status == "notified"
        assert out.deployment_triggered is False

    def test_semi_auto_live_mode_waits_for_human_approval(self):
        agent = ChangeManagerAgent(demo_mode=False)
        agent.automation_level = "semi-auto"
        agent.human_approval = True
        agent.gh = None
        pending = agent.orchestrate_rollout(
            _sample_incident(),
            _sample_fix(),
            _sample_review(approved=True),
            time.time(),
            human_approved=None,
        )
        assert pending.status == "pending_approval"

        rejected = agent.orchestrate_rollout(
            _sample_incident(),
            _sample_fix(),
            _sample_review(approved=True),
            time.time(),
            human_approved=False,
        )
        assert rejected.status == "rejected"

        approved = agent.orchestrate_rollout(
            _sample_incident(),
            _sample_fix(),
            _sample_review(approved=True),
            time.time(),
            human_approved=True,
        )
        assert approved.status == "approved"

    def test_merge_pr_handles_mergeable_states(self):
        agent = ChangeManagerAgent(demo_mode=False)
        agent.repo_owner = "owner"
        agent.repo_name = "repo"
        agent.gh = MagicMock()
        pr = MagicMock()
        repo = MagicMock()
        repo.get_pull.return_value = pr
        agent.gh.get_repo.return_value = repo

        pr.mergeable = None
        assert agent._merge_pr(1, []) is False

        pr.mergeable = False
        assert agent._merge_pr(1, []) is False

        pr.mergeable = True
        pr.title = "fix: rollback"
        assert agent._merge_pr(1, []) is True
        pr.merge.assert_called_once()


class TestIncidentStateStore:
    def test_json_store_crud_and_ordering(self, tmp_path):
        store = IncidentStateStore(storage_path=str(tmp_path / "incidents.json"), use_cosmos=False)
        assert store.backend == "json"

        store.save({"incident": {"incident_id": "inc-1"}, "success": True})
        store.save({"incident": {"incident_id": "inc-2"}, "success": False})

        assert store.get("inc-1")["success"] is True
        assert store.get("missing") is None
        all_items = store.list_all()
        assert len(all_items) == 2

        updated = store.update("inc-2", success=True)
        assert updated["success"] is True

        with pytest.raises(ValueError):
            store.save({"success": True})


class TestOrchestrators:
    def test_sync_orchestrator_end_to_end_demo(self, tmp_path):
        store = IncidentStateStore(storage_path=str(tmp_path / "state.json"), use_cosmos=False)
        orch = AgenticDevOpsOrchestrator(demo_mode=True, state_store=store)
        result = orch.run()
        assert isinstance(result, WorkflowResult)
        assert result.success is True
        assert result.rollout["status"] == "approved"
        assert store.get(result.incident["incident_id"]) is not None

        decided = orch.decide_incident(result.incident["incident_id"], approved=False)
        assert decided is not None
        assert decided.rollout["status"] == "rejected"
        assert decided.success is False

    def test_async_orchestrator_end_to_end_demo(self, tmp_path):
        store = IncidentStateStore(storage_path=str(tmp_path / "async_state.json"), use_cosmos=False)
        orch = DevOpsCopilotOrchestrator(demo_mode=True, state_store=store)
        result = asyncio.run(orch.run())
        assert result["success"] is True
        assert result["incident"] == result["alert"]
        assert "Incident" in result["summary"]


class TestAPIServer:
    def test_api_endpoints(self, tmp_path):
        pytest.importorskip("fastapi")
        pytest.importorskip("httpx")
        from fastapi.testclient import TestClient

        from api.server import create_app

        store = IncidentStateStore(storage_path=str(tmp_path / "api_state.json"), use_cosmos=False)
        client = TestClient(create_app(demo_mode=True, state_store=store))

        health = client.get("/health")
        assert health.status_code == 200
        assert health.json()["status"] == "ok"

        alert_payload = {
            "id": "api-inc-001",
            "properties": {
                "essentials": {
                    "alertRule": "HighErrorRate",
                    "severity": "Sev1",
                    "targetResourceName": "checkout-svc",
                    "description": "500 errors",
                }
            },
        }
        post = client.post("/webhook/alert", json=alert_payload)
        assert post.status_code == 200
        assert post.json()["incident"]["incident_id"] == "api-inc-001"

        listed = client.get("/incidents")
        assert listed.status_code == 200
        assert listed.json()["count"] == 1

        got = client.get("/incidents/api-inc-001")
        assert got.status_code == 200

        missing = client.get("/incidents/does-not-exist")
        assert missing.status_code == 404

        rej = client.post(
            "/incidents/api-inc-001/reject",
            json={"reviewer": "oncall@example.com", "reason": "Waiting for maintenance window"},
        )
        assert rej.status_code == 200
        assert rej.json()["rollout"]["status"] == "rejected"
        assert rej.json()["audit_log"][-1]["actor"] == "oncall@example.com"

        # Rejected incidents cannot be approved directly without reprocessing (409 Conflict)
        conflict = client.post("/incidents/api-inc-001/approve")
        assert conflict.status_code == 409

        # Reprocessing creates a fresh pending/approved record that can be rejected idempotently
        reproc = client.post("/webhook/alert?reprocess=true", json=alert_payload)
        assert reproc.status_code == 200
        assert reproc.json()["duplicate"] is False
        assert reproc.json()["rollout"]["status"] == "approved"

    def test_webhook_secret_enforcement(self, tmp_path):
        pytest.importorskip("fastapi")
        pytest.importorskip("httpx")
        from fastapi.testclient import TestClient

        from api.server import create_app

        store = IncidentStateStore(storage_path=str(tmp_path / "sec_state.json"), use_cosmos=False)
        client = TestClient(
            create_app(demo_mode=True, state_store=store, webhook_secret="s3cr3t-token")
        )
        payload = {
            "id": "sec-inc-001",
            "properties": {
                "essentials": {
                    "alertRule": "HighErrorRate",
                    "severity": "Sev1",
                    "targetResourceName": "auth-svc",
                }
            },
        }
        assert client.post("/webhook/alert", json=payload).status_code == 401
        assert client.get("/incidents").status_code == 401
        assert client.get("/metrics").status_code == 401
        assert client.get("/health").status_code == 200
        assert client.get("/ready").status_code == 200
        assert (
            client.post(
                "/webhook/alert",
                json=payload,
                headers={"X-Webhook-Secret": "wrong"},
            ).status_code
            == 401
        )
        ok = client.post(
            "/webhook/alert",
            json=payload,
            headers={"X-Webhook-Secret": "s3cr3t-token"},
        )
        assert ok.status_code == 200
        assert client.get("/incidents", headers={"X-Webhook-Secret": "s3cr3t-token"}).status_code == 200
        assert client.post("/incidents/sec-inc-001/approve").status_code == 401
        assert (
            client.post(
                "/incidents/sec-inc-001/approve",
                headers={"X-Webhook-Secret": "s3cr3t-token"},
            ).status_code
            == 200
        )


class TestMainCLI:
    def test_main_demo_writes_output(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        import main as cli_main

        state_file = tmp_path / "state.json"
        out_file = tmp_path / "result.json"
        monkeypatch.setenv("STATE_STORE_PATH", str(state_file))
        code = cli_main.main(["--mode", "demo", "--output", str(out_file)])
        assert code == 0
        payload = json.loads(out_file.read_text(encoding="utf-8"))
        assert payload["success"] is True
