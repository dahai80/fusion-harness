"""Issue #435: TraceRecord.metrics.tool_output_tokens (guarded copy).

fusion-eval#100 computes tool bloat as sum(tool_output_tokens) /
sum(prompt_total) with a 40% threshold — the harness must publish both
counters per trace/attempt without double counting duplicates, and a
zero/missing denominator is unknown, never 0 or a pass.
"""

import json

from fusion_harness.enforcement import guard_tool_output
from fusion_harness.trace_metrics import (
    GuardedTraceMetrics,
    SCHEMA_VERSION,
    settle_usage,
)


class _Counter:
    def count_text(self, text):
        return max(1, len(text) // 4)


def test_settle_usage_publishes_tool_output_tokens():
    settled = settle_usage(
        {
            "prompt_total": 100,
            "prompt_cached": 20,
            "completion_total": 30,
            "completion_reasoning": 5,
            "tool_output_tokens": 45,
        }
    )
    assert settled["tool_output_tokens"] == 45


def test_settle_usage_missing_tool_output_tokens_is_null():
    settled = settle_usage({"prompt_total": 100, "completion_total": 10})
    assert settled["tool_output_tokens"] is None


def test_guarded_metrics_dedupes_duplicate_deliveries():
    m = GuardedTraceMetrics()
    assert m.record_tool_output("a1", "req-1", kept_tokens=50, original_tokens=80) is True
    assert m.record_tool_output("a1", "req-1", kept_tokens=50, original_tokens=80) is False
    out = m.export()
    assert out["tool_output_tokens"] == 50, "duplicate delivery must not double count"


def test_guarded_metrics_aggregates_multi_turn():
    m = GuardedTraceMetrics()
    m.record_tool_output("a1", "req-1", kept_tokens=50, original_tokens=80)
    m.record_tool_output("a1", "req-2", kept_tokens=30, original_tokens=90)
    assert m.export()["tool_output_tokens"] == 80


def test_bloat_ratio_unknown_or_zero_denominator_is_none():
    m = GuardedTraceMetrics()
    m.record_tool_output("a1", "req-1", kept_tokens=50, original_tokens=80)
    assert m.bloat_ratio() is None, "missing prompt_total is unknown"
    m.record_prompt_total(0)
    assert m.bloat_ratio() is None, "zero prompt_total is unknown, never a pass"


def test_bloat_ratio_known_denominator():
    m = GuardedTraceMetrics()
    m.record_tool_output("a1", "req-1", kept_tokens=50, original_tokens=80)
    m.record_prompt_total(100)
    assert m.bloat_ratio() == 0.5


def test_export_is_versioned_and_json_clean():
    m = GuardedTraceMetrics()
    m.record_tool_output("a1", "req-1", kept_tokens=50, original_tokens=80)
    m.record_prompt_total(100)
    out = m.export()
    assert out["schema_version"] == SCHEMA_VERSION
    assert json.loads(json.dumps(out)) == out
    assert out["prompt_total"] == 100
    assert out["tool_output_tokens"] == 50


def test_real_guarded_tool_output_feeds_metrics():
    guarded = guard_tool_output("word " * 500, cap_tokens=50, counter=_Counter())
    assert guarded.kept_tokens < guarded.original_tokens
    m = GuardedTraceMetrics()
    m.record_guarded_output("a1", "req-1", guarded)
    m.record_prompt_total(guarded.original_tokens)
    out = m.export()
    assert out["tool_output_tokens"] == guarded.kept_tokens
    assert 0 < m.bloat_ratio() < 1


def test_multi_turn_fixture_counters_survive_export():
    import pathlib

    fixture = pathlib.Path(__file__).resolve().parent.parent / (
        "fixtures/rfc012/guarded-trace-multi-turn.json"
    )
    doc = json.loads(fixture.read_text(encoding="utf-8"))
    m = GuardedTraceMetrics(trace_id=doc["trace_id"])
    m.record_prompt_total(doc["prompt_total"])
    for turn in doc["turns"]:
        m.record_tool_output(
            turn["attempt_id"],
            turn["request_id"],
            kept_tokens=turn["kept_tokens"],
            original_tokens=turn["original_tokens"],
        )
    out = m.export()
    for field, want in doc["expect"].items():
        assert out[field] == want, "%s: got %r want %r" % (field, out[field], want)
    assert json.loads(json.dumps(out))["tool_output_tokens"] == doc["expect"]["tool_output_tokens"]
