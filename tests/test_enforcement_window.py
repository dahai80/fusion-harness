"""Tests for issue #385: WARN_COMPACT window re-arm."""

from fusion_harness.enforcement import EnforcementEngine


def test_window_rearms_after_utilization_drop():
    calls = []
    engine = EnforcementEngine(compactor_hook=calls.append)
    p1 = engine.observe("W1", "t1", context_utilization=0.75)
    assert p1["policy_transition"] == "WARN_COMPACT"
    p2 = engine.observe("W1", "t2", context_utilization=0.80)
    assert p2 is None or p2["policy_transition"] != "WARN_COMPACT", "same window stays compacted"
    engine.observe("W1", "t3", context_utilization=0.30)
    p4 = engine.observe("W1", "t4", context_utilization=0.80)
    assert p4 is not None and p4["policy_transition"] == "WARN_COMPACT", "fresh window re-arms"
    assert calls == ["warning", "warning"]


def test_window_rearm_not_triggered_above_threshold():
    engine = EnforcementEngine()
    engine.observe("W1", "t1", context_utilization=0.75)
    engine.observe("W1", "t2", context_utilization=0.84)
    p = engine.observe("W1", "t3", context_utilization=0.84)
    assert p is None or p["policy_transition"] != "WARN_COMPACT", "util never dropped, no re-arm"


def test_mark_window_boundary_explicit_reset():
    calls = []
    engine = EnforcementEngine(compactor_hook=calls.append)
    engine.observe("W1", "t1", context_utilization=0.75)
    engine.mark_window_boundary()
    p = engine.observe("W1", "t2", context_utilization=0.75)
    assert p is not None and p["policy_transition"] == "WARN_COMPACT"
    assert calls == ["warning", "warning"]


def test_degrade_still_takes_precedence_after_rearm():
    engine = EnforcementEngine()
    engine.observe("W1", "t1", context_utilization=0.75)
    engine.observe("W1", "t2", context_utilization=0.30)
    p = engine.observe("W1", "t3", context_utilization=0.86)
    assert p["policy_transition"] == "DEGRADE", "re-arm does not demote DEGRADE to WARN_COMPACT"
