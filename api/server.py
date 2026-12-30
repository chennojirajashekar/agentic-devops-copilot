"""
FastAPI Webhook & REST API Server for Agentic DevOps Copilot.
Run with:
  uvicorn api.server:app --host 0.0.0.0 --port 8080
"""
import hmac
import json
import logging
import os
from typing import Optional

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import JSONResponse, PlainTextResponse

from integrations.state_store import IncidentStateStore
from observability.logging import get_correlation_id, reset_correlation_id, set_correlation_id
from observability.metrics import get_metrics
from orchestrator.orchestrator import DevOpsCopilotOrchestrator
from workflows.orchestrator import StateTransitionError

logger = logging.getLogger(__name__)
DEFAULT_MAX_PAYLOAD_BYTES = 1_048_576  # 1 MiB
DEFAULT_PAGE_LIMIT = 50
MAX_PAGE_LIMIT = 200


def _make_secret_verifier(expected_secret: str, fail_closed_when_unset: bool):
    """Build a FastAPI dependency that enforces X-Webhook-Secret."""

    def verify_secret(
        x_webhook_secret: Optional[str] = Header(default=None),
    ) -> None:
        if not expected_secret:
            if fail_closed_when_unset:
                raise HTTPException(
                    status_code=503,
                    detail=(
                        "WEBHOOK_SECRET must be configured in live mode "
                        "(or set ALLOW_UNAUTHENTICATED_API=true for local development)."
                    ),
                )
            return
        if not x_webhook_secret or not hmac.compare_digest(x_webhook_secret, expected_secret):
            raise HTTPException(status_code=401, detail="Invalid or missing webhook secret.")

    return verify_secret


def _make_approval_verifier(
    approval_token: str,
    fallback_webhook_secret: str,
    fail_closed_when_unset: bool,
):
    """Enforce distinct X-Approval-Token when APPROVAL_TOKEN is configured.

    Falls back to X-Webhook-Secret only when APPROVAL_TOKEN is unset so existing
    single-secret setups remain backward-compatible.
    """

    def verify_approval(
        x_approval_token: Optional[str] = Header(default=None),
        x_webhook_secret: Optional[str] = Header(default=None),
    ) -> None:
        if approval_token:
            if not x_approval_token or not hmac.compare_digest(x_approval_token, approval_token):
                raise HTTPException(
                    status_code=401,
                    detail="Invalid or missing approval token.",
                )
            return
        if not fallback_webhook_secret:
            if fail_closed_when_unset:
                raise HTTPException(
                    status_code=503,
                    detail=(
                        "APPROVAL_TOKEN (or WEBHOOK_SECRET) must be configured in live mode "
                        "(or set ALLOW_UNAUTHENTICATED_API=true for local development)."
                    ),
                )
            return
        if not x_webhook_secret or not hmac.compare_digest(
            x_webhook_secret, fallback_webhook_secret
        ):
            raise HTTPException(
                status_code=401,
                detail="Invalid or missing approval credentials.",
            )

    return verify_approval


def _attach_middleware(application: FastAPI) -> None:
    """Attach correlation ID and security header middleware."""

    @application.middleware("http")
    async def request_context_middleware(request: Request, call_next):
        token = set_correlation_id(request.headers.get("X-Correlation-ID"))
        try:
            response = await call_next(request)
        finally:
            cid = get_correlation_id()
            reset_correlation_id(token)
        response.headers["X-Correlation-ID"] = cid
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Cache-Control"] = "no-store"
        return response


async def _parse_bounded_json(request: Request, max_bytes: int, allow_empty: bool = False) -> dict:
    """Read and parse JSON payload while enforcing a strict maximum body size."""
    content_length = request.headers.get("content-length")
    if content_length and content_length.isdigit() and int(content_length) > max_bytes:
        raise HTTPException(status_code=413, detail="Payload exceeds maximum allowed size.")
    raw = await request.body()
    if len(raw) > max_bytes:
        raise HTTPException(status_code=413, detail="Payload exceeds maximum allowed size.")
    if allow_empty and not raw.strip():
        return {}
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise HTTPException(status_code=400, detail=f"Invalid JSON payload: {exc}") from exc
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="Payload must be a JSON object.")
    return payload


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


def _register_recovery_route(
    application: FastAPI,
    orchestrator: DevOpsCopilotOrchestrator,
    verify_approval,
    payload_limit: int,
) -> None:
    @application.post(
        "/incidents/{incident_key}/recover",
        dependencies=[Depends(verify_approval)],
    )
    async def recover_incident(
        incident_key: str,
        request: Request,
        force: bool = Query(default=False),
    ) -> dict:
        body = await _parse_bounded_json(request, payload_limit, allow_empty=True)
        reviewer = str(body.get("reviewer") or "operator")[:128]
        reason = str(body.get("reason") or "")[:1000]
        try:
            result = await orchestrator.recover_stale_claim(
                incident_key,
                reviewer=reviewer,
                reason=reason,
                force=force,
            )
        except StateTransitionError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except RuntimeError as exc:
            logger.error("Upstream error during recovery for %s: %s", incident_key, exc)
            raise HTTPException(
                status_code=502,
                detail="Upstream integration error while recovering incident.",
            ) from exc
        if result is None:
            raise HTTPException(status_code=404, detail="Incident not found.")
        return result


