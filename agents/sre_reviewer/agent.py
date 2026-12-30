"""
SRE Reviewer Agent - Validates fixes for SLO, blast radius, risk, compliance.
"""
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

_DANGEROUS_PATTERNS = (
    (re.compile(r"\brm\s+-rf\b", re.IGNORECASE), "Destructive filesystem deletion command detected"),
    (re.compile(r"\bDROP\s+TABLE\b", re.IGNORECASE), "Destructive SQL DROP TABLE detected"),
    (re.compile(r"\bTRUNCATE\s+TABLE\b", re.IGNORECASE), "Destructive SQL TRUNCATE TABLE detected"),
    (re.compile(r"--force\b", re.IGNORECASE), "Force flag detected in remediation command"),
    (
        re.compile(r"(api[_-]?key|password|secret|token)\s*[:=]\s*['\"][^'\"]+['\"]", re.IGNORECASE),
        "Potential hardcoded credential detected in patch",
    ),
)


@dataclass
class ReviewResult:
    incident_id: str
    approved: bool
    risk_score: int
    risk_level: str
    slo_impact: str
    blast_radius: str
    security_concerns: list
    compliance_passed: bool
    reviewer_notes: str
    recommendation: str
    conditions: list

    def to_dict(self) -> dict:
        return asdict(self)

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), indent=2)


