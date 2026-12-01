"""Fixture satisfiability probe: partition fixtures into signal-carrying
and structural-zero sets BEFORE a scoring run.

Motivation (E4b replay, prereg deviations section 6): a candidate won
5/8 fixtures on real data yet every aggregate gate refused — three
fixtures scored zero on BOTH arms (markers unsatisfiable for any
prompt), and the tie mass pinned the permutation floor above alpha
regardless of stat (mean p=0.0625, trimmed_mean p=0.1250). Trimming
corrects outlier magnitude, not tie mass: containment/oracle
satisfiability is upstream of stat choice.

partition_satisfiability scores each fixture a few times with both arms
under the caller's score_fn and flags fixtures where the MAX observed
score is ~0 — nothing can score there, so the fixture carries no
comparison signal. Excluded fixtures are returned, not hidden: report
them with the run.

Pure orchestration over the caller's scorer — zero model calls here,
deterministic, CI-safe.
"""

import logging
from typing import Any, Callable, Dict, List, Tuple

logger = logging.getLogger(__name__)

ZERO_TOLERANCE = 1e-9


def partition_satisfiability(
    score_fn: Callable[..., float],
    fixtures: List[Dict[str, Any]],
    trials: int = 1,
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Split fixtures into (satisfiable, structural_zeros) using the
    caller's score_fn(arm, fixture). `arm` is the literal arm label
    "incumbent" or "candidate" — NOT a real prompt string. A score_fn
    that expects real prompt text will return ~0 for both arm labels,
    which the all-zeros warning below flags as a wiring error. A fixture
    is a structural zero when the max score over both probe arms and
    `trials` repeats is ~0. Scores are assumed to live on a 0..1-ish
    scale where 0 means no signal; ZERO_TOLERANCE is absolute, not
    relative."""
    satisfiable: List[Dict[str, Any]] = []
    zeros: List[Dict[str, Any]] = []
    for fixture in fixtures:
        best = float("-inf")
        for prompt in ("incumbent", "candidate"):
            for _ in range(max(1, trials)):
                best = max(best, float(score_fn(prompt, fixture)))
        if best <= ZERO_TOLERANCE:
            logger.warning(
                "satisfiability probe: fixture=%s is a structural zero "
                "(max score %.3g over both arms) — exclude or fix the oracle",
                fixture.get("name", "?"),
                best,
            )
            zeros.append(fixture)
        else:
            satisfiable.append(fixture)
    if zeros and not satisfiable:
        logger.error(
            "satisfiability probe: ALL %d fixtures are structural zeros — "
            "this is almost always a scorer wiring error (did score_fn "
            "expect a real prompt where the probe passes an arm label?)",
            len(zeros),
        )
    return satisfiable, zeros


__all__ = ["partition_satisfiability", "ZERO_TOLERANCE"]
