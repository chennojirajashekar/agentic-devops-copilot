"""
FastAPI Webhook & REST API Server for Agentic DevOps Copilot.
Run with:
  uvicorn api.server:app --host 0.0.0.0 --port 8080
"""
import hmac
import os
from typing import Any, Dict, Optional

from fastapi import Depends, FastAPI, Header, HTTPException, Query

from integrations.state_store import IncidentStateStore
from orchestrator.orchestrator import DevOpsCopilotOrchestrator


def _make_secret_verifier(expected_secret: str):
    """Build a FastAPI dependency that enforces X-Webhook-Secret when configured."""

    def verify_secret(
        x_webhook_secret: Optional[str] = Header(default=None),
    ) -> None:
        if not expected_secret:
            return
        if not x_webhook_secret or not hmac.compare_digest(x_webhook_secret, expected_secret):
            raise HTTPException(status_code=401, detail="Invalid or missing webhook secret.")

    return verify_secret


def create_app(
    demo_mode: Optional[bool] = None,
    state_store: Optional[IncidentStateStore] = None,
    webhook_secret: Optional[str] = None,
) -> FastAPI:
    """Create and configure the FastAPI application."""
    orchestrator = DevOpsCopilotOrchestrator(
        demo_mode=demo_mode,
        state_store=state_store,
    )
    expected_secret = (
        webhook_secret if webhook_secret is not None else os.environ.get("WEBHOOK_SECRET", "")
    )
    verify_secret = _make_secret_verifier(expected_secret)

    application = FastAPI(
        title="Agentic DevOps Copilot API",
        version="1.0.0",
        description="Multi-agent incident response webhook and management API.",
    )
    application.state.orchestrator = orchestrator

    @application.get("/health")
    async def health() -> dict:
        return {
            "status": "ok",
            "store_backend": orchestrator.state_store.backend,
            "demo_mode": orchestrator.alert_agent.demo_mode,
        }

    @application.post("/webhook/alert", dependencies=[Depends(verify_secret)])
    async def webhook_alert(
        payload: Dict[str, Any],
        human_approved: Optional[bool] = Query(default=None),
    ) -> dict:
        return await orchestrator.run(
            raw_alert=payload,
            human_approved=human_approved,
        )

    @application.get("/incidents")
    async def list_incidents() -> dict:
        incidents = orchestrator.state_store.list_all()
        return {"count": len(incidents), "incidents": incidents}

    @application.get("/incidents/{incident_id}")
    async def get_incident(incident_id: str) -> dict:
        record = orchestrator.state_store.get(incident_id)
        if record is None:
            raise HTTPException(status_code=404, detail="Incident not found.")
        return record

    @application.post(
        "/incidents/{incident_id}/approve",
        dependencies=[Depends(verify_secret)],
    )
    async def approve_incident(incident_id: str) -> dict:
        result = await orchestrator.decide_incident(incident_id, approved=True)
        if result is None:
            raise HTTPException(status_code=404, detail="Incident not found.")
        return result

    @application.post(
        "/incidents/{incident_id}/reject",
        dependencies=[Depends(verify_secret)],
    )
    async def reject_incident(incident_id: str) -> dict:
        result = await orchestrator.decide_incident(incident_id, approved=False)
        if result is None:
            raise HTTPException(status_code=404, detail="Incident not found.")
        return result

    return application


app = create_app()
