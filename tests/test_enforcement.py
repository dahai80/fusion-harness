"""RFC-012 stage 2a tests (issue #280): tool output guard (head/tail +
error stack, re-counted, hard cut), runtime decision order with real
enforcement, circuit break gating before the next model call."""

from fusion_harness.enforcement import (
    EnforcementEngine,
    guard_tool_output,
)
from fusion_harness.tokens import HeuristicTokenCounter


def _big_log(lines=4000, with_stack=False):
    body = "\n".join("log line %d with repetitive test output content" % i for i in range(lines))
    if with_stack:
        body += (
            "\nTraceback (most recent call last):\n"
            '  File "main.py", line 42, in run\n'
            "  raise ValueError('key failure: expected exit 0')\n"
            "ValueError: key failure: expected exit 0\n"
        )
    return body


def test_small_output_untouched():
    g = guard_tool_output("short output")
    assert g.text == "short output"
    assert not g.folded and not g.hard_cut


def test_oversized_output_head_tail_stack_within_cap():
    counter = HeuristicTokenCounter()
    g = guard_tool_output(_big_log(with_stack=True), counter)
    assert g.kept_tokens <= 2000
    assert g.folded and g.stack_kept and not g.hard_cut
    # Re-counted after truncation: kept tokens must match actual text.
    assert counter.count_text(g.text) == g.kept_tokens
    assert "log line 0" in g.text, "head preserved"
    assert "key failure: expected exit 0" in g.text, "key error stack preserved"


def test_hard_cut_when_head_tail_stack_exceed_cap():
    counter = HeuristicTokenCounter()
    huge_stack = "\n".join("  at frame %d" % i for i in range(3000))
    text = _big_log(with_stack=False) + "\nTraceback (most recent call last):\n" + huge_stack
    g = guard_tool_output(text, counter)
    assert g.hard_cut
    assert g.kept_tokens <= 2000
    assert counter.count_text(g.text) == g.kept_tokens


def test_circuit_break_stops_before_fourth_call():
    engine = EnforcementEngine()
    for i in range(3):
        engine.observe(
            "W1",
            "t%d" % i,
            context_utilization=0.5,
            error_signature="same-error",
            has_effective_diff=False,
        )
        if i < 2:
            assert engine.may_call_model()[0], "must not break before 3rd repeated error"
    assert engine.state.broken
    ok, reason = engine.may_call_model()
    assert not ok and "3rd repeated error" in reason
    assert not engine.request_cloud_escalation(), "break never escalates to cloud"
    report = engine.state.break_report()
    assert report["cloud_escalation_allowed"] is False


def test_partial_results_preserved_on_break():
    engine = EnforcementEngine()
    engine.preserve_partial({"diff": "+ fix", "files": ["main.py"]})
    engine.observe("W1", "t1", 0.95, limit_hit=True)
    report = engine.state.break_report()
    assert report["partial_results"] == [{"diff": "+ fix", "files": ["main.py"]}]
    assert report["reason"], "break report carries a locatable reason"


def test_warn_compact_fires_compactor_once():
    calls = []
    engine = EnforcementEngine(compactor_hook=calls.append)
    p1 = engine.observe("W1", "t1", context_utilization=0.75)
    assert p1["policy_transition"] == "WARN_COMPACT"
    assert calls == ["warning"], "compactor invoked once"
    p2 = engine.observe("W1", "t2", context_utilization=0.75)
    assert p2 is None or p2["policy_transition"] != "WARN_COMPACT", "once per window"
    assert calls == ["warning"]


def test_degrade_flag_and_decision_order():
    engine = EnforcementEngine()
    assert engine.observe("W1", "t1", context_utilization=0.86)["policy_transition"] == "DEGRADE"
    assert engine.degraded
    engine2 = EnforcementEngine()
    engine2.observe("W1", "t1", 0.5, error_signature="e", has_effective_diff=True)
    assert not engine2.state.broken
    # 20% waste is a report alert only — no runtime action.
    engine3 = EnforcementEngine()
    assert engine3.observe("W1", "t1", 0.60, waste_ratio=0.22) is None


def test_10k_line_log_bloat_within_cap():
    # Acceptance: 10,000-line log scenario — context bloat stays <= 40%
    # (kept <= 2,000 tokens, error stack still locatable).
    counter = HeuristicTokenCounter()
    body = "\n".join(
        "PASS test_case_%d ok\nFAIL test_case_%d assert exit 0" % (i, i)
        if i % 500 == 7
        else "PASS test_case_%d ok" % i
        for i in range(10000)
    )
    body += (
        "\nTraceback (most recent call last):\n  at run(main.py:42)\nRuntimeError: exit code 1\n"
    )
    g = guard_tool_output(body, counter)
    assert g.kept_tokens <= 2000
    assert counter.count_text(g.text) == g.kept_tokens
    assert "RuntimeError: exit code 1" in g.text
    # Fold overhead is the small marker, not 40% bloat; 10k+ lines in,
    # <= 2000 tokens out.
    assert "[... " in g.text and " tokens folded ...]" in g.text
    assert g.original_tokens > 10000
