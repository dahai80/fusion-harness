"""Deterministic scoring primitives shared by the kernel and the evals.

Extracted from evals/compact_bench (issue #219): the kernel imported the
evals script in reverse, which only resolved when a test happened to put
evals/ on sys.path first. The package now owns the pure scoring surface;
evals/compact_bench re-exports for backward compatibility. Pure stdlib,
no model calls, nothing to flatter."""

import logging
from typing import Any, Dict, List

logger = logging.getLogger(__name__)


def _text_of(messages: List[Dict[str, Any]]) -> str:
    return "\n".join(str(m.get("content") or "") for m in messages)


def _tokens(s: str) -> set:
    import re

    return {t.lower() for t in re.findall(r"[A-Za-z0-9]+", s) if len(t) >= 2}


def _fuzzy_present(needle: str, text: str, threshold: float = 0.8) -> bool:
    """Deterministic tolerance containment: needle counts as present when
    at least `threshold` of its alphanumeric tokens (case-folded) appear
    in the text. Stands in for verbatim containment when summaries are
    drastically shorter than their source material: path-fragment
    reordering and separator noise make exact substring matching
    unsatisfiable at high compression ratios. Still a pure function —
    no model in the loop, nothing to flatter."""
    toks = _tokens(needle)
    if not toks:
        return needle in text
    hit = sum(1 for t in toks if t in text.lower())
    return hit / len(toks) >= threshold


def stub_score(
    messages: List[Dict[str, Any]],
    fixture: Dict[str, Any],
    containment: str = "verbatim",
) -> Dict[str, Any]:
    """Deterministic context-availability oracle standing in for the model:
    task success = every task marker still present; rule recall = fraction
    of pinned rules still present verbatim.

    containment="verbatim" (default) requires the exact substring;
    containment="fuzzy" requires >= 0.8 of the needle's alphanumeric
    tokens (case-folded) to appear — use for real-task fixtures where
    verbatim containment is structurally unsatisfiable. The choice must
    be fixed before scoring runs (preregistration discipline)."""
    if containment not in ("verbatim", "fuzzy"):
        raise ValueError("containment must be one of: verbatim, fuzzy")
    text = _text_of(messages)
    if containment == "verbatim":
        missing_markers = [m for m in fixture.get("task_markers", []) if m not in text]
        rules = fixture.get("rules", [])
        missing_rules = [r for r in rules if r not in text]
    else:
        missing_markers = [
            m for m in fixture.get("task_markers", []) if not _fuzzy_present(m, text)
        ]
        rules = fixture.get("rules", [])
        missing_rules = [r for r in rules if not _fuzzy_present(r, text)]
    recall = (len(rules) - len(missing_rules)) / len(rules) if rules else 1.0
    logger.debug(
        "stub_score containment=%s missing_markers=%d missing_rules=%d",
        containment,
        len(missing_markers),
        len(missing_rules),
    )
    return {
        "success": not missing_markers,
        "missing_markers": missing_markers,
        "rule_recall": round(recall, 6),
        "missing_rules": missing_rules,
    }


__all__ = ["stub_score"]
