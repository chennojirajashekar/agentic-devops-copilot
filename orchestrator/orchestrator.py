"""
Orchestrator: Coordinates the multi-agent Agentic DevOps Copilot pipeline.
This async version wraps the sync AgenticDevOpsOrchestrator using run_in_executor
so it can be used from FastAPI, Azure Functions, or any async context.
"""
import asyncio
import json
import logging
from typing import Optional

from integrations.state_store import IncidentStateStore
from workflows.orchestrator import AgenticDevOpsOrchestrator, WorkflowResult

logger = logging.getLogger(__name__)


class DevOpsCopilotOrchestrator:
    """Async orchestrator wrapping AgenticDevOpsOrchestrator for API contexts."""

    def __init__(
        self,
        demo_mode: Optional[bool] = None,
        state_store: Optional[IncidentStateStore] = None,
    ):
        self._sync = AgenticDevOpsOrchestrator(
            demo_mode=demo_mode,
            state_store=state_store,
        )
        self.alert_agent = self._sync.alert_agent
        self.rca_agent = self._sync.rca_agent
        self.fix_agent = self._sync.fix_agent
        self.reviewer_agent = self._sync.review_agent
        self.change_agent = self._sync.change_agent
        self.state_store = self._sync.state_store
        logger.info("DevOpsCopilotOrchestrator initialized.")

    async def run(
        self,
        raw_alert: Optional[dict] = None,
        human_approved: Optional[bool] = None,
        reprocess: bool = False,
    ) -> dict:
        """
        Run the full 5-stage DevOps pipeline asynchronously.
        Returns a dict matching WorkflowResult.to_dict() plus an 'alert' alias,
        or {'status': 'no_alerts', 'success': True} when no live alerts exist.
        """
        loop = asyncio.get_running_loop()
        result: Optional[WorkflowResult] = await loop.run_in_executor(
            None,
            lambda: self._sync.run(
                raw_alert=raw_alert,
                human_approved=human_approved,
                reprocess=reprocess,
            ),
        )
        if result is None:
            return {"status": "no_alerts", "success": True, "incident": None, "alert": None}
        payload = result.to_dict()
        # Backward-compatible alias for earlier callers
        payload["alert"] = payload["incident"]
        return payload

    async def decide_incident(
        self,
        identifier: str,
        approved: bool,
        reviewer: str = "human",
        reason: str = "",
    ) -> Optional[dict]:
        """Apply a human approval/rejection decision asynchronously."""
        loop = asyncio.get_running_loop()
        result: Optional[WorkflowResult] = await loop.run_in_executor(
            None,
            lambda: self._sync.decide_incident(
                identifier,
                approved,
                reviewer=reviewer,
                reason=reason,
            ),
        )
        if result is None:
            return None
        payload = result.to_dict()
        payload["alert"] = payload["incident"]
        return payload

    async def recover_stale_claim(
        self,
        identifier: str,
        reviewer: str = "operator",
        reason: str = "",
        force: bool = False,
    ) -> Optional[dict]:
        """Recover a stuck in-progress claim asynchronously."""
        loop = asyncio.get_running_loop()
        result: Optional[WorkflowResult] = await loop.run_in_executor(
            None,
            lambda: self._sync.recover_stale_claim(
                identifier,
                reviewer=reviewer,
                reason=reason,
                force=force,
            ),
        )
        if result is None:
            return None
        payload = result.to_dict()
        payload["alert"] = payload["incident"]
        return payload


if __name__ == "__main__":
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )
    output = asyncio.run(DevOpsCopilotOrchestrator().run())
    print(json.dumps(output, indent=2))
