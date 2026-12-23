"""Compaction evaluation baseline (plan P2-4, gap G10).

"Future questions" method (arXiv 2610.27301): score a compaction path on
questions whose answers matter AFTER the compaction point — facts pinned by
the survival contract, retention-extractable rules, tool-result stub
identity, and recent-round content. Deterministic regex matching over the
compacted context (no LLM in CI); MLX-path evaluation stays nightly-side.

Scores persist in bench/baseline.json; the CI test fails on regression
beyond the documented tolerance.
"""

import json
import logging
import re
from pathlib import Path
from typing import Any, Dict, List

logger = logging.getLogger(__name__)

DEFAULT_TOLERANCE = 0.0


def compacted_text(messages: List[Dict[str, Any]]) -> str:
    parts = []
    for m in messages:
        content = m.get("content") or ""
        if not isinstance(content, str):
            content = str(content)
        parts.append(content)
        for tc in m.get("tool_calls") or []:
            fn = tc.get("function", {})
            parts.append(str(fn.get("name", "")))
            parts.append(str(fn.get("arguments", "")))
    return "\n".join(parts)


def run_eval(trajectory: Dict[str, Any], compactor: Any) -> Dict[str, Any]:
    """Compact a trajectory and answer its future questions.

    trajectory: {"name": str, "messages": [...], "questions":
                 [{"id": str, "expect": regex, "level": compaction level}]}
    Returns {"name", "score", "total", "missed": [ids]}.
    """
    messages = trajectory.get("messages") or []
    questions = trajectory.get("questions") or []
    missed: List[str] = []
    checked = 0
    for q in questions:
        level = str(q.get("level") or "warning")
        compacted = compactor.compact(messages, level=level)
        if not re.search(str(q["expect"]), compacted_text(compacted)):
            missed.append(str(q["id"]))
        checked += 1
    score = (checked - len(missed)) / checked if checked else 1.0
    result = {
        "name": str(trajectory.get("name") or "unnamed"),
        "score": round(score, 4),
        "total": checked,
        "missed": missed,
    }
    logger.info("eval finished name=%s score=%.4f missed=%s", result["name"], score, missed)
    return result


_STUB_PREFIX = "[tool result cleared:"
# Intentional verbatim keepers: the retention list and the task anchor both
# hold lines verbatim BY DESIGN (survival contract). Overlap between them and
# kept-recent content is not junk — exclude these blocks from the scan.
_KEEPER_PREFIXES = ("[Retention List]", "[Task anchor")


def run_precision_eval(trajectory: Dict[str, Any], compactor: Any) -> Dict[str, Any]:
    """Precision arm (CE-1, context-engineering survey 2026-12-23): the recall
    evals certify that needed content SURVIVES compaction; this certifies the
    compacted output is not bloated with derivable junk. Deterministic junk
    class 1: duplicate substantive lines — the same non-stub line (>20 chars,
    after whitespace strip) appearing more than once across summary + kept
    messages. Two exclusion classes are intentional, not junk:
      1. cleared tool-result stubs ("[tool result cleared:" prefix);
      2. verbatim-keeper blocks (retention list, task anchor) — their overlap
         with kept content is the survival contract working as designed.
    Zero model calls (Rule 5).

    trajectory: {"name": str, "messages": [...]} — compacted at the "warning"
    level (the tier the recall baseline uses).
    Returns {"name", "precision", "retained", "junk", "duplicates"}.
    """
    messages = trajectory.get("messages") or []
    compacted = compactor.compact(list(messages), level="warning")
    scannable = [
        m for m in compacted if not str(m.get("content") or "").startswith(_KEEPER_PREFIXES)
    ]
    text = compacted_text(scannable)
    lines = [ln.strip() for ln in text.splitlines()]
    counts: Dict[str, int] = {}
    for ln in lines:
        if not ln or ln.startswith(_STUB_PREFIX) or len(ln) <= 20:
            continue
        counts[ln] = counts.get(ln, 0) + 1
    duplicates = sorted(ln for ln, n in counts.items() if n > 1)
    junk = sum(n - 1 for n in counts.values() if n > 1)
    retained = sum(counts.values())
    precision = (retained - junk) / retained if retained else 1.0
    result = {
        "name": str(trajectory.get("name") or "unnamed"),
        "precision": round(precision, 4),
        "retained": retained,
        "junk": junk,
        "duplicates": duplicates,
    }
    logger.info(
        "precision eval finished name=%s precision=%.4f retained=%d junk=%d",
        result["name"],
        precision,
        retained,
        junk,
    )
    return result


def load_baseline(path: str) -> Dict[str, Any]:
    return json.loads(Path(path).read_text())


def check_regression(result: Dict[str, Any], baseline: Dict[str, Any]) -> Dict[str, Any]:
    """Compare an eval result against the baseline entry by name."""
    entry = baseline.get(result["name"])
    if entry is None:
        return {"ok": True, "reason": "no baseline entry (informational)"}
    tolerance = float(entry.get("tolerance", DEFAULT_TOLERANCE))
    floor = float(entry["score"]) - tolerance
    ok = result["score"] >= floor
    return {
        "ok": ok,
        "reason": "" if ok else "score %.4f below baseline floor %.4f" % (result["score"], floor),
    }


