"""
Code Fix Agent - Proposes patches/rollbacks and creates GitHub PRs.
"""
import hashlib
import json
import logging
import os
import re
from dataclasses import asdict, dataclass
from typing import Optional

from dotenv import load_dotenv

from integrations.resilience import retry_with_backoff

load_dotenv()
logger = logging.getLogger(__name__)


@dataclass
class FixProposal:
    incident_id: str
    fix_type: str
    title: str
    description: str
    patch_content: str
    target_file: str
    pr_url: str = ""
    pr_number: int = 0
    risk_level: str = "medium"
    estimated_mttr_minutes: int = 10

    def to_dict(self) -> dict:
        return asdict(self)

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), indent=2)


def build_fix_branch_name(incident_id: str) -> str:
    """Create a short, valid, collision-resistant Git branch name for an incident."""
    digest = hashlib.sha256((incident_id or "incident").encode("utf-8")).hexdigest()[:8]
    tail = (incident_id or "incident").rstrip("/").split("/")[-1]
    slug = re.sub(r"[^a-zA-Z0-9-]+", "-", tail).strip("-").lower()[:24] or "incident"
    return f"fix/incident-{slug}-{digest}"


class CodeFixAgent:
    """Agent 3: Generates fix proposals and creates GitHub PRs."""

    SYSTEM_PROMPT = (
        "You are an expert DevOps engineer. Given an incident and root cause, "
        "propose the best fix. Prefer rollback for critical issues. Respond in JSON."
    )

    def __init__(self, demo_mode: Optional[bool] = None):
        endpoint = os.environ.get("AZURE_OPENAI_ENDPOINT", "")
        api_key = os.environ.get("AZURE_OPENAI_API_KEY", "")
        self.deployment = os.environ.get("AZURE_OPENAI_DEPLOYMENT", "gpt-4o")
        self.api_version = os.environ.get("AZURE_OPENAI_API_VERSION", "2024-02-01")
        self.github_token = os.environ.get("GITHUB_TOKEN", "")
        self.repo_owner = os.environ.get("GITHUB_REPO_OWNER", "")
        self.repo_name = os.environ.get("GITHUB_REPO_NAME", "")
        self.default_branch = os.environ.get("GITHUB_DEFAULT_BRANCH", "main")

        if demo_mode is None:
            self.demo_mode = not bool(endpoint and api_key)
        else:
            self.demo_mode = demo_mode

        self.openai_client = None
        self.gh = None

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

        if not self.demo_mode and self.github_token:
            try:
                from github import Github

                self.gh = Github(self.github_token)
            except Exception as exc:
                logger.warning("GitHub client init failed (%s); PR creation disabled.", exc)

        logger.info("CodeFixAgent initialized (demo_mode=%s).", self.demo_mode)

    def propose_fix(self, incident, rca) -> FixProposal:
        if self.demo_mode or not self.openai_client:
            return self._fallback_fix(incident, rca)
        proposal = self._call_openai(incident, rca)
        if self.gh and self.repo_owner and self.repo_name:
            proposal = self._create_github_pr(proposal, incident, rca)
        return proposal

    def _call_openai(self, incident, rca) -> FixProposal:
        prompt = (
            f"INCIDENT: {incident.title} (severity={incident.severity})\n"
            f"ROOT_CAUSE: {rca.root_cause}\nAFFECTED: {rca.affected_component}\n"
            f"ACTION: {rca.recommended_action}\n\n"
            'JSON schema: {"fix_type":"rollback|code_patch|config_change","title":"...",'
            '"description":"...","patch_content":"...","target_file":"...",'
            '"risk_level":"low|medium|high","estimated_mttr_minutes":8}'
        )
        try:
            resp = retry_with_backoff(
                lambda: self.openai_client.chat.completions.create(
                    model=self.deployment,
                    messages=[
                        {"role": "system", "content": self.SYSTEM_PROMPT},
                        {"role": "user", "content": prompt},
                    ],
                    temperature=0.1,
                    response_format={"type": "json_object"},
                ),
                operation_name="code_fix_openai_propose",
            )
            raw = json.loads(resp.choices[0].message.content)
            return FixProposal(
                incident_id=incident.incident_id,
                fix_type=raw.get("fix_type", "rollback"),
                title=raw.get("title", f"fix: remediate {incident.title[:60]}"),
                description=raw.get("description", ""),
                patch_content=raw.get("patch_content", ""),
                target_file=raw.get("target_file", "N/A"),
                risk_level=raw.get("risk_level", "medium"),
                estimated_mttr_minutes=raw.get("estimated_mttr_minutes", 10),
            )
        except Exception as exc:
            logger.error("OpenAI fix failed: %s", exc)
            return self._fallback_fix(incident, rca)

    def _fallback_fix(self, incident, rca) -> FixProposal:
        service = incident.service_name or "target-service"
        return FixProposal(
            incident_id=incident.incident_id,
            fix_type="rollback",
            title=f"fix: rollback {service} to last stable version",
            description=f"Rollback for: {incident.title}\nRoot cause: {rca.root_cause}",
            patch_content=f"kubectl rollout undo deployment/{service}",
            target_file=f"k8s/{service}.yaml",
            risk_level="low",
            estimated_mttr_minutes=8,
        )

    def _create_github_pr(self, proposal: FixProposal, incident, rca) -> FixProposal:
        try:
            from github import GithubException

            repo = self.gh.get_repo(f"{self.repo_owner}/{self.repo_name}")
            branch = build_fix_branch_name(incident.incident_id)
            sha = repo.get_branch(self.default_branch).commit.sha
            try:
                repo.create_git_ref(ref=f"refs/heads/{branch}", sha=sha)
            except GithubException as exc:
                if exc.status != 422:
                    raise

            fix_file = f"fixes/{branch.replace('/', '-')}.md"
            fix_md = (
                f"# {proposal.title}\n\n"
                f"**Incident:** {incident.title}\n"
                f"**Root Cause:** {rca.root_cause}\n"
                f"**Type:** {proposal.fix_type}\n"
                f"**Risk:** {proposal.risk_level}\n\n"
                f"## Patch\n```\n{proposal.patch_content}\n```\n"
            )
            try:
                repo.create_file(
                    fix_file,
                    f"fix: remediation for {incident.incident_id[:30]}",
                    fix_md,
                    branch=branch,
                )
            except GithubException as exc:
                if exc.status == 422:
                    existing = repo.get_contents(fix_file, ref=branch)
                    repo.update_file(
                        fix_file,
                        f"fix: update remediation for {incident.incident_id[:30]}",
                        fix_md,
                        existing.sha,
                        branch=branch,
                    )
                else:
                    raise

            pr = repo.create_pull(
                title=proposal.title,
                body=(
                    f"{proposal.description}\n\n---\n\n"
                    "Auto-generated by **Agentic DevOps Copilot**\n\n"
                    f"Incident: `{incident.incident_id}` | "
                    f"Severity: `{incident.severity}`."
                ),
                head=branch,
                base=self.default_branch,
            )
            proposal.pr_url = pr.html_url
            proposal.pr_number = pr.number
            logger.info("Created PR #%d: %s", pr.number, pr.html_url)
        except Exception as exc:
            logger.error("PR creation failed: %s", exc)
        return proposal


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    import sys

    sys.path.insert(0, "../..")
    from agents.alert_ingestor.agent import AlertIngestorAgent
    from agents.rca_agent.agent import RCAAgent

    inc = AlertIngestorAgent().ingest()
    rca = RCAAgent().analyze(inc)
    fix = CodeFixAgent().propose_fix(inc, rca)
    print(fix.to_json())
