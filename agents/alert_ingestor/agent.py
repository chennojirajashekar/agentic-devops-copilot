"""
Alert Ingestor Agent - Subscribes to Azure Monitor/App Insights alerts
and normalizes them into structured Incident objects.
"""
import json
import logging
import os
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Optional

import requests
from dotenv import load_dotenv

from integrations.resilience import retry_with_backoff

load_dotenv()
logger = logging.getLogger(__name__)


@dataclass
class Incident:
    incident_id: str
    title: str
    severity: str
    status: str = "open"
    source: str = "azure-monitor"
    service_name: str = ""
    resource_id: str = ""
    alert_rule: str = ""
    description: str = ""
    raw_payload: dict = field(default_factory=dict)
    created_at: str = field(
        default_factory=lambda: datetime.now(timezone.utc).isoformat()
    )
    tags: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        return asdict(self)

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), indent=2)


class AlertIngestorAgent:
    """Agent 1: Polls Azure Monitor, normalizes alerts to Incident objects."""

    SEVERITY_MAP = {0: "critical", 1: "critical", 2: "high", 3: "medium", 4: "low"}

    def __init__(self, demo_mode: Optional[bool] = None):
        self.subscription_id = os.environ.get("AZURE_SUBSCRIPTION_ID", "")
        self.workspace_id = os.environ.get("AZURE_MONITOR_WORKSPACE_ID", "")
        if demo_mode is None:
            self.demo_mode = not bool(self.subscription_id)
        else:
            self.demo_mode = demo_mode

        self.credential = None
        self.logs_client = None

        if not self.demo_mode:
            try:
                from azure.identity import DefaultAzureCredential
                from azure.monitor.query import LogsQueryClient

                self.credential = DefaultAzureCredential()
                self.logs_client = LogsQueryClient(self.credential)
            except Exception as exc:
                logger.warning(
                    "Azure Monitor client init failed (%s); falling back to demo mode.",
                    exc,
                )
                self.demo_mode = True

        logger.info("AlertIngestorAgent initialized (demo_mode=%s).", self.demo_mode)

    def ingest(self, raw_alert: Optional[dict] = None) -> Incident:
        if raw_alert:
            return self._parse_monitor_alert(raw_alert)
        if self.demo_mode or not self.subscription_id:
            logger.info("Using synthetic demo incident (no live Azure polling).")
            return self._create_synthetic_incident()
        alerts = self._poll_monitor_alerts()
        if not alerts:
            logger.warning("No active alerts found - using synthetic demo incident.")
            return self._create_synthetic_incident()
        return self._parse_monitor_alert(alerts[0])

    def ingest_from_app_insights(self, query_hours: int = 1) -> list:
        if self.demo_mode or not self.logs_client or not self.workspace_id:
            logger.info("App Insights query skipped (demo mode or workspace not configured).")
            return []
        hours = max(1, min(int(query_hours), 168))
        kusto = (
            f"exceptions | where timestamp > ago({hours}h) "
            "| summarize count() by problemId, outerMessage, cloud_RoleName "
            "| order by count_ desc | take 10"
        )
        try:
            result = self.logs_client.query_workspace(
                workspace_id=self.workspace_id,
                query=kusto,
                timespan=timedelta(hours=hours),
            )
            incidents = []
            for row in (result.tables[0].rows if result.tables else []):
                incidents.append(
                    Incident(
                        incident_id=f"appinsights-{row[0]}",
                        title=f"Exception: {str(row[1])[:80]}",
                        severity="high",
                        source="app-insights",
                        service_name=str(row[2]),
                        description=str(row[1]),
                    )
                )
            return incidents
        except Exception as exc:
            logger.error("App Insights query failed: %s", exc)
            return []

    def _poll_monitor_alerts(self) -> list:
        if not self.credential or not self.subscription_id:
            return []
        url = (
            f"https://management.azure.com/subscriptions/{self.subscription_id}"
            "/providers/Microsoft.AlertsManagement/alerts"
            "?api-version=2023-07-12-preview&alertState=Fired"
        )
        try:
            def _fetch():
                token = self.credential.get_token(
                    "https://management.azure.com/.default"
                ).token
                resp = requests.get(
                    url,
                    headers={"Authorization": f"Bearer {token}"},
                    timeout=30,
                )
                resp.raise_for_status()
                return resp.json().get("value", [])

            return retry_with_backoff(
                _fetch,
                operation_name="azure_monitor_poll_alerts",
            )
        except Exception as exc:
            logger.error("Failed to poll alerts: %s", exc)
            return []

    def _parse_monitor_alert(self, alert: dict) -> Incident:
        props = alert.get("properties", {})
        ess = props.get("essentials", {})
        sev_str = str(ess.get("severity", "Sev3")).replace("Sev", "").strip()
        sev_int = int(sev_str) if sev_str.isdigit() else 3
        severity = self.SEVERITY_MAP.get(sev_int, "medium")
        target_ids = ess.get("targetResourceIds") or [""]
        fallback_id = f"alert-{int(datetime.now(timezone.utc).timestamp())}"
        return Incident(
            incident_id=alert.get("id", fallback_id),
            title=ess.get("alertRule", "Unknown Alert"),
            severity=severity,
            source="azure-monitor",
            service_name=ess.get("targetResourceName", ""),
            resource_id=target_ids[0] if target_ids else "",
            alert_rule=ess.get("alertRule", ""),
            description=ess.get("description", ""),
            raw_payload=alert,
        )

    def _create_synthetic_incident(self) -> Incident:
        """Demo incident for local testing without live Azure alerts."""
        return Incident(
            incident_id="demo-incident-001",
            title="High Error Rate: Payment Service returning HTTP 500s",
            severity="critical",
            source="azure-monitor",
            service_name="payment-service",
            resource_id=(
                "/subscriptions/demo/resourceGroups/rg-prod/"
                "providers/Microsoft.Web/sites/payment-service"
            ),
            alert_rule="HighErrorRate-PaymentService",
            description=(
                "Error rate exceeded 5% threshold. Azure Monitor detected elevated "
                "HTTP 500 responses on payment-service over the last 5 minutes. "
                "Possible memory leak or database connection timeout."
            ),
            tags={"environment": "production", "team": "payments", "synthetic": "true"},
        )


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    agent = AlertIngestorAgent()
    incident = agent.ingest()
    print("\n=== Ingested Incident ===")
    print(incident.to_json())