class SREReviewerAgent:
    """Agent 4: Safety gate - risk, SLO, blast radius, compliance."""

    SLO_POLICIES = {
        "payment-service": {"slo": 99.9, "budget": 0.3},
        "api-gateway": {"slo": 99.99, "budget": 0.05},
        "default": {"slo": 99.0, "budget": 2.0},
    }

    RISK_THRESHOLDS = {
        "low": 30,
        "medium": 60,
        "high": 85,
    }

    SYSTEM_PROMPT = (
        "You are a senior SRE doing a safety review of a proposed production change. "
        "Evaluate risk, SLO impact, blast radius, and security. Respond in JSON."
    )

    def __init__(self, demo_mode: Optional[bool] = None):
        endpoint = os.environ.get("AZURE_OPENAI_ENDPOINT", "")
        api_key = os.environ.get("AZURE_OPENAI_API_KEY", "")
        self.deployment = os.environ.get("AZURE_OPENAI_DEPLOYMENT", "gpt-4o")
        self.api_version = os.environ.get("AZURE_OPENAI_API_VERSION", "2024-02-01")
        self.risk_threshold = os.environ.get("RISK_THRESHOLD", "medium").lower()

        if demo_mode is None:
            self.demo_mode = not bool(endpoint and api_key)
        else:
            self.demo_mode = demo_mode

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
                logger.warning("AzureOpenAI init failed (%s); using rule-based review.", exc)
                self.demo_mode = True

        logger.info(
            "SREReviewerAgent initialized (demo_mode=%s, risk_threshold=%s).",
            self.demo_mode,
            self.risk_threshold,
        )

    def review(self, incident, rca, fix) -> ReviewResult:
        policy = self.SLO_POLICIES.get(incident.service_name, self.SLO_POLICIES["default"])
        if self.demo_mode or not self.openai_client:
            result = self._rule_based_review(incident, fix, policy)
        else:
            result = self._call_openai(incident, rca, fix, policy)
        return self._apply_policies(result)

    def _scan_security_concerns(self, patch_content: str) -> list:
        concerns = []
        for pattern, message in _DANGEROUS_PATTERNS:
            if pattern.search(patch_content or ""):
                concerns.append(message)
        return concerns

    def _rule_based_review(self, incident, fix, policy: dict) -> ReviewResult:
        security_concerns = self._scan_security_concerns(fix.patch_content)
        is_rollback = fix.fix_type == "rollback"
        base_score = 20 if is_rollback else 50
        if fix.risk_level == "high":
            base_score = max(base_score, 75)
        elif fix.risk_level == "medium" and not is_rollback:
            base_score = max(base_score, 50)
        if security_concerns:
            base_score = max(base_score, 90)

        risk_level = (
            "low" if base_score <= 30 else "medium" if base_score <= 60 else "high"
        )
        approved = not security_concerns and base_score <= 60
        recommendation = (
            "reject"
            if security_concerns or base_score > 60
            else ("approve" if is_rollback else "approve_with_conditions")
        )
        conditions = [] if is_rollback else ["Verify in staging first"]
        notes = (
            f"Rule-based review for {incident.service_name or 'service'} "
            f"(SLO={policy['slo']}%, budget_left={policy['budget']}%): "
            f"fix_type={fix.fix_type}, risk_score={base_score}."
        )
        return ReviewResult(
            incident_id=incident.incident_id,
            approved=approved,
            risk_score=base_score,
            risk_level=risk_level,
            slo_impact="minor" if base_score <= 40 else "moderate",
            blast_radius="single-service",
            security_concerns=security_concerns,
            compliance_passed=not security_concerns,
            reviewer_notes=notes,
            recommendation=recommendation,
            conditions=conditions,
        )

    def _call_openai(self, incident, rca, fix, policy: dict) -> ReviewResult:
        prompt = (
            f"INCIDENT: {incident.title} | severity={incident.severity} | service={incident.service_name}\n"
            f"ROOT_CAUSE: {rca.root_cause}\nFIX_TYPE: {fix.fix_type}\nRISK: {fix.risk_level}\n"
            f"PATCH: {fix.patch_content[:500]}\n"
            f"SLO={policy['slo']}% | ERROR_BUDGET_LEFT={policy['budget']}%\n\n"
            'JSON: {"risk_score":25,"risk_level":"low","slo_impact":"minor",'
            '"blast_radius":"single-service","security_concerns":[],'
            '"compliance_passed":true,"reviewer_notes":"...",'
            '"recommendation":"approve","conditions":[]}'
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
                operation_name="sre_reviewer_openai_review",
            )
            raw = json.loads(resp.choices[0].message.content)
            local_concerns = self._scan_security_concerns(fix.patch_content)
            combined_concerns = list(dict.fromkeys(raw.get("security_concerns", []) + local_concerns))
            approved = raw.get("recommendation", "reject") in (
                "approve",
                "approve_with_conditions",
            )
            score = max(0, min(100, int(raw.get("risk_score", 50))))
            return ReviewResult(
                incident_id=incident.incident_id,
                approved=approved,
                risk_score=score,
                risk_level=raw.get("risk_level", "medium"),
                slo_impact=raw.get("slo_impact", "minor"),
                blast_radius=raw.get("blast_radius", "single-service"),
                security_concerns=combined_concerns,
                compliance_passed=bool(raw.get("compliance_passed", True)),
                reviewer_notes=raw.get("reviewer_notes", ""),
                recommendation=raw.get("recommendation", "approve_with_conditions"),
                conditions=raw.get("conditions", []),
            )
        except Exception as exc:
            logger.error("SRE review failed: %s", exc)
            return self._rule_based_review(incident, fix, policy)

    def _apply_policies(self, review: ReviewResult) -> ReviewResult:
        review.risk_score = max(0, min(100, int(review.risk_score)))
        max_score = self.RISK_THRESHOLDS.get(self.risk_threshold, 60)

        if review.risk_score > max_score:
            review.approved = False
            review.recommendation = "reject"
            review.reviewer_notes += (
                f" [Auto-rejected: risk_score={review.risk_score} exceeds "
                f"threshold={self.risk_threshold} ({max_score})]"
            )
        if review.security_concerns:
            review.approved = False
            review.compliance_passed = False
            review.recommendation = "reject"
            review.reviewer_notes += " [Auto-rejected: security concerns detected]"
        if not review.compliance_passed:
            review.approved = False
            review.recommendation = "reject"
            if "[Auto-rejected: compliance failed]" not in review.reviewer_notes:
                review.reviewer_notes += " [Auto-rejected: compliance failed]"
        if review.blast_radius == "platform-wide" and review.risk_score > 40:
            review.approved = False
            review.recommendation = "reject"
            condition = "Platform-wide change requires manual SRE sign-off."
            if condition not in review.conditions:
                review.conditions.append(condition)
        return review


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    import sys

    sys.path.insert(0, "../..")
    from agents.alert_ingestor.agent import AlertIngestorAgent
    from agents.code_fix_agent.agent import CodeFixAgent
    from agents.rca_agent.agent import RCAAgent

    inc = AlertIngestorAgent().ingest()
    rca = RCAAgent().analyze(inc)
    fix = CodeFixAgent().propose_fix(inc, rca)
    result = SREReviewerAgent().review(inc, rca, fix)
    print(result.to_json())
