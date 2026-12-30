"""
Root Cause Analysis (RCA) Agent
Correlates logs and metrics, uses Azure OpenAI to identify root cause.
"""
import json
import logging
import os
import re
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from typing import Optional

from dotenv import load_dotenv

from integrations.resilience import retry_with_backoff

load_dotenv()
logger = logging.getLogger(__name__)

_SAFE_SERVICE_RE = re.compile(r"[^a-zA-Z0-9._-]")


@dataclass
class RCAResult:
    incident_id: str
    root_cause: str
    confidence: str
    affected_component: str
    probable_commit: str = ""
    error_pattern: str = ""
    recommended_action: str = ""
    analysis_details: str = ""

    def to_dict(self) -> dict:
        return asdict(self)

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), indent=2)


def _sanitize_service_name(service: str) -> str:
    """Restrict service name to safe characters before inserting into KQL."""
    return _SAFE_SERVICE_RE.sub("", service or "")[:128]


class RCAAgent:
    """Agent 2: Root cause analysis using Azure Monitor logs + Azure OpenAI."""

    SYSTEM_PROMPT = (
        "You are an expert SRE AI. Analyze production incidents using logs and metrics. "
        "Identify root cause, affected components, and remediation. Respond in JSON."
    )

    def __init__(self, demo_mode: Optional[bool] = None):
        self.workspace_id = os.environ.get("AZURE_MONITOR_WORKSPACE_ID", "")
        endpoint = os.environ.get("AZURE_OPENAI_ENDPOINT", "")
        api_key = os.environ.get("AZURE_OPENAI_API_KEY", "")
        self.deployment = os.environ.get("AZURE_OPENAI_DEPLOYMENT", "gpt-4o")
        self.api_version = os.environ.get("AZURE_OPENAI_API_VERSION", "2024-02-01")

        if demo_mode is None:
            self.demo_mode = not bool(endpoint and api_key)
        else:
            self.demo_mode = demo_mode

        self.credential = None
        self.logs_client = None
        self.openai_client = None

        if not self.demo_mode and endpoint and api_key:
            try:
                from openai import AzureOpenAI

                self.openai_client = AzureOpenAI(
                    azure_endpoint=endpoint,
                    api_key=api_key,
                    api_version=self.api_version,
                )
            except Exception as exc:
                logger.warning("AzureOpenAI init failed (%s); using demo mode.", exc)
                self.demo_mode = True

        if not self.demo_mode and self.workspace_id:
            try:
                from azure.identity import DefaultAzureCredential
                from azure.monitor.query import LogsQueryClient

                self.credential = DefaultAzureCredential()
                self.logs_client = LogsQueryClient(self.credential)
            except Exception as exc:
                logger.warning("LogsQueryClient init failed (%s); using demo logs.", exc)

        logger.info("RCAAgent initialized (demo_mode=%s).", self.demo_mode)

    def analyze(self, incident) -> RCAResult:
        logger.info("Starting RCA for: %s", incident.incident_id)
        logs = self._fetch_logs(incident.service_name)
        metrics = self._metrics_summary(incident.service_name)
        if self.demo_mode or not self.openai_client:
            return self._fallback_rca(incident, reason="demo mode / OpenAI not configured")
        context = self._build_prompt(incident, logs, metrics)
        return self._call_openai(incident, context)

    def _fetch_logs(self, service: str, minutes: int = 30) -> list:
        if self.demo_mode or not self.workspace_id or not self.logs_client:
            return self._demo_logs()
        safe_service = _sanitize_service_name(service)
        safe_minutes = max(1, min(int(minutes), 1440))
        kusto = (
            f"AppRequests | where TimeGenerated > ago({safe_minutes}m) "
            f"| where AppRoleName == '{safe_service}' | where ResultCode >= 500 "
            "| project TimeGenerated, Name, ResultCode, DurationMs | take 20"
        )
        try:
            result = self.logs_client.query_workspace(
                self.workspace_id,
                kusto,
                timespan=timedelta(minutes=safe_minutes),
            )
            return [
                {"t": str(row[0]), "ep": row[1], "code": row[2], "ms": row[3]}
                for row in (result.tables[0].rows if result.tables else [])
            ]
        except Exception as exc:
            logger.warning("Log query failed: %s", exc)
            return self._demo_logs()

    def _demo_logs(self) -> list:
        now = datetime.now(timezone.utc)
        return [
            {
                "t": (now - timedelta(minutes=2)).isoformat(),
                "ep": "POST /api/payment",
                "code": 500,
                "ms": 12500,
                "error": "OutOfMemoryError",
            },
            {
                "t": (now - timedelta(minutes=1)).isoformat(),
                "ep": "POST /api/payment",
                "code": 500,
                "ms": 13200,
                "error": "OutOfMemoryError",
            },
            {
                "t": (now - timedelta(minutes=12)).isoformat(),
                "ep": "POST /api/payment",
                "code": 200,
                "ms": 320,
                "error": None,
            },
        ]

    def _metrics_summary(self, service: str) -> str:
        svc = service or "payment-service"
        return (
            f"Service={svc} | Memory=94% | CPU=45% | "
            "ErrorRate5m=7.3% | P95Latency=12.5s | HealthyInstances=1/3"
        )

    def _build_prompt(self, incident, logs: list, metrics: str) -> str:
        return (
            f"INCIDENT: {incident.title} (severity={incident.severity})\n"
            f"Description: {incident.description}\n\n"
            f"METRICS: {metrics}\n\n"
            f"LOGS: {json.dumps(logs)}\n\n"
            'Respond in JSON: {"root_cause":"...","confidence":"high|medium|low",'
            '"affected_component":"...","probable_commit":"...",'
            '"error_pattern":"...","recommended_action":"...","analysis_details":"..."}'
        )

    def _call_openai(self, incident, context: str) -> RCAResult:
        try:
            resp = retry_with_backoff(
                lambda: self.openai_client.chat.completions.create(
                    model=self.deployment,
                    messages=[
                        {"role": "system", "content": self.SYSTEM_PROMPT},
                        {"role": "user", "content": context},
                    ],
                    temperature=0.1,
                    response_format={"type": "json_object"},
                ),
                operation_name="rca_openai_analyze",
            )
            raw = json.loads(resp.choices[0].message.content)
            return RCAResult(
                incident_id=incident.incident_id,
                root_cause=raw.get("root_cause", "Unknown"),
                confidence=raw.get("confidence", "medium"),
                affected_component=raw.get("affected_component", ""),
                probable_commit=raw.get("probable_commit", ""),
                error_pattern=raw.get("error_pattern", ""),
                recommended_action=raw.get("recommended_action", ""),
                analysis_details=raw.get("analysis_details", ""),
            )
        except Exception as exc:
            logger.error("OpenAI call failed: %s", exc)
            return self._fallback_rca(incident, reason=f"OpenAI error: {exc}")

    def _fallback_rca(self, incident, reason: str) -> RCAResult:
        service = incident.service_name or "unknown-service"
        return RCAResult(
            incident_id=incident.incident_id,
            root_cause=f"Memory leak in {service} (OutOfMemoryError)",
            confidence="high",
            affected_component=f"{service} heap memory",
            error_pattern="OutOfMemoryError",
            recommended_action="Rollback to last stable deployment",
            analysis_details=(
                f"Fallback analysis ({reason}): memory at 94%, error rate 7.3% "
                f"for incident '{incident.title}'. Recommend rollback."
            ),
        )


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    import sys

    sys.path.insert(0, "../..")
    from agents.alert_ingestor.agent import AlertIngestorAgent

    incident = AlertIngestorAgent().ingest()
    result = RCAAgent().analyze(incident)
    print(result.to_json())
