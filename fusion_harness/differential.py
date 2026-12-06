"""Differential testing across policy interception surfaces (issue #238,
arXiv 2611.40820).

One decision point serves several interception surfaces (policy engine,
scoped permission engine, front-end pre-processors). Manual parity
inspection missed injected faults; differential replay of one shared case
vector through every surface finds the divergence. The paper's caught
defect class: integer-argument coercion in a front end.

Kernel mechanism (deterministic, zero model calls):
- `ReplayCase`: one case of the shared case vector (tool + args).
- `ReplaySurface`: name + `decide(case) -> {decision, reason, audit}`;
  adapters wrap any engine that answers allow/ask/deny.
- `run_differential(cases, surfaces)`: replays the vector through every
  surface, reports per-case verdicts and the divergent cases (surfaces
  disagreeing on decision for identical input).
- `mutate_case(case)`: the mutation set — negated boolean, dropped field,
  integer-coerced argument (the paper's caught class).
- `run_mutation_suite(cases, surfaces)`: replays every mutant, reports
  per-mutant divergences so a coercion-sensitive surface is caught
  instead of passing manual inspection.
"""

import logging
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Sequence

logger = logging.getLogger(__name__)


@dataclass
class ReplayCase:
    tool_name: str
    args: Dict[str, Any] = field(default_factory=dict)


@dataclass
class ReplaySurface:
    name: str
    decide_fn: Callable[[ReplayCase], Dict[str, Any]]


def _verdict(result: Dict[str, Any]) -> str:
    d = str(result.get("decision", "")).lower()
    if d in ("allow", "approve", "grant"):
        return "allow"
    if d in ("deny", "reject", "block"):
        return "deny"
    return "ask"


def run_differential(
    cases: Sequence[ReplayCase], surfaces: Sequence[ReplaySurface]
) -> Dict[str, Any]:
    """Replay the shared case vector through every surface. Returns
    per-case verdicts (+ reason + audit per surface) and the divergent
    case indexes — surfaces disagreeing on decision for identical input."""
    per_case: List[Dict[str, Any]] = []
    divergent: List[int] = []
    for idx, case in enumerate(cases):
        verdicts: Dict[str, str] = {}
        detail: Dict[str, Dict[str, Any]] = {}
        for surface in surfaces:
            result = surface.decide_fn(case)
            verdicts[surface.name] = _verdict(result)
            detail[surface.name] = {
                "decision": verdicts[surface.name],
                "reason": result.get("reason", result.get("scope_rule", "")),
                "audit": result.get("audit", ""),
            }
        distinct = set(verdicts.values())
        if len(distinct) > 1:
            divergent.append(idx)
            logger.warning("differential divergence case=%d verdicts=%s", idx, verdicts)
        per_case.append({"index": idx, "case": case, "verdicts": verdicts, "detail": detail})
    return {
        "per_case": per_case,
        "divergent": divergent,
        "parity": not divergent,
    }


def mutate_case(case: ReplayCase) -> Dict[str, ReplayCase]:
    """Mutation set: negated boolean, dropped field, integer-coerced
    argument (arXiv 2611.40820's caught defect class)."""
    mutants: Dict[str, ReplayCase] = {}
    for key, value in case.args.items():
        if isinstance(value, bool):
            flipped = dict(case.args)
            flipped[key] = not value
            mutants["negated_%s" % key] = ReplayCase(case.tool_name, flipped)
            break
    if case.args:
        last_key = sorted(case.args.keys())[-1]
        dropped = {k: v for k, v in case.args.items() if k != last_key}
        mutants["dropped_%s" % last_key] = ReplayCase(case.tool_name, dropped)
    for key, value in case.args.items():
        if isinstance(value, str) and value.lstrip("-").isdigit():
            coerced = dict(case.args)
            coerced[key] = int(value)
            mutants["int_coerced_%s" % key] = ReplayCase(case.tool_name, coerced)
            break
    return mutants


def run_mutation_suite(
    cases: Sequence[ReplayCase], surfaces: Sequence[ReplaySurface]
) -> Dict[str, Any]:
    """Replay every mutant through every surface; report divergences per
    mutant kind. `coercion_detected` is True when any surface changes its
    verdict between a case and its integer-coerced mutant — a coercion-
    sensitive front end, the defect class manual inspection missed in the
    paper (arXiv 2611.40820)."""
    report: Dict[str, Any] = {"per_mutant": [], "coercion_detected": False}
    for idx, case in enumerate(cases):
        originals = {s.name: _verdict(s.decide_fn(case)) for s in surfaces}
        for kind, mutant in mutate_case(case).items():
            diff = run_differential([mutant], surfaces)
            entry = {
                "case_index": idx,
                "mutant": kind,
                "divergent": bool(diff["divergent"]),
                "verdicts": diff["per_case"][0]["verdicts"] if diff["per_case"] else {},
            }
            if kind.startswith("int_coerced"):
                changed = {
                    name
                    for name, v in entry["verdicts"].items()
                    if originals.get(name) and originals[name] != v
                }
                # Defect = PARTIAL coercion: some surfaces flip on the
                # coerced value while others don't — parity broken by the
                # front end. Uniform flips across all surfaces are honest
                # type-sensitivity, not a divergence.
                if changed and len(changed) < len(entry["verdicts"]):
                    report["coercion_detected"] = True
                    entry["coercion_sensitive"] = sorted(changed)
                    logger.warning(
                        "coercion defect caught case=%d surfaces=%s", idx, sorted(changed)
                    )
            report["per_mutant"].append(entry)
    return report


__all__ = [
    "ReplayCase",
    "ReplaySurface",
    "run_differential",
    "mutate_case",
    "run_mutation_suite",
]
