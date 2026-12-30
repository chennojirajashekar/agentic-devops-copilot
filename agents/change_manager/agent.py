"""
Change Manager Agent - Orchestrates rollout with human approval and CI/CD.
"""
import json
import logging
import os
import time
from dataclasses import asdict, dataclass
from typing import Optional

from dotenv import load_dotenv

load_dotenv()
logger = logging.getLogger(__name__)


@dataclass
class RolloutResult:
    incident_id: str
    status: str
    deployment_triggered: bool
    pipeline_url: str
    pr_merged: bool
    actual_mttr_minutes: float
    actions_taken: list
    final_notes: str

    def to_dict(self) -> dict:
        return asdict(self)

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), indent=2)


class ChangeManagerAgent:
    """Agent 5: Orchestrates rollout - approval gates, CI/CD, PR merge."""

    def __init__(self, demo_mode: Optional[bool] = None):
        self.github_token = os.environ.get("GITHUB_TOKEN", "")
        self.repo_owner = os.environ.get("GITHUB_REPO_OWNER", "")
        self.repo_name = os.environ.get("GITHUB_REPO_NAME", "")
        self.automation_level = os.environ.get("AUTOMATION_LEVEL", "semi-auto").lower()
        self.human_approval = (
            os.environ.get("HUMAN_APPROVAL_REQUIRED", "true").lower() == "true"
        )

        if demo_mode is None:
            self.demo_mode = not bool(self.github_token)
        else:
            self.demo_mode = demo_mode

        self.gh = None
        if not self.demo_mode and self.github_token:
            try:
                from github import Github

                self.gh = Github(self.github_token)
            except Exception as exc:
                logger.warning("GitHub init failed (%s); running without remote actions.", exc)

        logger.info(
            "ChangeManagerAgent initialized (level=%s, demo_mode=%s).",
            self.automation_level,
            self.demo_mode,
        )

    def orchestrate_rollout(
        self,
        incident,
        fix,
        review,
        start_time: float,
        human_approved: Optional[bool] = None,
    ) -> RolloutResult:
        actions: list = []
        result = RolloutResult(
            incident_id=incident.incident_id,
            status="pending_approval",
            deployment_triggered=False,
            pipeline_url="",
            pr_merged=False,
            actual_mttr_minutes=0.0,
            actions_taken=actions,
            final_notes="",
        )

        # Gate 1: SRE approval
        if not review.approved:
            result.status = "rejected"
            result.final_notes = f"Rejected: {review.reviewer_notes}"
            actions.append(f"SRE REJECTED: {review.recommendation}")
            return self._finalize(result, start_time)

        actions.append(f"SRE approved (risk={review.risk_score}/{review.risk_level})")

        # Gate 2: Automation level & human approval
        if self.automation_level == "notify-only":
            result.status = "notified"
            actions.append("Notify-only mode: deployment and PR merge skipped.")
            result.final_notes = (
                f"Notification sent for fix={fix.fix_type}; manual action required."
            )
            return self._finalize(result, start_time)

        if self.human_approval and self.automation_level != "full-auto":
            if human_approved is False:
                result.status = "rejected"
                actions.append("Human approval: REJECTED.")
                result.final_notes = "Rejected by human reviewer."
                return self._finalize(result, start_time)
            if human_approved is True:
                actions.append("Human approval: APPROVED.")
            elif self.demo_mode:
                actions.append("Human approval: AUTO-APPROVED (demo mode).")
            else:
                result.status = "pending_approval"
                actions.append("Human approval required before deployment/merge.")
                result.final_notes = (
                    f"Awaiting human approval for fix={fix.fix_type} "
                    f"(PR=#{fix.pr_number or 'N/A'})."
                )
                return self._finalize(result, start_time)
        else:
            actions.append(f"Auto-approved (level={self.automation_level}).")

        result.status = "approved"

        # Step 3: Trigger CI/CD
        pipeline_url = self._trigger_pipeline(incident, fix, actions)
        if pipeline_url:
            result.deployment_triggered = True
            result.pipeline_url = pipeline_url

        # Step 4: Merge PR
        if fix.pr_number and fix.pr_number > 0:
            result.pr_merged = self._merge_pr(fix.pr_number, actions)

        result.status = "deployed" if result.deployment_triggered else "approved"
        result.final_notes = (
            f"Fix={fix.fix_type} | PR=#{fix.pr_number or 'N/A'} | "
            f"Deployment={'triggered' if result.deployment_triggered else 'manual'}"
        )
        return self._finalize(result, start_time)

    def _trigger_pipeline(self, incident, fix, actions: list) -> str:
        if self.demo_mode or not (self.gh and self.repo_owner and self.repo_name):
            actions.append("Pipeline: skipped (demo mode or GitHub not configured).")
            return ""
        try:
            repo = self.gh.get_repo(f"{self.repo_owner}/{self.repo_name}")
            workflows = list(repo.get_workflows())
            deploy_wf = next((w for w in workflows if "deploy" in w.name.lower()), None)
            url = f"https://github.com/{self.repo_owner}/{self.repo_name}/actions"
            if deploy_wf:
                deploy_wf.create_dispatch(
                    ref="main",
                    inputs={
                        "incident_id": incident.incident_id[:50],
                        "fix_type": fix.fix_type,
                    },
                )
                actions.append(f"GitHub Actions triggered: {url}")
                return url
            actions.append(f"No deploy workflow found. Manual: {url}")
            return ""
        except Exception as exc:
            logger.error("Pipeline trigger failed: %s", exc)
            actions.append(f"Pipeline failed: {exc}")
            return ""

    def _merge_pr(self, pr_number: int, actions: list) -> bool:
        if self.demo_mode or not (self.gh and self.repo_owner and self.repo_name):
            actions.append(f"PR #{pr_number} merge skipped (demo mode or GitHub not configured).")
            return False
        try:
            repo = self.gh.get_repo(f"{self.repo_owner}/{self.repo_name}")
            pr = repo.get_pull(pr_number)
            if pr.mergeable is True:
                pr.merge(
                    commit_title=f"[auto] {pr.title}",
                    commit_message="Merged by Agentic DevOps Copilot.",
                    merge_method="squash",
                )
                actions.append(f"PR #{pr_number} merged.")
                return True
            if pr.mergeable is None:
                actions.append(f"PR #{pr_number} mergeability still being calculated; skipped.")
                return False
            actions.append(f"PR #{pr_number} not mergeable.")
            return False
        except Exception as exc:
            logger.error("Merge failed: %s", exc)
            actions.append(f"Merge error: {exc}")
            return False

    def _finalize(self, result: RolloutResult, start_time: float) -> RolloutResult:
        result.actual_mttr_minutes = round(max(0.0, time.time() - start_time) / 60, 2)
        logger.info(
            "Rollout done: status=%s MTTR=%.2fm",
            result.status,
            result.actual_mttr_minutes,
        )
        return result


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    import sys

    sys.path.insert(0, "../..")
    from agents.alert_ingestor.agent import AlertIngestorAgent
    from agents.code_fix_agent.agent import CodeFixAgent
    from agents.rca_agent.agent import RCAAgent
    from agents.sre_reviewer.agent import SREReviewerAgent

    t0 = time.time()
    inc = AlertIngestorAgent().ingest()
    rca = RCAAgent().analyze(inc)
    fix = CodeFixAgent().propose_fix(inc, rca)
    review = SREReviewerAgent().review(inc, rca, fix)
    rollout = ChangeManagerAgent().orchestrate_rollout(inc, fix, review, t0)
    print(rollout.to_json())