def _register_webhook_route(
    application: FastAPI,
    orchestrator: DevOpsCopilotOrchestrator,
    verify_secret,
    payload_limit: int,
) -> None:
    @application.post("/webhook/alert", dependencies=[Depends(verify_secret)])
    async def webhook_alert(
        request: Request,
        reprocess: bool = Query(default=False),
    ) -> dict:
        # Automated webhooks may never bypass human approval via query parameters.
        payload = await _parse_bounded_json(request, payload_limit)
        try:
            return await orchestrator.run(raw_alert=payload, reprocess=reprocess)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except StateTransitionError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except RuntimeError as exc:
            logger.error("Upstream error during workflow run: %s", exc)
            raise HTTPException(
                status_code=502,
                detail="Upstream integration error while processing alert.",
            ) from exc


def _register_decision_routes(
    application: FastAPI,
    orchestrator: DevOpsCopilotOrchestrator,
    verify_approval,
    payload_limit: int,
) -> None:
    async def _handle_decision(incident_key: str, approved: bool, request: Request) -> dict:
        body = await _parse_bounded_json(request, payload_limit, allow_empty=True)
        reviewer = str(body.get("reviewer") or "human")[:128]
        reason = str(body.get("reason") or "")[:1000]
        try:
            result = await orchestrator.decide_incident(
                incident_key,
                approved=approved,
                reviewer=reviewer,
                reason=reason,
            )
        except StateTransitionError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except RuntimeError as exc:
            logger.error("Upstream error during decision for %s: %s", incident_key, exc)
            raise HTTPException(
                status_code=502,
                detail="Upstream integration error while applying decision.",
            ) from exc
        if result is None:
            raise HTTPException(status_code=404, detail="Incident not found.")
        return result

    @application.post(
        "/incidents/{incident_key}/approve",
        dependencies=[Depends(verify_approval)],
    )
    async def approve_incident(incident_key: str, request: Request) -> dict:
        return await _handle_decision(incident_key, True, request)

    @application.post(
        "/incidents/{incident_key}/reject",
        dependencies=[Depends(verify_approval)],
    )
    async def reject_incident(incident_key: str, request: Request) -> dict:
        return await _handle_decision(incident_key, False, request)


def _register_incident_routes(
    application: FastAPI,
    orchestrator: DevOpsCopilotOrchestrator,
    verify_secret,
    payload_limit: int,
) -> None:
    _register_webhook_route(application, orchestrator, verify_secret, payload_limit)

    @application.get("/incidents", dependencies=[Depends(verify_secret)])
    async def list_incidents(
        limit: int = Query(default=DEFAULT_PAGE_LIMIT, ge=1, le=MAX_PAGE_LIMIT),
        offset: int = Query(default=0, ge=0),
    ) -> dict:
        all_incidents = orchestrator.state_store.list_all()
        page = all_incidents[offset: offset + limit]
        return {
            "total": len(all_incidents),
            "count": len(page),
            "limit": limit,
            "offset": offset,
            "incidents": page,
        }

    @application.get("/incidents/lookup", dependencies=[Depends(verify_secret)])
    async def lookup_incident(incident_id: str = Query(..., min_length=1, max_length=512)) -> dict:
        record = orchestrator.state_store.get(incident_id)
        if record is None:
            raise HTTPException(status_code=404, detail="Incident not found.")
        return record

    @application.get("/incidents/{incident_key}", dependencies=[Depends(verify_secret)])
    async def get_incident(incident_key: str) -> dict:
        record = orchestrator.state_store.get(incident_key)
        if record is None:
            raise HTTPException(status_code=404, detail="Incident not found.")
        return record


def create_app(
    demo_mode: Optional[bool] = None,
    state_store: Optional[IncidentStateStore] = None,
    webhook_secret: Optional[str] = None,
    approval_token: Optional[str] = None,
    max_payload_bytes: Optional[int] = None,
    allow_unauthenticated: Optional[bool] = None,
) -> FastAPI:
    """Create and configure the FastAPI application."""
    orchestrator = DevOpsCopilotOrchestrator(
        demo_mode=demo_mode,
        state_store=state_store,
    )
    expected_secret = (
        webhook_secret if webhook_secret is not None else os.environ.get("WEBHOOK_SECRET", "")
    ).strip()
    expected_approval = (
        approval_token if approval_token is not None else os.environ.get("APPROVAL_TOKEN", "")
    ).strip()
    if allow_unauthenticated is None:
        allow_unauthenticated = (
            os.environ.get("ALLOW_UNAUTHENTICATED_API", "false").strip().lower() == "true"
        )
    fail_closed = (not orchestrator.alert_agent.demo_mode) and (not allow_unauthenticated)
    if expected_secret and not expected_approval:
        logger.warning(
            "APPROVAL_TOKEN is not set; /approve and /reject currently share WEBHOOK_SECRET. "
            "Set a distinct APPROVAL_TOKEN in production for separation of duties."
        )
    payload_limit = max_payload_bytes or int(
        os.environ.get("MAX_PAYLOAD_BYTES", str(DEFAULT_MAX_PAYLOAD_BYTES))
    )
    verify_secret = _make_secret_verifier(expected_secret, fail_closed)
    verify_approval = _make_approval_verifier(expected_approval, expected_secret, fail_closed)

    application = FastAPI(
        title="Agentic DevOps Copilot API",
        version="1.0.0",
        description="Multi-agent incident response webhook and management API.",
    )
    application.state.orchestrator = orchestrator
    _attach_middleware(application)
    _register_probe_routes(application, orchestrator, verify_secret)
    _register_incident_routes(application, orchestrator, verify_secret, payload_limit)
    _register_decision_routes(application, orchestrator, verify_approval, payload_limit)
    _register_recovery_route(application, orchestrator, verify_approval, payload_limit)
    return application


app = create_app()
