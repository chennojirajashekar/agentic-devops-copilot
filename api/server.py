"""
FastAPI Webhook & REST API Server for Agentic DevOps Copilot.
Run with:
  uvicorn api.server:app --host 0.0.0.0 --port 8080
"""
import hmac
import json
import os
from typing import Optional

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import JSONResponse, PlainTextResponse

from integrations.state_store import IncidentStateStore
from observability.logging import reset_correlation_id, set_correlation_id
from observability.metrics import get_metrics
from orchestrator.orchestrator import DevOpsCopilotOrchestrator

DEFAULT_MAX_PAYLOAD_BYTES = 1_048_576  # 1 MiB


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


def _attach_middleware(application: FastAPI) -> None:
    """Attach correlation ID and security header middleware."""

    @application.middleware("http")
    async def request_context_middleware(request: Request, call_next):
        token = set_correlation_id(request.headers.get("X-Correlation-ID"))
        try:
            response = await call_next(request)
        finally:
            from observability.logging import get_correlation_id

            cid = get_correlation_id()
            reset_correlation_id(token)
        response.headers["X-Correlation-ID"] = cid
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Cache-Control"] = "no-store"
        return response


async def _parse_bounded_json(request: Request, max_bytes: int) -> dict:
    """Read and parse JSON payload while enforcing a strict maximum body size."""
    content_length = request.headers.get("content-length")
    if content_length and content_length.isdigit() and int(content_length) > max_bytes:
        raise HTTPException(status_code=413, detail="Payload exceeds maximum allowed size.")
    raw = await request.body()
    if len(raw) > max_bytes:
        raise HTTPException(status_code=413, detail="Payload exceeds maximum allowed size.")
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise HTTPException(status_code=400, detail=f"Invalid JSON payload: {exc}") from exc
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="Alert payload must be a JSON object.")
    return payload


def create_app(
    demo_mode: Optional[bool] = None,
    state_store: Optional[IncidentStateStore] = None,
    webhook_secret: Optional[str] = None,
    max_payload_bytes: Optional[int] = None,
) -> FastAPI:
    """Create and configure the FastAPI application."""
    orchestrator = DevOpsCopilotOrchestrator(
        demo_mode=demo_mode,
        state_store=state_store,
    )
    expected_secret = (
        webhook_secret if webhook_secret is not None else os.environ.get("WEBHOOK_SECRET", "")
    )
    payload_limit = max_payload_bytes or int(
        os.environ.get("MAX_PAYLOAD_BYTES", str(DEFAULT_MAX_PAYLOAD_BYTES))
    )
    verify_secret = _make_secret_verifier(expected_secret)

    application = FastAPI(
        title="Agentic DevOps Copilot API",
        version="1.0.0",
        description="Multi-agent incident response webhook and management API.",
    )
    application.state.orchestrator = orchestrator
    _attach_middleware(application)
    _register_routes(application, orchestrator, verify_secret, payload_limit)
    return application


def _register_probe_routes(
    application: FastAPI,
    orchestrator: DevOpsCopilotOrchestrator,
    verify_secret,
) -> None:
    @application.get("/health")
    async def health() -> dict:
        return {
            "status": "ok",
            "store_backend": orchestrator.state_store.backend,
            "demo_mode": orchestrator.alert_agent.demo_mode,
        }

    @application.get("/ready")
    async def ready():
        healthy = orchestrator.state_store.is_healthy()
        status_code = 200 if healthy else 503
        return JSONResponse(
            status_code=status_code,
            content={
                "status": "ready" if healthy else "not_ready",
                "store_backend": orchestrator.state_store.backend,
            },
        )

    @application.get("/metrics", dependencies=[Depends(verify_secret)])
    async def metrics():
        return PlainTextResponse(
            content=get_metrics().prometheus_text(),
            media_type="text/plain; version=0.0.4",
        )


def _register_decision_routes(
    application: FastAPI,
    orchestrator: DevOpsCopilotOrchestrator,
    verify_secret,
) -> None:
    @application.post(
        "/incidents/{incident_key}/approve",
        dependencies=[Depends(verify_secret)],
    )
    async def approve_incident(incident_key: str) -> dict:
        result = await orchestrator.decide_incident(incident_key, approved=True)
        if result is None:
            raise HTTPException(status_code=404, detail="Incident not found.")
        return result

    @application.post(
        "/incidents/{incident_key}/reject",
        dependencies=[Depends(verify_secret)],
    )
    async def reject_incident(incident_key: str) -> dict:
        result = await orchestrator.decide_incident(incident_key, approved=False)
        if result is None:
            raise HTTPException(status_code=404, detail="Incident not found.")
        return result


def _register_routes(
    application: FastAPI,
    orchestrator: DevOpsCopilotOrchestrator,
    verify_secret,
    payload_limit: int,
) -> None:
    _register_probe_routes(application, orchestrator, verify_secret)
    _register_decision_routes(application, orchestrator, verify_secret)

    @application.post("/webhook/alert", dependencies=[Depends(verify_secret)])
    async def webhook_alert(
        request: Request,
        human_approved: Optional[bool] = Query(default=None),
    ) -> dict:
        payload = await _parse_bounded_json(request, payload_limit)
        return await orchestrator.run(raw_alert=payload, human_approved=human_approved)

    @application.get("/incidents")
    async def list_incidents() -> dict:
        incidents = orchestrator.state_store.list_all()
        return {"count": len(incidents), "incidents": incidents}

    @application.get("/incidents/lookup")
    async def lookup_incident(incident_id: str = Query(...)) -> dict:
        record = orchestrator.state_store.get(incident_id)
        if record is None:
            raise HTTPException(status_code=404, detail="Incident not found.")
        return record

    @application.get("/incidents/{incident_key}")
    async def get_incident(incident_key: str) -> dict:
        record = orchestrator.state_store.get(incident_key)
        if record is None:
            raise HTTPException(status_code=404, detail="Incident not found.")
        return record


app = create_app()
