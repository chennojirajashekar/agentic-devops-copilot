"""
Multi-Agent Orchestrator - chains all 5 agents in sequence.
"""
import json
import logging
import time
from dataclasses import asdict, dataclass
from typing import Callable, Optional, TypeVar

from agents.alert_ingestor.agent import AlertIngestorAgent, Incident
from agents.change_manager.agent import ChangeManagerAgent
from agents.code_fix_agent.agent import CodeFixAgent, FixProposal
from agents.rca_agent.agent import RCAAgent
from agents.sre_reviewer.agent import ReviewResult, SREReviewerAgent
from integrations.state_store import IncidentStateStore, make_incident_key
from observability.metrics import get_metrics

logger = logging.getLogger(__name__)
T = TypeVar("T")


@dataclass
class WorkflowResult:
    incident: dict
    rca: dict
    fix: dict
    review: dict
    rollout: dict
    total_duration_seconds: float
    success: bool
    summary: str
    incident_key: str = ""

    def to_dict(self) -> dict:
        return asdict(self)

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), indent=2)


def _timed_stage(stage: str, fn: Callable[[], T]) -> T:
    t0 = time.time()
    try:
        return fn()
    finally:
        get_metrics().record_stage(stage, time.time() - t0)


def _format_summary(incident, rca, fix, review, rollout, success: bool) -> str:
    return (
        f"Incident  : {incident.title} ({incident.severity})\n"
        f"Root Cause: {rca.root_cause}\n"
        f"Fix       : [{fix.fix_type}] {fix.title}\n"
        f"PR        : {fix.pr_url or 'N/A'}\n"
        f"Review    : {review.recommendation} (risk={review.risk_score}/100)\n"
        f"Rollout   : {rollout.status}\n"
        f"MTTR      : {rollout.actual_mttr_minutes:.2f} min\n"
        f"Result    : {'SUCCESS' if success else 'REJECTED/FAILED'}"
    )


class AgenticDevOpsOrchestrator:
    """Chains all 5 DevOps agents for incident-to-fix automation."""

    def __init__(
        self,
        demo_mode: Optional[bool] = None,
        state_store: Optional[IncidentStateStore] = None,
    ):
        self.demo_mode = demo_mode
        self.alert_agent = AlertIngestorAgent(demo_mode=demo_mode)
        self.rca_agent = RCAAgent(demo_mode=demo_mode)
        self.fix_agent = CodeFixAgent(demo_mode=demo_mode)
        self.review_agent = SREReviewerAgent(demo_mode=demo_mode)
        self.change_agent = ChangeManagerAgent(demo_mode=demo_mode)
        self.state_store = state_store or IncidentStateStore(
            use_cosmos=False if demo_mode else None
        )
        logger.info("All 5 agents initialized (store=%s).", self.state_store.backend)

    def run(
        self,
        raw_alert: Optional[dict] = None,
        human_approved: Optional[bool] = None,
    ) -> WorkflowResult:
        start = time.time()
        sep = "=" * 50
        logger.info("%s", sep)
        logger.info(" AGENTIC DEVOPS WORKFLOW STARTED")
        logger.info("%s", sep)

        logger.info("[1/5] Alert Ingestor...")
        incident = _timed_stage("alert_ingestor", lambda: self.alert_agent.ingest(raw_alert))
        logger.info(" -> %s [%s]", incident.title, incident.severity)

        logger.info("[2/5] Root Cause Analysis...")
        rca = _timed_stage("rca", lambda: self.rca_agent.analyze(incident))
        logger.info(" -> %s (%s)", rca.root_cause, rca.confidence)

        logger.info("[3/5] Code Fix Agent...")
        fix = _timed_stage("code_fix", lambda: self.fix_agent.propose_fix(incident, rca))
        logger.info(" -> %s | PR: %s", fix.fix_type, fix.pr_url or "N/A")

        logger.info("[4/5] SRE Reviewer...")
        review = _timed_stage("sre_review", lambda: self.review_agent.review(incident, rca, fix))
        logger.info(" -> %s (risk=%d)", review.recommendation, review.risk_score)

        logger.info("[5/5] Change Manager...")
        rollout = _timed_stage(
            "change_manager",
            lambda: self.change_agent.orchestrate_rollout(
                incident,
                fix,
                review,
                start,
                human_approved=human_approved,
            ),
        )
        logger.info(" -> %s | MTTR=%.2fm", rollout.status, rollout.actual_mttr_minutes)

        duration = round(time.time() - start, 2)
        success = rollout.status in (
            "deployed",
            "approved",
            "notified",
            "pending_approval",
        )
        summary = _format_summary(incident, rca, fix, review, rollout, success)
        key = make_incident_key(incident.incident_id)
        get_metrics().record_workflow(rollout.status, duration)

        logger.info("%s", sep)
        logger.info(" WORKFLOW %s (%.2fs)", "SUCCEEDED" if success else "REJECTED", duration)
        logger.info("%s", sep)

        result = WorkflowResult(
            incident=incident.to_dict(),
            rca=rca.to_dict(),
            fix=fix.to_dict(),
            review=review.to_dict(),
            rollout=rollout.to_dict(),
            total_duration_seconds=duration,
            success=success,
            summary=summary,
            incident_key=key,
        )
        self.state_store.save(result.to_dict())
        return result

    def decide_incident(
        self,
        identifier: str,
        approved: bool,
    ) -> Optional[WorkflowResult]:
        """Apply a human approval/rejection decision to a stored incident."""
        record = self.state_store.get(identifier)
        if record is None:
            return None

        start = time.time()
        incident = Incident(**record["incident"])
        fix = FixProposal(**record["fix"])
        review = ReviewResult(**record["review"])

        rollout = _timed_stage(
            "change_manager",
            lambda: self.change_agent.orchestrate_rollout(
                incident,
                fix,
                review,
                start,
                human_approved=approved,
            ),
        )
        get_metrics().record_approval("approved" if approved else "rejected")
        get_metrics().record_workflow(rollout.status, time.time() - start)
        success = rollout.status in ("deployed", "approved")
        rca_dict = record["rca"]

        class _RCASummary:
            root_cause = rca_dict.get("root_cause", "")

        summary = _format_summary(incident, _RCASummary(), fix, review, rollout, success)
        key = record.get("incident_key") or make_incident_key(incident.incident_id)
        result = WorkflowResult(
            incident=record["incident"],
            rca=rca_dict,
            fix=record["fix"],
            review=record["review"],
            rollout=rollout.to_dict(),
            total_duration_seconds=round(time.time() - start, 2),
            success=success,
            summary=summary,
            incident_key=key,
        )
        self.state_store.save(result.to_dict())
        return result


if __name__ == "__main__":
    from observability.logging import configure_logging

    configure_logging()
    res = AgenticDevOpsOrchestrator().run()
    print("\n" + "=" * 50)
    print(res.summary)
    with open("workflow_result.json", "w", encoding="utf-8") as fh:
        fh.write(res.to_json())
    print("\nSaved to workflow_result.json")
