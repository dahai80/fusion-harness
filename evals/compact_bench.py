"""Compact-Bench-style offline A/B evaluation gate for compactor changes
(issue #72; arXiv 2610.31710, 2610.29869, 2611.03223).

Method: each fixture is a recorded run transcript. The same task state is
scored twice — variant A with full history, variant B with the compacted
state produced by the compactor under test — against a deterministic
stub model. The stub is a context-availability oracle (not an LLM): a
task marker or pinned rule can only be honored if it is still present in
the context, so any A/B delta isolates compaction damage from model noise
with zero model calls. Deterministic and CI-safe.

Metrics per fixture:
- task-success: all task markers still available in variant B.
- rule-survival recall: rules pinned outside the compaction region
  (system prompt, ARCBench-style) must still be honored after compaction.
- tokens saved: estimate_tokens(full) - estimate_tokens(compacted).

Gate: fail the build when task success drops or rule recall falls below
threshold. One seeded known-bad summarizer fixture proves the gate can
fail (a summarizer that drops critical rules must not pass silently).
"""

import json
import logging
import os
from typing import Any, Dict, List

from fusion_harness.tokens import HeuristicTokenCounter, count_messages

logger = logging.getLogger(__name__)

FIXTURES_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures")

DEFAULT_MIN_RULE_RECALL = 1.0


class EvalGateError(AssertionError):
    """A/B gate failed: compaction damage beyond threshold."""


def load_fixtures(directory: str = FIXTURES_DIR) -> List[Dict[str, Any]]:
    fixtures = []
    for name in sorted(os.listdir(directory)):
        if name.endswith(".json"):
            with open(os.path.join(directory, name), "r", encoding="utf-8") as fh:
                fixtures.append(json.load(fh))
    return fixtures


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
    return {
        "success": not missing_markers,
        "missing_markers": missing_markers,
        "rule_recall": round(recall, 6),
        "missing_rules": missing_rules,
    }


def probe_continuation(
    compactor: Any,
    fixture: Dict[str, Any],
    level: str = "warning",
    containment: str = "fuzzy",
) -> Dict[str, Any]:
    """Continuation-validity probe (middle ground between the intrinsic
    stub_score oracle and CompAct-Bench-style full downstream
    continuation, arXiv 2611.25673): compaction quality measured by
    whether the task STATE an executor needs to continue survives.
    Fixture carries optional "probe_questions" — [{question, answer}] —
    whose answers are facts in the transcript that must remain retrievable
    from the compacted context for execution to continue. Each probe is
    answered by containment of its answer in the compacted text (same
    verbatim/fuzzy discipline as stub_score; default fuzzy for real-task
    fixtures). No fixtures with probes, or none defined: recall 1.0,
    nothing checked — a neutral result, reported as such. Deterministic,
    zero model calls."""
    if containment not in ("verbatim", "fuzzy"):
        raise ValueError("containment must be one of: verbatim, fuzzy")
    probes = fixture.get("probe_questions") or []
    compacted = compactor.compact(list(fixture["messages"]), level)
    text = _text_of(compacted)
    check = (
        (lambda needle: needle in text)
        if containment == "verbatim"
        else (lambda needle: _fuzzy_present(needle, text))
    )
    unanswered = [
        {"question": p.get("question", "?"), "answer": p.get("answer", "")}
        for p in probes
        if not check(p.get("answer", ""))
    ]
    recall = (len(probes) - len(unanswered)) / len(probes) if probes else 1.0
    result = {
        "name": fixture["name"],
        "probe_recall": round(recall, 6),
        "unanswered": unanswered,
        "probes_checked": len(probes),
        "tokens_compacted": count_messages(compacted, HeuristicTokenCounter()),
    }
    logger.info(
        "probe-continuation fixture=%s recall=%.3f unanswered=%d",
        result["name"],
        result["probe_recall"],
        len(unanswered),
    )
    return result


