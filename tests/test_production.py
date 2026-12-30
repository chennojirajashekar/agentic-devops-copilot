"""
Production-scale tests: URL-safe ARM IDs, observability, metrics,
readiness probes, correlation IDs, security headers, payload limits, and retries.
"""
import json
import logging
from unittest.mock import MagicMock

import pytest

from integrations.resilience import retry_with_backoff
from integrations.state_store import IncidentStateStore, make_incident_key
from observability.logging import (
    StructuredJsonFormatter,
    get_correlation_id,
    reset_correlation_id,
    set_correlation_id,
)
from observability.metrics import MetricsRegistry, get_metrics


class TestIncidentKeyAndARMIds:
    def test_make_incident_key_preserves_safe_ids_and_hashes_arm_ids(self):
        assert make_incident_key("demo-incident-001") == "demo-incident-001"
        arm_1 = "/subscriptions/sub1/resourceGroups/rg/providers/Microsoft.AlertsManagement/alerts/a-1"
        arm_2 = "/subscriptions/sub1/resourceGroups/rg/providers/Microsoft.AlertsManagement/alerts/a-2"
        k1 = make_incident_key(arm_1)
        k2 = make_incident_key(arm_2)
        assert "/" not in k1
        assert "/" not in k2
        assert k1 != k2
        assert k1.startswith("a-1-")

    def test_make_incident_key_rejects_empty(self):
        with pytest.raises(ValueError):
            make_incident_key("   ")

    def test_store_round_trip_with_arm_id(self, tmp_path):
        store = IncidentStateStore(storage_path=str(tmp_path / "arm.json"), use_cosmos=False)
        arm_id = "/subscriptions/demo/providers/Microsoft.AlertsManagement/alerts/demo-arm-42"
        saved = store.save({"incident": {"incident_id": arm_id}, "success": True})
        key = saved["incident_key"]
        assert "/" not in key
        assert store.get(key)["incident_id"] == arm_id
        assert store.get(arm_id)["incident_key"] == key
        assert store.is_healthy() is True


class TestResilienceRetries:
    def test_retry_succeeds_after_transient_failures(self):
        get_metrics().reset()
        calls = {"n": 0}

        def flaky():
            calls["n"] += 1
            if calls["n"] < 3:
                raise ConnectionError("transient")
            return "ok"

        sleeps = []
        assert (
            retry_with_backoff(
                flaky,
                max_attempts=3,
                base_delay=0.1,
                sleep_fn=sleeps.append,
                operation_name="test_flaky",
            )
            == "ok"
        )
        assert calls["n"] == 3
        assert sleeps == [0.1, 0.2]
        assert get_metrics().snapshot()["retries_total"] == 2

    def test_retry_raises_after_exhaustion(self):
        with pytest.raises(TimeoutError):
            retry_with_backoff(
                lambda: (_ for _ in ()).throw(TimeoutError("down")),
                max_attempts=2,
                base_delay=0.05,
                sleep_fn=lambda _: None,
            )


class TestObservability:
    def test_structured_json_formatter_includes_correlation_id(self):
        token = set_correlation_id("req-abc-123")
        try:
            assert get_correlation_id() == "req-abc-123"
            record = logging.LogRecord(
                name="test.logger",
                level=logging.INFO,
                pathname=__file__,
                lineno=1,
                msg="hello %s",
                args=("world",),
                exc_info=None,
            )
            data = json.loads(StructuredJsonFormatter().format(record))
            assert data["message"] == "hello world"
            assert data["correlation_id"] == "req-abc-123"
            assert data["level"] == "INFO"
        finally:
            reset_correlation_id(token)

    def test_metrics_registry_prometheus_output(self):
        reg = MetricsRegistry()
        reg.record_workflow("approved", 1.5)
        reg.record_stage("rca", 0.4)
        reg.record_approval("approved")
        reg.record_retry()
        text = reg.prometheus_text()
        assert 'devops_copilot_workflows_total{status="approved"} 1' in text
        assert 'devops_copilot_stage_duration_seconds_count{stage="rca"} 1' in text
        assert 'devops_copilot_approvals_total{decision="approved"} 1' in text
        assert "devops_copilot_retries_total 1" in text


class TestProductionAPI:
    def test_probes_headers_metrics_arm_lookup_and_payload_limit(self, tmp_path):
        pytest.importorskip("fastapi")
        pytest.importorskip("httpx")
        from fastapi.testclient import TestClient

        from api.server import create_app

        get_metrics().reset()
        store = IncidentStateStore(storage_path=str(tmp_path / "prod.json"), use_cosmos=False)
        client = TestClient(
            create_app(demo_mode=True, state_store=store, max_payload_bytes=1024)
        )

        # Readiness + correlation ID + security headers
        ready = client.get("/ready", headers={"X-Correlation-ID": "cid-check-1"})
        assert ready.status_code == 200
        assert ready.json()["status"] == "ready"
        assert ready.headers["X-Correlation-ID"] == "cid-check-1"
        assert ready.headers["X-Content-Type-Options"] == "nosniff"
        assert ready.headers["X-Frame-Options"] == "DENY"
        assert ready.headers["Cache-Control"] == "no-store"

        # Full ARM resource ID webhook + URL-safe key + lookup endpoint
        arm_id = "/subscriptions/demo/providers/Microsoft.AlertsManagement/alerts/prod-99"
        payload = {
            "id": arm_id,
            "properties": {
                "essentials": {
                    "alertRule": "HighErrorRate",
                    "severity": "Sev1",
                    "targetResourceName": "billing-svc",
                }
            },
        }
        res = client.post("/webhook/alert", json=payload)
        assert res.status_code == 200
        key = res.json()["incident_key"]
        assert "/" not in key

        by_key = client.get(f"/incidents/{key}")
        assert by_key.status_code == 200
        assert by_key.json()["incident_id"] == arm_id

        by_lookup = client.get("/incidents/lookup", params={"incident_id": arm_id})
        assert by_lookup.status_code == 200
        assert by_lookup.json()["incident_key"] == key

        # Prometheus metrics populated
        metrics = client.get("/metrics")
        assert metrics.status_code == 200
        assert "devops_copilot_workflows_total" in metrics.text

        # Oversized payload rejected with 413
        huge = {"blob": "x" * 2048}
        too_big = client.post("/webhook/alert", json=huge)
        assert too_big.status_code == 413

        # Unhealthy store returns 503 on /ready
        store.is_healthy = MagicMock(return_value=False)
        assert client.get("/ready").status_code == 503
