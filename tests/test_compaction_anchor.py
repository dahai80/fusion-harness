"""Anchor block + continuity metric tests (issue #236, arXiv 2611.38421)."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "bench"))

from bench.compaction_eval import run_continuity_eval  # noqa: E402
from fusion_harness.compactor import (  # noqa: E402
    ANCHOR_TAG,
    CompactionConfig,
    Compactor,
    build_anchor_block,
)


def _msgs(n, size=60):
    out = []
    for i in range(n):
        role = "user" if i % 2 == 0 else "assistant"
        out.append({"role": role, "content": "m%02d %s" % (i, "x" * size)})
    return out


class _SummarizerCompactor:
    def __init__(self, inner, summarize):
        self._inner = inner
        self._summarize = summarize

    def compact(self, messages, level="warning", **kwargs):
        return self._inner.compact(messages, level, summarize=self._summarize, **kwargs)


def test_anchor_block_is_verbatim_copy():
    msgs = [{"role": "user", "content": "deploy the login service"}] + _msgs(6)
    msgs[-1]["role"] = "user"
    msgs[-1]["content"] = "about to run the smoke tests"
    anchor = build_anchor_block(msgs)
    assert anchor is not None
    assert anchor.startswith(ANCHOR_TAG)
    assert "deploy the login service" in anchor
    assert "about to run the smoke tests" in anchor
    assert anchor.index("deploy the login service") < anchor.index("about to run")


def test_anchor_block_absent_without_user_content():
    assert build_anchor_block([{"role": "assistant", "content": "hi"}]) is None
    assert build_anchor_block([]) is None


def test_compact_output_carries_anchor():
    compactor = Compactor()
    msgs = [{"role": "user", "content": "ship the payments retry fix"}] + _msgs(20, size=400)
    for level in ("warning", "error"):
        out = compactor.compact(msgs, level)
        anchors = [
            m
            for m in out
            if m.get("role") == "system" and str(m.get("content", "")).startswith(ANCHOR_TAG)
        ]
        assert len(anchors) == 1, "anchor missing at level=%s" % level
        assert "ship the payments retry fix" in anchors[0]["content"]


def test_compact_anchor_never_duplicated():
    compactor = Compactor()
    msgs = [{"role": "user", "content": "fix the flaky retry"}] + _msgs(20, size=400)
    once = compactor.compact(msgs, "warning")
    assert sum(1 for m in once if str(m.get("content", "")).startswith(ANCHOR_TAG)) == 1


def test_continuity_metric_per_arm_rates():
    direction = "the staging cluster looks warm enough for the migration window"
    msgs = [{"role": "user", "content": "migrate auth to token rotation"}]
    msgs.append({"role": "user", "content": direction})
    for r in range(4):
        msgs.append({"role": "user", "content": "round %d question" % r})
        msgs.append({"role": "assistant", "content": "round %d answer %s" % (r, "tok " * 300)})

    def lossy_summarizer(dropped, hard=False):
        return "handled older setup rounds; no pending steps noted"

    compactor = Compactor(CompactionConfig(context_window=4000))
    result = run_continuity_eval({"name": "t", "messages": msgs, "direction": direction}, compactor)
    rates = result["rates"]
    assert rates["anchor"]["direction_continuation"] == 1.0
    assert rates["anchor"]["task_continuation"] == 1.0

    lossy = Compactor(CompactionConfig(context_window=4000))
    result2 = run_continuity_eval(
        {"name": "t", "messages": msgs, "direction": direction},
        _SummarizerCompactor(lossy, lossy_summarizer),
    )
    assert result2["rates"]["anchor"]["direction_continuation"] == 1.0
    assert result2["rates"]["summary_only"]["direction_continuation"] == 0.0
    assert result["direction_chars"] == len(direction)


def test_continuity_metric_empty_trajectory_neutral():
    result = run_continuity_eval({"name": "e", "messages": []}, Compactor())
    assert result["rates"]["anchor"]["direction_continuation"] == 1.0
