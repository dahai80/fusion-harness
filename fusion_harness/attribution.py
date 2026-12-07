"""GUARD-style atomic-check attribution (arXiv 2611.23476): decompose a
round's per-fixture scores into atomic check results and separate
NEWLY-BROKEN (incumbent passed, candidate broke it) from REMAINING-GAP
(both arms fail) — attribution evidence only; the accept gate stays the
exact-margin rule. Pure stdlib, no model calls."""

import logging
from typing import Dict, List

logger = logging.getLogger(__name__)


def attribute_checks(
    incumbent: Dict[str, bool], candidate: Dict[str, bool]
) -> Dict[str, List[str]]:
    """Partition atomic checks by incumbent-vs-candidate outcome.

    Both dicts must name the SAME check set (GUARD semantics: identical
    atomic checks evaluated for both arms); a mismatch raises ValueError
    — silently dropping a check would hide a regression from attribution.
    Returns {"newly_broken": inc pass + cand fail, "remaining_gap": both
    fail, "passed": both pass, "improved": inc fail + cand pass}; the
    four lists partition the check set."""
    missing = set(incumbent) ^ set(candidate)
    if missing:
        raise ValueError(
            "check sets must match across arms; asymmetric checks: %s" % sorted(missing)
        )
    out: Dict[str, List[str]] = {
        "newly_broken": [],
        "remaining_gap": [],
        "passed": [],
        "improved": [],
    }
    for name in incumbent:
        passed_inc = bool(incumbent[name])
        passed_cand = bool(candidate[name])
        if passed_inc and not passed_cand:
            out["newly_broken"].append(name)
        elif not passed_inc and not passed_cand:
            out["remaining_gap"].append(name)
        elif passed_inc and passed_cand:
            out["passed"].append(name)
        else:
            out["improved"].append(name)
    logger.debug(
        "attribute_checks newly_broken=%d remaining_gap=%d passed=%d improved=%d",
        len(out["newly_broken"]),
        len(out["remaining_gap"]),
        len(out["passed"]),
        len(out["improved"]),
    )
    return out


__all__ = ["attribute_checks"]
