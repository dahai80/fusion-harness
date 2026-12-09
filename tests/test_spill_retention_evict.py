"""Issue #290 tests: spill retention (TTL + cap + restricted permissions),
guard->spill wiring, 90%-window hard evict, and the combined circuit-break
+ shared-balance scenario."""

import os
import tempfile

from fusion_harness.artifact_channel import ArtifactStore
from fusion_harness.budget_settlement import BalanceExceeded, TaskBudgetLedger
from fusion_harness.enforcement import (
    EnforcementEngine,
    guard_tool_output,
    guard_tool_output_with_spill,
    hard_evict_at_90,
)
from fusion_harness.tool_spill import ToolOutputSpill
from fusion_harness.tokens import HeuristicTokenCounter


def _spill(ttl=0.0, max_spills=0):
    store = ArtifactStore(tempfile.mkdtemp())
    return ToolOutputSpill(store, retention_ttl_seconds=ttl, max_spills=max_spills)


def test_spill_ttl_expiry_prunes_files():
    spill = _spill(ttl=60.0)
    r1 = spill.maybe_spill("run1", "toolA", "x" * 10000)
    assert r1["spilled"]
    # Nothing expired yet.
    assert spill.prune(now=spill.spills[0]["created"] + 10) == 0
    assert os.path.exists(spill.store.artifact_path(r1["ref"]))
    # Past TTL: file removed.
    assert spill.prune(now=spill.spills[0]["created"] + 61) == 1
    assert not os.path.exists(spill.store.artifact_path(r1["ref"]))
    assert spill.spills == []


def test_spill_cap_prunes_oldest():
    spill = _spill(max_spills=2)
    refs = [spill.maybe_spill("run%d" % i, "toolA", "y" * 10000)["ref"] for i in range(3)]
    assert spill.prune() == 1
    assert spill.spills[0]["ref"] == refs[1], "oldest spill pruned first"
    assert len(spill.spills) == 2


def test_spill_files_restricted_permissions():
    spill = _spill()
    r = spill.maybe_spill("run1", "toolA", "z" * 10000)
    mode = os.stat(spill.store.artifact_path(r["ref"])).st_mode & 0o777
    assert mode == 0o600, "raw logs stay local with restricted permissions"


def test_guard_spill_wired_together():
    spill = _spill()
    counter = HeuristicTokenCounter()
    big = "\n".join("repetitive log line %d output" % i for i in range(2000))
    guarded = guard_tool_output_with_spill(big, spill, "run1", "bigtool", counter)
    assert guarded.spill_ref, "raw output spilled while context copy guarded"
    assert guarded.kept_tokens <= 2000
    assert spill.grep(guarded.spill_ref, "log line 1999"), "raw content reachable via handle"
    # Small output: no spill, plain guard.
    small = guard_tool_output_with_spill("tiny", spill, "run1", "t", counter)
    assert small.spill_ref == "" and small.text == "tiny"


def test_hard_evict_triggers_at_90_percent():
    counter = HeuristicTokenCounter()
    messages = [{"role": "system", "content": "sys prompt"}]
    for i in range(50):
        messages.append(
            {
                "role": "assistant",
                "content": "turn %d" % i,
                "reasoning_content": "thinking " * 200,
            }
        )
        messages.append({"role": "tool", "content": "tool result " * 200, "tool_call_id": str(i)})
    window = 8000
    out, stats = hard_evict_at_90(messages, window, counter)
    assert stats["evicted"] > 0, "90% window must trigger hard evict"
    assert stats["used_after"] < stats["used_before"]
    assert out[0]["role"] == "system", "system prompt kept"
    recent = out[-6:]
    assert all("[evicted" not in m.get("content", "") for m in recent), "recent turns kept intact"
    assert all("reasoning_content" not in m for m in out[:-6]), "old thinking evicted"


def test_hard_evict_noop_below_threshold():
    counter = HeuristicTokenCounter()
    messages = [{"role": "system", "content": "sys"}, {"role": "user", "content": "hi"}]
    out, stats = hard_evict_at_90(messages, 100000, counter)
    assert stats["evicted"] == 0 and out == messages


