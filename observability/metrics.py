"""
Lightweight thread-safe metrics registry with Prometheus text exposition.
"""
import threading
from collections import defaultdict
from typing import Dict


def _escape_label(value: str) -> str:
    """Escape Prometheus text format label values per exposition spec 0.0.4."""
    return str(value).replace("\\", "\\\\").replace("\n", "\\n").replace('"', '\\"')


class MetricsRegistry:
    """Tracks workflow counts, stage durations, and approval decisions."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._workflows_total: Dict[str, int] = defaultdict(int)
        self._workflow_duration_sum: float = 0.0
        self._workflow_duration_count: int = 0
        self._stage_duration_sum: Dict[str, float] = defaultdict(float)
        self._stage_duration_count: Dict[str, int] = defaultdict(int)
        self._approvals_total: Dict[str, int] = defaultdict(int)
        self._retries_total: int = 0

    def record_workflow(self, status: str, duration_seconds: float) -> None:
        with self._lock:
            self._workflows_total[status] += 1
            self._workflow_duration_sum += max(0.0, float(duration_seconds))
            self._workflow_duration_count += 1

    def record_stage(self, stage: str, duration_seconds: float) -> None:
        with self._lock:
            self._stage_duration_sum[stage] += max(0.0, float(duration_seconds))
            self._stage_duration_count[stage] += 1

    def record_approval(self, decision: str) -> None:
        with self._lock:
            self._approvals_total[decision] += 1

    def record_retry(self) -> None:
        with self._lock:
            self._retries_total += 1

    def snapshot(self) -> dict:
        with self._lock:
            avg_duration = (
                self._workflow_duration_sum / self._workflow_duration_count
                if self._workflow_duration_count
                else 0.0
            )
            return {
                "workflows_total": dict(self._workflows_total),
                "workflow_duration_sum": round(self._workflow_duration_sum, 4),
                "workflow_duration_count": self._workflow_duration_count,
                "workflow_duration_avg": round(avg_duration, 4),
                "stage_duration_sum": {
                    k: round(v, 4) for k, v in self._stage_duration_sum.items()
                },
                "stage_duration_count": dict(self._stage_duration_count),
                "approvals_total": dict(self._approvals_total),
                "retries_total": self._retries_total,
            }

    def prometheus_text(self) -> str:
        """Render metrics in Prometheus text exposition format 0.0.4."""
        snap = self.snapshot()
        lines = [
            "# HELP devops_copilot_workflows_total Total workflow runs by final status.",
            "# TYPE devops_copilot_workflows_total counter",
        ]
        for status, count in sorted(snap["workflows_total"].items()):
            lines.append(
                f'devops_copilot_workflows_total{{status="{_escape_label(status)}"}} {count}'
            )

        lines.extend([
            "# HELP devops_copilot_workflow_duration_seconds Total workflow duration.",
            "# TYPE devops_copilot_workflow_duration_seconds summary",
            f"devops_copilot_workflow_duration_seconds_sum {snap['workflow_duration_sum']}",
            f"devops_copilot_workflow_duration_seconds_count {snap['workflow_duration_count']}",
            "# HELP devops_copilot_stage_duration_seconds Total stage duration by stage name.",
            "# TYPE devops_copilot_stage_duration_seconds summary",
        ])
        for stage in sorted(snap["stage_duration_count"]):
            safe_stage = _escape_label(stage)
            lines.append(
                f'devops_copilot_stage_duration_seconds_sum{{stage="{safe_stage}"}} '
                f"{snap['stage_duration_sum'][stage]}"
            )
            lines.append(
                f'devops_copilot_stage_duration_seconds_count{{stage="{safe_stage}"}} '
                f"{snap['stage_duration_count'][stage]}"
            )

        lines.extend([
            "# HELP devops_copilot_approvals_total Human approval decisions.",
            "# TYPE devops_copilot_approvals_total counter",
        ])
        for decision, count in sorted(snap["approvals_total"].items()):
            lines.append(
                f'devops_copilot_approvals_total{{decision="{_escape_label(decision)}"}} {count}'
            )

        lines.extend([
            "# HELP devops_copilot_retries_total Total transient operation retries.",
            "# TYPE devops_copilot_retries_total counter",
            f"devops_copilot_retries_total {snap['retries_total']}",
        ])
        return "\n".join(lines) + "\n"

    def reset(self) -> None:
        with self._lock:
            self._workflows_total.clear()
            self._workflow_duration_sum = 0.0
            self._workflow_duration_count = 0
            self._stage_duration_sum.clear()
            self._stage_duration_count.clear()
            self._approvals_total.clear()
            self._retries_total = 0


_DEFAULT_METRICS = MetricsRegistry()


def get_metrics() -> MetricsRegistry:
    return _DEFAULT_METRICS