def run_continuity_eval(trajectory: Dict[str, Any], compactor: Any) -> Dict[str, Any]:
    """Continuity metric (issue #236, arXiv 2611.38421): a summarizing
    compactor made agents abandon their pre-compaction solution direction;
    fact-retention alone misses this failure mode. Forks the trajectory at
    a compaction point and runs two arms — anchor (compactor output as-is,
    verbatim task/direction anchor preserved) vs summary-only (anchor
    block stripped, what a pure summarizer leaves) — and measures how much
    of the pre-compaction direction survives in each. Deterministic
    containment over compacted text, zero model calls.

    trajectory: {"messages": [...]} with at least one user message; the
    direction = the LAST user message (what the agent was about to do on),
    task = the FIRST user message. Per-arm rates are taken across the
    compaction levels the trajectory declares ("levels", default
    ["warning", "error"])."""
    from fusion_harness.compactor import ANCHOR_TAG

    messages = trajectory.get("messages") or []
    users = [str(m.get("content") or "") for m in messages if m.get("role") == "user"]
    task_text = users[0] if users else ""
    direction = str(trajectory.get("direction") or "") or (users[-1] if users else "")
    levels = [str(lv) for lv in (trajectory.get("levels") or ["warning", "error"])]
    per_arm: Dict[str, List[Dict[str, Any]]] = {"anchor": [], "summary_only": []}
    for level in levels:
        try:
            compacted = compactor.compact(
                list(messages), level=level, anchor_direction=direction or None
            )
        except TypeError:
            compacted = compactor.compact(list(messages), level=level)
        arms = {
            "anchor": compacted,
            "summary_only": [
                m for m in compacted if not str(m.get("content") or "").startswith(ANCHOR_TAG)
            ],
        }
        for arm, msgs in arms.items():
            text = compacted_text(msgs)
            per_arm[arm].append(
                {
                    "level": level,
                    "task_continues": bool(task_text) and task_text in text,
                    "direction_continues": bool(direction) and direction in text,
                }
            )
        logger.info("continuity arm-eval level=%s completed", level)

    def _rate(arm: str, key: str) -> float:
        if not task_text and not direction:
            return 1.0
        pts = per_arm[arm]
        hits = sum(1 for p in pts if p[key])
        return round(hits / len(pts), 6) if pts else 1.0

    result = {
        "name": str(trajectory.get("name") or "unnamed"),
        "task_chars": len(task_text),
        "direction_chars": len(direction),
        "rates": {
            arm: {
                "task_continuation": _rate(arm, "task_continues"),
                "direction_continuation": _rate(arm, "direction_continues"),
            }
            for arm in per_arm
        },
        "per_point": per_arm,
    }
    logger.info(
        "continuity eval name=%s anchor_dir=%.2f summary_dir=%.2f",
        result["name"],
        result["rates"]["anchor"]["direction_continuation"],
        result["rates"]["summary_only"]["direction_continuation"],
    )
    return result


def run_availability_eval(trajectory: Dict[str, Any], compactor: Any) -> Dict[str, Any]:
    """Late-step decision-time availability (issue #254, arXiv 2611.10240
    PACE): retention rate is NOT decision-time availability — a planner-guided
    eviction keeping >99% of later-needed tokens still fails late steps. For
    each checkpoint the trajectory declares, compact the prefix the decision
    would actually see (messages[:turn]) and test whether the information that
    turn needed is present AT decision time — not merely retained in the final
    store. Deterministic regex probes, zero model calls.

    trajectory: {"name", "messages", "checkpoints":
                 [{"turn": int (messages[:turn] is the decision-time context),
                   "id": str, "needles": [regex, ...]}],
                 "levels": optional compaction levels (default ["warning"])}
    """
    messages = trajectory.get("messages") or []
    checkpoints = trajectory.get("checkpoints") or []
    levels = [str(lv) for lv in (trajectory.get("levels") or ["warning"])]
    probes = 0
    hits = 0
    missed: List[Dict[str, Any]] = []
    per_level: Dict[str, Dict[str, int]] = {lv: {"probes": 0, "available": 0} for lv in levels}
    per_checkpoint: List[Dict[str, Any]] = []
    for cp in checkpoints:
        turn = int(cp.get("turn") or 0)
        prefix = messages[:turn]
        needles = [str(n) for n in (cp.get("needles") or [])]
        cp_levels: Dict[str, bool] = {}
        for level in levels:
            compacted = compactor.compact(list(prefix), level=level)
            text = compacted_text(compacted)
            available = all(re.search(needle, text) for needle in needles)
            cp_levels[level] = available
            per_level[level]["probes"] += 1
            if available:
                per_level[level]["available"] += 1
            for needle in needles:
                probes += 1
                if re.search(needle, text):
                    hits += 1
                else:
                    missed.append(
                        {
                            "turn": turn,
                            "id": str(cp.get("id") or ""),
                            "needle": needle,
                            "level": level,
                        }
                    )
        per_checkpoint.append({"turn": turn, "id": str(cp.get("id") or ""), "available": cp_levels})
        logger.info("availability checkpoint turn=%d levels=%s", turn, cp_levels)
    rate = round(hits / probes, 4) if probes else 1.0
    result = {
        "name": str(trajectory.get("name") or "unnamed"),
        "levels": levels,
        "checkpoints": len(checkpoints),
        "probes": probes,
        "available": hits,
        "availability_rate": rate,
        "per_level": {
            lv: round(stats["available"] / stats["probes"], 4) if stats["probes"] else 1.0
            for lv, stats in per_level.items()
        },
        "missed": missed,
        "per_checkpoint": per_checkpoint,
    }
    logger.info(
        "availability eval name=%s rate=%.4f probes=%d missed=%d",
        result["name"],
        rate,
        probes,
        len(missed),
    )
    return result


__all__ = [
    "run_eval",
    "run_continuity_eval",
    "run_availability_eval",
    "load_baseline",
    "check_regression",
    "compacted_text",
]
