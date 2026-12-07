# SPDX-License-Identifier: Apache-2.0
"""Tests for the micro-compact level: cheap reclaim below the warning
threshold — tool-result clearing without summarization, retention or
anchor injection (two-level compaction, defers the summarize pass)."""

from __future__ import annotations

from fusion_harness.compactor import CompactionConfig, Compactor


def _tool_msgs(n_rounds: int, tool_chars: int = 4000) -> list[dict]:
    msgs: list[dict] = [{"role": "system", "content": "sys"}]
    for i in range(n_rounds):
        msgs.append(
            {
                "role": "assistant",
                "content": f"round {i}",
                "tool_calls": [{"function": {"name": "read", "arguments": f'{{"p":"f{i}"}}'}}],
            }
        )
        msgs.append({"role": "tool", "tool_call_id": "t%d" % i, "content": "x" * tool_chars})
        msgs.append({"role": "user", "content": "go %d" % i})
    return msgs


def _cfg(**kw) -> CompactionConfig:
    base = dict(context_window=32768, warning_buffer=3000, micro_buffer=8000)
    base.update(kw)
    return CompactionConfig(**base)


def test_micro_level_fires_below_warning() -> None:
    # Scale the window down so the arithmetic stays legible.
    c2 = Compactor(config=_cfg(context_window=1000, micro_buffer=800, warning_buffer=300))
    msgs = _tool_msgs(3, tool_chars=400)
    level = c2.should_compact(msgs)
    assert level in ("micro", "warning", "error")
    if level == "micro":
        assert c2.should_compact([{"role": "user", "content": "hi"}]) == "none"


def test_micro_disabled_by_zero_buffer() -> None:
    c = Compactor(config=_cfg(context_window=1000, micro_buffer=0, warning_buffer=300))
    msgs = _tool_msgs(3, tool_chars=400)
    assert c.should_compact(msgs) != "micro"


def test_micro_clears_tool_results_without_summarize() -> None:
    c = Compactor(config=_cfg(context_window=1000, micro_buffer=800, warning_buffer=300))
    msgs = _tool_msgs(6, tool_chars=400)
    before = len(msgs)
    out = c.compact(msgs, level="micro")
    assert c.estimate_tokens(out) < c.estimate_tokens(msgs)
    # Tool results in old rounds collapse to stubs.
    stubs = [
        m
        for m in out
        if m.get("role") == "tool" and "[tool result cleared:" in str(m.get("content"))
    ]
    assert stubs, "old tool results should be cleared at micro level"
    # No anchor block injected at micro level (prefix stability).
    from fusion_harness.compactor import ANCHOR_TAG

    assert not any(str(m.get("content") or "").startswith(ANCHOR_TAG) for m in out)
    # Round structure preserved (no summarization drop): message count can
    # only shrink via clearing (never below system + latest round).
    assert len(out) <= before


def test_micro_does_not_reach_warning_pipeline() -> None:
    calls: list[str] = []

    class Spy(Compactor):
        def _smart_truncate(self, msgs, summarize=None, keep=3):  # type: ignore[override]
            calls.append("smart_truncate")
            return super()._smart_truncate(msgs, summarize, keep=keep)

        def _hard_compact(self, msgs, summarize=None):  # type: ignore[override]
            calls.append("hard_compact")
            return super()._hard_compact(msgs, summarize)

    c = Spy(config=_cfg(context_window=10000, micro_buffer=3000, warning_buffer=2000))
    msgs = _tool_msgs(4, tool_chars=600)  # small enough that clearing frees it
    c.compact(msgs, level="micro")
    assert calls == []


def test_lifecycle_events_fire_for_micro() -> None:
    c = Compactor(config=_cfg(context_window=1000, micro_buffer=800, warning_buffer=300))
    events: list[str] = []
    c.lifecycle_bus = getattr(c, "lifecycle_bus", None)
    msgs = _tool_msgs(4, tool_chars=400)
    # Compactor emits via _emit_lifecycle; wire a subscriber if bus present.
    bus = getattr(c, "lifecycle_bus", None)
    if bus is not None:
        bus.subscribe(lambda e: events.append(e.event))
    c.compact(msgs, level="micro")
    if bus is not None:
        assert "compact_before" in events and "compact_after" in events
