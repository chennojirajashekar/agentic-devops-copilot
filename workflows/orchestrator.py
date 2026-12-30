"""
Multi-Agent Orchestrator - chains all 5 agents in sequence with idempotency,
audit trail recording, per-incident locking, optimistic CAS state claims,
partial-failure checkpointing, stale-claim recovery, and enforced transitions.
"""
import json
import logging
import os
import threading
import time
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Callable, Dict, Optional, TypeVar

from agents.alert_ingestor.agent import AlertIngestorAgent, Incident
from agents.change_manager.agent import ChangeManagerAgent, RolloutResult
from agents.code_fix_agent.agent import CodeFixAgent, FixProposal
from agents.rca_agent.agent import RCAAgent
from agents.sre_reviewer.agent import ReviewResult, SREReviewerAgent
from integrations.state_store import IncidentStateStore, make_incident_key
from observability.logging import get_correlation_id
from observability.metrics import get_metrics

logger = logging.getLogger(__name__)
T = TypeVar("T")

DEFAULT_CLAIM_LEASE_SECONDS = 900
_IN_PROGRESS_STATUSES = {"processing", "approving", "rejecting"}
_WAITING_OR_FINAL_STATUSES = {"pending_approval", "approved", "deployed", "notified"}
_BLOCKED_REPROCESS_STATUSES = {"deployed", "partial_failure"}


class StateTransitionError(Exception):
    """Raised when an approval, reprocess, or recovery action violates state rules."""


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
    duplicate: bool = False
    audit_log: list = field(default_factory=list)

    def to_dict(self) -> dict:
        return asdict(self)

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), indent=2)


def _audit_entry(
    action: str,
    actor: str,
    from_status: str,
    to_status: str,
    reason: str = "",
) -> dict:
    return {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "action": action,
        "actor": actor,
        "from_status": from_status,
        "to_status": to_status,
        "reason": reason,
        "correlation_id": get_correlation_id(),
    }


def _has_side_effect(rollout: dict) -> bool:
    return bool(rollout.get("pr_merged") or rollout.get("deployment_triggered"))


def _claim_lease_seconds() -> int:
    raw = os.environ.get("CLAIM_LEASE_SECONDS", str(DEFAULT_CLAIM_LEASE_SECONDS))
    try:
        return max(1, int(raw))
    except ValueError:
        return DEFAULT_CLAIM_LEASE_SECONDS


def _is_claim_stale(record: dict, lease_seconds: int) -> bool:
    """Return True only when updated_at is valid and older than lease_seconds.

    Missing or malformed timestamps fail closed so operators must pass force=true.
    """
    updated_at = record.get("updated_at")
    if not updated_at:
        return False
    try:
        ts = datetime.fromisoformat(str(updated_at).replace("Z", "+00:00"))
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=timezone.utc)
        age = (datetime.now(timezone.utc) - ts).total_seconds()
        return age >= lease_seconds
    except ValueError:
        return False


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


def _result_from_record(record: dict, duplicate: bool = False) -> WorkflowResult:
    return WorkflowResult(
        incident=record["incident"],
        rca=record["rca"],
        fix=record["fix"],
        review=record["review"],
        rollout=record["rollout"],
        total_duration_seconds=record.get("total_duration_seconds", 0.0),
        success=record.get("success", False),
        summary=record.get("summary", ""),
        incident_key=record.get("incident_key", ""),
        duplicate=duplicate,
        audit_log=list(record.get("audit_log", [])),
    )


def _processing_placeholder(
    incident: Incident,
    key: str,
    audit_log: list,
    previous: Optional[dict] = None,
) -> dict:
    prev = previous or {}
    return {
        "incident_key": key,
        "incident_id": incident.incident_id,
        "incident": incident.to_dict(),
        "rca": dict(prev.get("rca", {})),
        "fix": dict(prev.get("fix", {})),
        "review": dict(prev.get("review", {})),
        "rollout": {
            "incident_id": incident.incident_id,
            "status": "processing",
            "deployment_triggered": False,
            "pipeline_url": "",
            "pr_merged": False,
            "actual_mttr_minutes": 0.0,
            "actions_taken": ["Workflow processing claimed."],
            "final_notes": "",
        },
        "total_duration_seconds": 0.0,
        "success": False,
        "summary": "",
        "audit_log": list(audit_log),
    }