def test_combined_break_and_shared_balance():
    """Acceptance bullet 1 of #280: multi-branch budgeted loop with a
    forced identical-error pattern — stops before the 4th call WITHOUT
    the reservations ever exceeding the shared balance."""
    ledger = TaskBudgetLedger("t1", "W1", balance_max_compute_tokens=2000)
    engine = EnforcementEngine()
    calls = 0
    stopped_at = None
    for turn in range(6):
        if not engine.may_call_model()[0]:
            stopped_at = turn
            break
        # Reserve before dispatch (parallel branches share the balance).
        ledger.reserve(150, 50, attempt_id="a1", turn_id="t%d" % turn, request_id="r%d" % turn)
        calls += 1
        ledger.settle(
            "r%d" % turn,
            {"prompt_total": 120, "prompt_cached": 0, "completion_total": 10},
            status="failed",
        )
        engine.observe(
            "W1",
            "t%d" % turn,
            context_utilization=0.5,
            error_signature="same-error",
            has_effective_diff=False,
        )
    assert stopped_at == 3, "circuit break stops before the 4th call"
    assert calls == 3
    assert ledger.spent() <= 2000, "settled spend stays within the shared balance"
    assert ledger.totals()["settled_tokens"] == 3 * 130
    with_balance_check = TaskBudgetLedger("t1", "W1", balance_max_compute_tokens=400)
    with_balance_check.reserve(300, 100, request_id="x1")
    try:
        with_balance_check.reserve(300, 100, request_id="x2")
        raise AssertionError("second branch must not exceed the balance")
    except BalanceExceeded:
        pass
    report = engine.state.break_report()
    assert report["reason"] and report["cloud_escalation_allowed"] is False


def test_guard_alone_still_works():
    g = guard_tool_output("small")
    assert g.text == "small" and g.spill_ref == ""


def test_engine_auto_hard_evict_on_observe():
    """Issue #293: observe() with messages + window auto-runs the 90% evict
    and mutates the caller's list in place."""
    counter = HeuristicTokenCounter()
    messages = [{"role": "system", "content": "sys prompt"}]
    for i in range(50):
        messages.append(
            {"role": "assistant", "content": "turn %d" % i, "reasoning_content": "thinking " * 200}
        )
        messages.append({"role": "tool", "content": "tool result " * 200, "tool_call_id": str(i)})
    engine = EnforcementEngine()
    engine.observe(
        "W1",
        "t1",
        context_utilization=0.95,
        messages=messages,
        context_window=8000,
        counter=counter,
    )
    assert any("[evicted" in m.get("content", "") for m in messages), "in-place evict ran"
    evict = [t for t in engine.transitions if t["policy_transition"] == "HARD_EVICT"]
    assert len(evict) == 1 and evict[0]["stats"]["evicted"] > 0


def test_engine_auto_spill_prune_on_observe():
    """Issue #293: wired spill store is pruned on every observe(), even when
    no policy transition fires (cap eviction, no TTL needed)."""
    spill = _spill(max_spills=1)
    spill.maybe_spill("run1", "toolA", "a" * 10000)
    oldest = spill.spills[0]["ref"]
    spill.maybe_spill("run2", "toolA", "b" * 10000)
    engine = EnforcementEngine(spill=spill)
    engine.observe("W1", "t1", context_utilization=0.5)
    assert oldest not in [e["ref"] for e in spill.spills], "over-cap spill pruned"
    assert len(spill.spills) == 1


def test_engine_noop_without_maintenance_args():
    engine = EnforcementEngine()
    messages = [{"role": "system", "content": "sys"}, {"role": "user", "content": "hi"}]
    before = [dict(m) for m in messages]
    engine.observe("W1", "t1", context_utilization=0.95)
    assert messages == before, "no messages arg -> no mutation"
    assert not [t for t in engine.transitions if t["policy_transition"] == "HARD_EVICT"]
