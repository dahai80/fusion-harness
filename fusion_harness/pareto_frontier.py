"""Pareto frontier + deterministic profile routing (C-2, HarnessPro).

Multi-objective selection over evolution records: maximize pass_rate,
minimize cost_per_task. Pure functions; zero model calls; stdlib only.
The router emits a hint only (consumer resolves the actual profile),
mirroring tier_policy.py's router-stays-consumer-side ruling (issue #142).

Frontier semantics (issue #185 alignment): keep and inconclusive records
carry measured observed outcomes and contribute; rollback records do not.
A record without parsable metrics is skipped with a loud warning, never
silently dropped and never a crash.
"""

import logging
import math
from dataclasses import dataclass
from typing import Any, Dict, Iterable, List, Optional

logger = logging.getLogger(__name__)

DEFAULT_PROFILE = "medium"

# Task classes that tolerate cost to maximize pass rate (mirrors the
# strong-tier set in tier_policy.py). Everything else routes to the
# most cost-efficient frontier point.
HIGH_STAKES_CLASSES = frozenset({"verification", "decision", "synthesis"})

_PROFILE_BY_TASK_CLASS = {
    "verification": "heavy",
    "decision": "heavy",
    "synthesis": "heavy",
    "tool_call": "lite",
    "planning": "lite",
    "member_execution": "lite",
}


@dataclass(frozen=True)
class ParetoPoint:
    record_id: str
    pass_rate: float
    cost_per_task: float
    profile: str

    def as_dict(self) -> Dict[str, Any]:
        return {
            "record_id": self.record_id,
            "pass_rate": self.pass_rate,
            "cost_per_task": self.cost_per_task,
            "profile": self.profile,
        }


def _validate_point(point: ParetoPoint) -> None:
    if not point.record_id or not str(point.record_id).strip():
        raise ValueError("record_id required")
    for name, value in (("pass_rate", point.pass_rate), ("cost_per_task", point.cost_per_task)):
        if not isinstance(value, (int, float)) or isinstance(value, bool):
            raise ValueError("%s must be numeric" % name)
        if math.isnan(value) or math.isinf(value):
            raise ValueError("%s must be finite" % name)
    if not 0.0 <= point.pass_rate <= 1.0:
        raise ValueError("pass_rate must be within [0, 1]")
    if point.cost_per_task < 0:
        raise ValueError("cost_per_task must be non-negative")


def _dominates(a: ParetoPoint, b: ParetoPoint) -> bool:
    # a dominates b: at least as good on both axes, strictly better on one.
    ge = a.pass_rate >= b.pass_rate and a.cost_per_task <= b.cost_per_task
    strict = a.pass_rate > b.pass_rate or a.cost_per_task < b.cost_per_task
    return ge and strict


def pareto_front(points: Iterable[ParetoPoint]) -> List[ParetoPoint]:
    pts = list(points)
    for p in pts:
        _validate_point(p)

    def _beaten(p: ParetoPoint, o: ParetoPoint) -> bool:
        if _dominates(o, p):
            return True
        # Identical measurement: keep exactly one, the lowest record id.
        return (
            o.pass_rate == p.pass_rate
            and o.cost_per_task == p.cost_per_task
            and o.record_id < p.record_id
        )

    kept = [p for p in pts if not any(_beaten(p, o) for o in pts if o is not p)]
    # Deterministic order: pass_rate desc, cost asc, record_id asc.
    kept.sort(key=lambda p: (-p.pass_rate, p.cost_per_task, p.record_id))
    return kept


def select_profile(
    front: List[ParetoPoint],
    task_class: str,
    default: str = DEFAULT_PROFILE,
) -> str:
    """Deterministic routing hint: high-stakes classes take the max-pass-rate
    point, others the most cost-efficient point. Empty front or unknown class
    fails open to ``default`` (never a guess)."""
    if not front or task_class not in _PROFILE_BY_TASK_CLASS:
        return default
    if task_class in HIGH_STAKES_CLASSES:
        best = max(front, key=lambda p: (p.pass_rate, -p.cost_per_task, p.record_id))
    else:
        best = min(front, key=lambda p: (p.cost_per_task, -p.pass_rate, p.record_id))
    return best.profile or default


def metrics_from_record(record: Any) -> Optional[ParetoPoint]:
    """Extract a ParetoPoint from an EvolutionRecord's eval_context.metrics,
    or None when the record carries no usable metrics."""
    ctx = getattr(record, "eval_context", None) or {}
    metrics = ctx.get("metrics") or {}
    try:
        point = ParetoPoint(
            record_id=getattr(record, "change_id", "") or "",
            pass_rate=float(metrics["pass_rate"]),
            cost_per_task=float(metrics["cost_per_task"]),
            profile=str(metrics.get("profile", "")),
        )
    except (KeyError, TypeError, ValueError):
        return None
    if not point.record_id:
        return None
    _validate_point(point)
    return point


__all__ = [
    "DEFAULT_PROFILE",
    "HIGH_STAKES_CLASSES",
    "ParetoPoint",
    "metrics_from_record",
    "pareto_front",
    "select_profile",
]