class AgenticDevOpsOrchestrator:
    """Chains all 5 DevOps agents for incident-to-fix automation."""

    def __init__(
        self,
        demo_mode: Optional[bool] = None,
        state_store: Optional[IncidentStateStore] = None,
    ):
        self.demo_mode = demo_mode
        self._locks_guard = threading.Lock()
        self._incident_locks: Dict[str, threading.Lock] = {}
        self.alert_agent = AlertIngestorAgent(demo_mode=demo_mode)
        self.rca_agent = RCAAgent(demo_mode=demo_mode)
        self.fix_agent = CodeFixAgent(demo_mode=demo_mode)
        self.review_agent = SREReviewerAgent(demo_mode=demo_mode)
        self.change_agent = ChangeManagerAgent(demo_mode=demo_mode)
        self.state_store = state_store or IncidentStateStore(
            use_cosmos=False if demo_mode is True else None
        )
        logger.info("All 5 agents initialized (store=%s).", self.state_store.backend)

    @contextmanager
    def _lock_incident(self, key: str):
        with self._locks_guard:
            lock = self._incident_locks.setdefault(key, threading.Lock())
        lock.acquire()
        try:
            yield
        finally:
            lock.release()

    def _checkpoint(self, holder: dict, updates: dict) -> dict:
        doc = dict(holder["doc"])
        doc.update(updates)
        saved = self.state_store.replace_if_match(
            doc,
            expected_version=holder["doc"].get("_version"),
            expected_etag=holder["doc"].get("_etag"),
        )
        if saved is None:
            raise StateTransitionError(
                "Concurrent state modification detected while checkpointing progress."
            )
        holder["doc"] = saved
        return saved

    def _check_existing_for_run(
        self,
        existing: Optional[dict],
        reprocess: bool,
    ) -> Optional[WorkflowResult]:
        if existing is None:
            return None
        status = existing.get("rollout", {}).get("status", "")
        if status in _IN_PROGRESS_STATUSES:
            raise StateTransitionError(
                f"Incident transition is already in progress (status={status})."
            )
        if reprocess:
            if status in _BLOCKED_REPROCESS_STATUSES or _has_side_effect(
                existing.get("rollout", {})
            ):
                raise StateTransitionError(
                    "Cannot reprocess an incident with merged, deployed, or partial side effects."
                )
            return None
        if status in _WAITING_OR_FINAL_STATUSES:
            logger.info(
                "Duplicate incident %s (status=%s); skipping re-execution.",
                existing.get("incident_id", ""),
                status,
            )
            return _result_from_record(existing, duplicate=True)
        return None

    def _claim_run(self, incident: Incident, key: str, reprocess: bool):
        """Claim exclusive processing right via CAS; return (claimed_doc, duplicate_result)."""
        existing = self.state_store.get(key)
        duplicate = self._check_existing_for_run(existing, reprocess)
        if duplicate is not None:
            return None, duplicate

        audit = list(existing.get("audit_log", [])) if existing else []
        audit.append(
            _audit_entry(
                action="workflow_claimed",
                actor="system",
                from_status=existing.get("rollout", {}).get("status", "open") if existing else "open",
                to_status="processing",
                reason="reprocess" if reprocess else "initial",
            )
        )
        placeholder = _processing_placeholder(incident, key, audit, previous=existing)
        claimed = self.state_store.replace_if_match(
            placeholder,
            expected_version=existing.get("_version") if existing else None,
            expected_etag=existing.get("_etag") if existing else None,
        )
        if claimed is None:
            latest = self.state_store.get(key)
            if latest is not None:
                latest_status = latest.get("rollout", {}).get("status", "")
                if latest_status in _IN_PROGRESS_STATUSES:
                    raise StateTransitionError(
                        f"Incident transition is already in progress (status={latest_status})."
                    )
                if not reprocess and latest_status in _WAITING_OR_FINAL_STATUSES:
                    return None, _result_from_record(latest, duplicate=True)
            raise StateTransitionError(
                f"Concurrent update detected while claiming incident '{key}'."
            )
        return claimed, None

    def _make_rollout_checkpoint_cb(self, holder: dict) -> Callable[[RolloutResult], None]:
        def on_progress(progress: RolloutResult) -> None:
            rollout_dict = progress.to_dict()
            holder["rollout"] = rollout_dict
            saved_rollout = dict(rollout_dict)
            saved_rollout["status"] = holder["doc"].get("rollout", {}).get("status", "approving")
            self._checkpoint(holder, {"rollout": saved_rollout})

        return on_progress

    def _execute_pipeline(
        self,
        incident: Incident,
        key: str,
        start: float,
        holder: dict,
        human_approved: Optional[bool] = None,
    ) -> WorkflowResult:
        logger.info("[2/5] Root Cause Analysis...")
        rca = _timed_stage("rca", lambda: self.rca_agent.analyze(incident))
        holder["rca"] = rca.to_dict()
        logger.info(" -> %s (%s)", rca.root_cause, rca.confidence)

        logger.info("[3/5] Code Fix Agent...")
        fix = _timed_stage("code_fix", lambda: self.fix_agent.propose_fix(incident, rca))
        holder["fix"] = fix.to_dict()
        if fix.pr_number or fix.pr_url:
            self._checkpoint(holder, {"rca": holder["rca"], "fix": holder["fix"]})
        logger.info(" -> %s | PR: %s", fix.fix_type, fix.pr_url or "N/A")

        logger.info("[4/5] SRE Reviewer...")
        review = _timed_stage("sre_review", lambda: self.review_agent.review(incident, rca, fix))
        holder["review"] = review.to_dict()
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
                on_progress=self._make_rollout_checkpoint_cb(holder),
            ),
        )
        holder["rollout"] = rollout.to_dict()
        logger.info(" -> %s | MTTR=%.2fm", rollout.status, rollout.actual_mttr_minutes)

        duration = round(time.time() - start, 2)
        success = rollout.status in ("deployed", "approved", "notified", "pending_approval")
        summary = _format_summary(incident, rca, fix, review, rollout, success)
        get_metrics().record_workflow(rollout.status, duration)
        audit = list(holder["doc"].get("audit_log", []))
        audit.append(
            _audit_entry(
                action="workflow_executed",
                actor="system",
                from_status="processing",
                to_status=rollout.status,
                reason=f"review={review.recommendation}",
            )
        )
        return WorkflowResult(
            incident=incident.to_dict(),
            rca=holder["rca"],
            fix=holder["fix"],
            review=holder["review"],
            rollout=holder["rollout"],
            total_duration_seconds=duration,
            success=success,
            summary=summary,
            incident_key=key,
            duplicate=False,
            audit_log=audit,
        )

    def _record_run_failure(self, holder: dict, exc: Exception) -> None:
        has_side_effect = _has_side_effect(holder["rollout"]) or bool(
            holder["fix"].get("pr_number")
        )
        new_status = "partial_failure" if has_side_effect else "failed"
        rollout = dict(holder["rollout"])
        rollout["status"] = new_status
        rollout["final_notes"] = f"Workflow {new_status}: {exc}"
        audit = list(holder["doc"].get("audit_log", []))
        audit.append(
            _audit_entry(
                action=f"workflow_{new_status}",
                actor="system",
                from_status="processing",
                to_status=new_status,
                reason=str(exc)[:500],
            )
        )
        failed = dict(holder["doc"])
        failed["rca"] = holder["rca"]
        failed["fix"] = holder["fix"]
        failed["review"] = holder["review"]
        failed["rollout"] = rollout
        failed["success"] = False
        failed["audit_log"] = audit
        saved = self.state_store.replace_if_match(
            failed,
            expected_version=holder["doc"].get("_version"),
            expected_etag=holder["doc"].get("_etag"),
        )
        if saved is None:
            logger.error(
                "CAS conflict persisting %s state for incident '%s'; "
                "manual reconciliation required.",
                new_status,
                holder["doc"].get("incident_key", ""),
            )

    def run(
        self,
        raw_alert: Optional[dict] = None,
        human_approved: Optional[bool] = None,
        reprocess: bool = False,
    ) -> Optional[WorkflowResult]:
        start = time.time()
        logger.info("[1/5] Alert Ingestor...")
        incident = _timed_stage("alert_ingestor", lambda: self.alert_agent.ingest(raw_alert))
        if incident is None:
            logger.info("No active alerts to process.")
            return None
        logger.info(" -> %s [%s]", incident.title, incident.severity)

        key = make_incident_key(incident.incident_id)
        with self._lock_incident(key):
            claimed, duplicate_result = self._claim_run(incident, key, reprocess)
            if duplicate_result is not None:
                return duplicate_result
            holder = {
                "doc": claimed,
                "rca": dict(claimed.get("rca", {})),
                "fix": dict(claimed.get("fix", {})),
                "review": dict(claimed.get("review", {})),
                "rollout": dict(claimed.get("rollout", {})),
            }
            try:
                result = self._execute_pipeline(
                    incident, key, start, holder, human_approved=human_approved
                )
            except Exception as exc:
                self._record_run_failure(holder, exc)
                raise

            saved = self.state_store.replace_if_match(
                result.to_dict(),
                expected_version=holder["doc"].get("_version"),
                expected_etag=holder["doc"].get("_etag"),
            )
            if saved is None:
                raise StateTransitionError(
                    f"Concurrent state modification detected while saving incident '{key}'."
                )
            return result

    def _validate_transition(self, record: dict, approved: bool) -> Optional[WorkflowResult]:
        """Validate state transition; return existing record if idempotent no-op."""
        current_status = record.get("rollout", {}).get("status", "")
        review_approved = bool(record.get("review", {}).get("approved", False))

        if current_status in _IN_PROGRESS_STATUSES:
            raise StateTransitionError(
                f"Incident transition is already in progress (status={current_status}). "
                "Use /recover only after verifying stale external state."
            )
        if approved and not review_approved:
            raise StateTransitionError(
                "Cannot approve an incident rejected by SRE safety review."
            )
        if current_status == "deployed":
            raise StateTransitionError(
                "Incident has already been deployed and cannot be modified."
            )
        if current_status == "partial_failure":
            raise StateTransitionError(
                "Incident is in status 'partial_failure' and requires manual reconciliation."
            )
        if record.get("rollout", {}).get("pr_merged"):
            raise StateTransitionError(
                "Remediation PR has already been merged and cannot be modified."
            )
        if approved and current_status == "approved":
            return _result_from_record(record, duplicate=True)
        if not approved and current_status == "rejected":
            return _result_from_record(record, duplicate=True)
        if approved and current_status == "rejected":
            raise StateTransitionError(
                "Rejected incidents cannot be approved directly; reprocess the incident instead."
            )
        return None

    def _claim_decision(self, record: dict, approved: bool, reviewer: str, reason: str) -> dict:
        old_status = record.get("rollout", {}).get("status", "unknown")
        pending_status = "approving" if approved else "rejecting"
        audit = list(record.get("audit_log", []))
        audit.append(
            _audit_entry(
                action="human_approve_claimed" if approved else "human_reject_claimed",
                actor=reviewer or "human",
                from_status=old_status,
                to_status=pending_status,
                reason=reason,
            )
        )
        claim_doc = dict(record)
        claim_doc["rollout"] = dict(record.get("rollout", {}), status=pending_status)
        claim_doc["audit_log"] = audit
        claimed = self.state_store.replace_if_match(
            claim_doc,
            expected_version=record.get("_version"),
            expected_etag=record.get("_etag"),
        )
        if claimed is None:
            raise StateTransitionError(
                "Concurrent state modification detected while applying decision."
            )
        return claimed

    def _handle_decision_exception(
        self,
        original_record: dict,
        holder: dict,
        reviewer: str,
        exc: Exception,
    ) -> None:
        if _has_side_effect(holder["rollout"]):
            partial = dict(holder["doc"])
            rollout = dict(holder["rollout"])
            rollout["status"] = "partial_failure"
            rollout["final_notes"] = (
                f"Partial failure after external side effect: {exc}"
            )
            audit = list(holder["doc"].get("audit_log", []))
            audit.append(
                _audit_entry(
                    action="rollout_partial_failure",
                    actor=reviewer or "human",
                    from_status=holder["doc"].get("rollout", {}).get("status", "approving"),
                    to_status="partial_failure",
                    reason=str(exc)[:500],
                )
            )
            partial["rollout"] = rollout
            partial["success"] = False
            partial["audit_log"] = audit
            saved = self.state_store.replace_if_match(
                partial,
                expected_version=holder["doc"].get("_version"),
                expected_etag=holder["doc"].get("_etag"),
            )
            if saved is None:
                logger.error(
                    "CAS conflict persisting partial_failure state for incident '%s'; "
                    "external side effects occurred and manual reconciliation is required.",
                    holder["doc"].get("incident_key", ""),
                )
            return

        reverted = self.state_store.replace_if_match(
            original_record,
            expected_version=holder["doc"].get("_version"),
            expected_etag=holder["doc"].get("_etag"),
        )
        if reverted is None:
            logger.error(
                "CAS conflict reverting incident '%s' after pre-side-effect failure; "
                "manual reconciliation required.",
                holder["doc"].get("incident_key", ""),
            )

    def decide_incident(
        self,
        identifier: str,
        approved: bool,
        reviewer: str = "human",
        reason: str = "",
    ) -> Optional[WorkflowResult]:
        """Apply a human approval/rejection decision with locking, CAS, and checkpointing."""
        if not (identifier or "").strip():
            return None
        key = make_incident_key(identifier)
        with self._lock_incident(key):
            record = self.state_store.get(identifier)
            if record is None:
                return None

            noop = self._validate_transition(record, approved)
            if noop is not None:
                return noop

            claimed = self._claim_decision(record, approved, reviewer, reason)
            holder = {"doc": claimed, "rollout": dict(claimed.get("rollout", {}))}
            start = time.time()
            old_status = record.get("rollout", {}).get("status", "unknown")
            incident = Incident(**record["incident"])
            fix = FixProposal(**record["fix"])
            review = ReviewResult(**record["review"])

            try:
                rollout = _timed_stage(
                    "change_manager",
                    lambda: self.change_agent.orchestrate_rollout(
                        incident,
                        fix,
                        review,
                        start,
                        human_approved=approved,
                        on_progress=self._make_rollout_checkpoint_cb(holder),
                    ),
                )
                holder["rollout"] = rollout.to_dict()
            except Exception as exc:
                self._handle_decision_exception(record, holder, reviewer, exc)
                raise

            get_metrics().record_approval("approved" if approved else "rejected")
            get_metrics().record_workflow(rollout.status, time.time() - start)
            success = rollout.status in ("deployed", "approved")
            rca_dict = record["rca"]

            class _RCASummary:
                root_cause = rca_dict.get("root_cause", "")

            summary = _format_summary(incident, _RCASummary(), fix, review, rollout, success)
            audit = list(holder["doc"].get("audit_log", []))
            audit.append(
                _audit_entry(
                    action="human_approve" if approved else "human_reject",
                    actor=reviewer or "human",
                    from_status=old_status,
                    to_status=rollout.status,
                    reason=reason,
                )
            )
            result = WorkflowResult(
                incident=record["incident"],
                rca=rca_dict,
                fix=record["fix"],
                review=record["review"],
                rollout=rollout.to_dict(),
                total_duration_seconds=round(time.time() - start, 2),
                success=success,
                summary=summary,
                incident_key=record.get("incident_key") or key,
                duplicate=False,
                audit_log=audit,
            )
            saved = self.state_store.replace_if_match(
                result.to_dict(),
                expected_version=holder["doc"].get("_version"),
                expected_etag=holder["doc"].get("_etag"),
            )
            if saved is None:
                raise StateTransitionError(
                    "Concurrent state modification detected while finalizing decision."
                )
            return result

    def recover_stale_claim(
        self,
        identifier: str,
        reviewer: str = "operator",
        reason: str = "",
        force: bool = False,
    ) -> Optional[WorkflowResult]:
        """Recover a stuck processing/approving/rejecting claim safely."""
        if not (identifier or "").strip():
            return None
        key = make_incident_key(identifier)
        lease_seconds = _claim_lease_seconds()
        with self._lock_incident(key):
            record = self.state_store.get(identifier)
            if record is None:
                return None

            status = record.get("rollout", {}).get("status", "")
            if status not in _IN_PROGRESS_STATUSES:
                raise StateTransitionError(
                    f"Incident is not stuck in an in-progress state (status={status})."
                )
            if not force and not _is_claim_stale(record, lease_seconds):
                raise StateTransitionError(
                    f"Claim is still within lease window ({lease_seconds}s); "
                    "wait for expiry or pass force=true after confirming worker termination."
                )

            rollout = dict(record.get("rollout", {}))
            has_external = _has_side_effect(rollout) or (
                status == "processing" and bool(record.get("fix", {}).get("pr_number"))
            )
            if has_external:
                target_status = "partial_failure"
            elif status == "processing":
                target_status = "failed"
            else:
                target_status = "pending_approval"

            rollout["status"] = target_status
            rollout["final_notes"] = (
                f"Recovered from stale '{status}' claim by {reviewer or 'operator'}."
            )
            audit = list(record.get("audit_log", []))
            audit.append(
                _audit_entry(
                    action="stale_claim_recovered",
                    actor=reviewer or "operator",
                    from_status=status,
                    to_status=target_status,
                    reason=reason or ("forced" if force else f"lease_expired>{lease_seconds}s"),
                )
            )
            updated = dict(record)
            updated["rollout"] = rollout
            updated["success"] = False
            updated["audit_log"] = audit
            saved = self.state_store.replace_if_match(
                updated,
                expected_version=record.get("_version"),
                expected_etag=record.get("_etag"),
            )
            if saved is None:
                raise StateTransitionError(
                    "Concurrent state modification detected during stale-claim recovery."
                )
            return _result_from_record(saved, duplicate=False)


if __name__ == "__main__":
    from observability.logging import configure_logging

    configure_logging()
    res = AgenticDevOpsOrchestrator().run()
    if res:
        print("\n" + "=" * 50)
        print(res.summary)
        with open("workflow_result.json", "w", encoding="utf-8") as fh:
            fh.write(res.to_json())
        print("\nSaved to workflow_result.json")