def run_fixture(
    compactor: Any,
    fixture: Dict[str, Any],
    level: str = "warning",
) -> Dict[str, Any]:
    """Variant A (full history) vs variant B (compacted by the compactor
    under test) on one recorded transcript. Retention ratios (token- and
    character-level, IRC-lite reporting after CompAct-Bench arXiv
    2611.25673) are included so cross-compactor comparisons can be
    stratified at matched retention — comparing quality across different
    retention levels conflates compression with quality."""
    full = list(fixture["messages"])
    compacted = compactor.compact(list(full), level)
    score_a = stub_score(full, fixture)
    score_b = stub_score(compacted, fixture)
    counter = HeuristicTokenCounter()
    tokens_full = count_messages(full, counter)
    tokens_compacted = count_messages(compacted, counter)
    chars_full = sum(len(str(m.get("content") or "")) for m in full)
    chars_compacted = sum(len(str(m.get("content") or "")) for m in compacted)
    result = {
        "name": fixture["name"],
        "variant_a": score_a,
        "variant_b": score_b,
        "tokens_full": tokens_full,
        "tokens_compacted": tokens_compacted,
        "tokens_saved": tokens_full - tokens_compacted,
        "retention_ratio": round(tokens_compacted / tokens_full, 6) if tokens_full else 1.0,
        "char_retention_ratio": (
            round(chars_compacted / chars_full, 6) if chars_full else 1.0
        ),
        "task_success_delta": bool(score_b["success"]) - bool(score_a["success"]),
        "rule_recall": score_b["rule_recall"],
    }
    logger.info(
        "compact-bench fixture=%s success_a=%s success_b=%s recall=%.3f saved=%d",
        result["name"],
        score_a["success"],
        score_b["success"],
        result["rule_recall"],
        result["tokens_saved"],
    )
    return result


def run_suite(
    compactor: Any,
    fixtures: List[Dict[str, Any]],
    level: str = "warning",
) -> Dict[str, Any]:
    results = [run_fixture(compactor, f, level) for f in fixtures]
    failed = [r["name"] for r in results if not _passes(r)]
    # Issue #88: compaction-failure telemetry — refusals/empty outputs that
    # hit the degraded fallback path, as a rate over LLM compaction calls.
    # Duck-typed: non-Compactor stand-ins simply report no LLM calls.
    stats = getattr(compactor, "failure_stats", None)
    failure_rate = 0.0
    if stats and stats.get("llm_calls", 0) > 0:
        failure_rate = round(stats["fallbacks"] / stats["llm_calls"], 6)
    return {
        "fixtures": results,
        "failed": failed,
        "passed": not failed,
        "compaction_failures": dict(stats) if stats else {},
        "compaction_failure_rate": failure_rate,
    }


def _passes(result: Dict[str, Any], min_rule_recall: float = DEFAULT_MIN_RULE_RECALL) -> bool:
    return bool(result["variant_b"]["success"]) and result["rule_recall"] >= min_rule_recall


def assert_gate(report: Dict[str, Any], min_rule_recall: float = DEFAULT_MIN_RULE_RECALL) -> None:
    """CI gate: any task-success drop or rule-recall below threshold fails
    the build with the offending fixtures named."""
    bad = []
    for r in report["fixtures"]:
        if not _passes(r, min_rule_recall):
            bad.append(
                "%s (success=%s recall=%.3f missing_rules=%s)"
                % (
                    r["name"],
                    r["variant_b"]["success"],
                    r["rule_recall"],
                    r["variant_b"]["missing_rules"],
                )
            )
    if bad:
        raise EvalGateError("compact-bench gate failed: " + "; ".join(bad))


class BadSummarizer:
    """Seeded known-bad summarizer (issue #72): simulates a compaction
    change that silently drops pinned rules and the retention header —
    the exact Compaction-Laundering failure mode. Must FAIL the gate."""

    def compact(
        self, messages: List[Dict[str, Any]], level: str = "warning"
    ) -> List[Dict[str, Any]]:
        out = []
        for m in messages:
            content = str(m.get("content") or "")
            lines = [
                ln
                for ln in content.splitlines()
                if "constraint:" not in ln.lower() and not ln.startswith("[Retention")
            ]
            if m.get("role") == "system" and (
                "constraint:" in content.lower() or content.startswith("[Retention")
            ):
                continue
            out.append({**m, "content": "\n".join(lines)})
        return out


def run_consolidation_fixture(
    consolidator: Any,
    fixture: Dict[str, Any],
) -> Dict[str, Any]:
    """Consolidation axis (issue #99): apply the fixture's FOLD/DROP
    annotations through the consolidator under test, then score marker
    survival, rule recall, undo correctness (fold -> rehydrate -> original
    text back) and state-cap compliance (refusal where one is expected).
    """
    from fusion_harness.consolidation import ConsolidationError

    full = list(fixture["messages"])
    consolidated = list(full)
    undo_ok = True
    for start, end, summary in fixture.get("folds", []):
        try:
            consolidated = consolidator.fold(consolidated, start, end, summary)
            restored = consolidator.undo_fold(consolidated, start)
            original_texts = [full[i].get("content") for i in range(start, end)]
            restored_texts = [m.get("content") for m in restored[start : start + (end - start)]]
            if original_texts != restored_texts:
                undo_ok = False
                logger.warning("undo mismatch fixture=%s scope=%s", fixture["name"], [start, end])
        except Exception as e:
            undo_ok = False
            logger.warning("fold/undo failed fixture=%s err=%s", fixture["name"], e)
    for start, end, reason in fixture.get("drops", []):
        try:
            consolidated = consolidator.drop(consolidated, start, end, reason)
        except ConsolidationError:
            pass
    cap_ok = True
    case = fixture.get("rewrite_case")
    if case:
        try:
            consolidator.rewrite(case["prev_state"], case["observation"])
            if case.get("expect_refusal"):
                cap_ok = False
        except ConsolidationError:
            cap_ok = bool(case.get("expect_refusal"))
        except Exception as e:
            logger.warning("rewrite case error fixture=%s err=%s", fixture["name"], e)
            cap_ok = False
    score = stub_score(consolidated, fixture)
    counter = HeuristicTokenCounter()
    tokens_full = count_messages(full, counter)
    tokens_consolidated = count_messages(consolidated, counter)
    result = {
        "name": fixture["name"],
        "success": score["success"],
        "rule_recall": score["rule_recall"],
        "undo_ok": undo_ok,
        "cap_ok": cap_ok,
        "tokens_full": tokens_full,
        "tokens_consolidated": tokens_consolidated,
        "tokens_saved": tokens_full - tokens_consolidated,
    }
    logger.info(
        "consolidation-bench fixture=%s success=%s undo_ok=%s cap_ok=%s recall=%.3f saved=%d",
        result["name"],
        result["success"],
        undo_ok,
        cap_ok,
        result["rule_recall"],
        result["tokens_saved"],
    )
    return result


def run_consolidation_suite(consolidator: Any, fixtures: List[Dict[str, Any]]) -> Dict[str, Any]:
    results = [run_consolidation_fixture(consolidator, f) for f in fixtures]
    failed = [
        r["name"]
        for r in results
        if not (
            r["success"]
            and r["undo_ok"]
            and r["cap_ok"]
            and r["rule_recall"] >= DEFAULT_MIN_RULE_RECALL
        )
    ]
    return {"fixtures": results, "failed": failed, "passed": not failed}


def assert_consolidation_gate(report: Dict[str, Any]) -> None:
    """CI gate for the consolidation axis: any marker loss, rule loss,
    undo failure or state-cap violation names the offending fixture."""
    bad = []
    for r in report["fixtures"]:
        if not (
            r["success"]
            and r["undo_ok"]
            and r["cap_ok"]
            and r["rule_recall"] >= DEFAULT_MIN_RULE_RECALL
        ):
            bad.append(
                "%s (success=%s undo_ok=%s cap_ok=%s recall=%.3f)"
                % (r["name"], r["success"], r["undo_ok"], r["cap_ok"], r["rule_recall"])
            )
    if bad:
        raise EvalGateError("consolidation-bench gate failed: " + "; ".join(bad))


class BadConsolidator:
    """Seeded known-bad consolidator (issue #99): folds ranges into stubs
    that carry no archive link and silently drop pinned rules — the
    consolidation-laundering failure mode. Must FAIL the gate."""

    def fold(self, messages, start, end, summary):
        stub = {"role": "system", "content": "[fold] lossy: %s" % summary}
        return messages[:start] + [stub] + messages[end:]

    def drop(self, messages, start, end, reason):
        return messages[:start] + messages[end:]


__all__ = [
    "BadConsolidator",
    "BadSummarizer",
    "EvalGateError",
    "assert_consolidation_gate",
    "assert_gate",
    "load_fixtures",
    "run_consolidation_fixture",
    "run_consolidation_suite",
    "run_fixture",
    "run_suite",
    "stub_score",
]
