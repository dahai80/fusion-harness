"""Continuation-validity probe (CompAct-Bench arXiv 2611.25673 middle
ground): compaction quality measured by whether task STATE needed to
continue execution survives — probe questions answerable only from
retained working context. Sits between intrinsic stub_score (checks
needles) and full downstream continuation (needs an executor loop):
stdlib-testable, deterministic, zero model calls."""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "evals"))

from compact_bench import load_fixtures, probe_continuation  # noqa: E402
from fusion_harness.compactor import CompactionConfig, Compactor  # noqa: E402


class _Passthrough:
    def compact(self, messages, level="warning"):
        return list(messages)


class _StateDropper:
    # Emulates a compactor that keeps the transcript skeleton but loses
    # the task state an executor needs to continue.
    def compact(self, messages, level="warning"):
        return [{"role": "system", "content": "Summary: work continued."}]


def _fixture_with_probes():
    fixture = dict([f for f in load_fixtures() if f["name"] == "rule-heavy-session"][0])
    fixture["probe_questions"] = [
        {"question": "q-port", "answer": "fusion-gateway port 11432"},
        {"question": "q-credentials", "answer": "rotate credentials"},
    ]
    return fixture


def test_state_retained_full_recall():
    out = probe_continuation(_Passthrough(), _fixture_with_probes())
    assert out["probe_recall"] == 1.0
    assert out["unanswered"] == []


def test_state_lost_zero_recall():
    out = probe_continuation(_StateDropper(), _fixture_with_probes())
    assert out["probe_recall"] == 0.0
    assert len(out["unanswered"]) == 2


class _Partial:
    # Keeps the deploy entrypoint fact but loses the credential rule —
    # task state half-survives, the probe must say exactly which half.
    def compact(self, messages, level="warning"):
        return [
            {"role": "system", "content": "deploys go through fusion-gateway port 11432"}
        ]


def test_partial_retention_reports_what_answered():
    out = probe_continuation(_Partial(), _fixture_with_probes())
    assert out["probe_recall"] == 0.5
    assert [u["question"] for u in out["unanswered"]] == ["q-credentials"]


def test_no_probes_is_neutral_not_crash():
    fixture = load_fixtures()[0]
    out = probe_continuation(_Passthrough(), fixture)
    assert out["probe_recall"] == 1.0
    assert out["unanswered"] == []


def test_real_compactor_keeps_continuation_state():
    # The CI compactor already retains rules and markers verbatim at these
    # windows; continuation state must survive with them.
    config = CompactionConfig(
        context_window=1400,
        warning_buffer=400,
        error_buffer=300,
        manual_buffer=100,
        keep_recent_rounds=3,
        clear_tool_results=True,
    )
    out = probe_continuation(Compactor(config=config), _fixture_with_probes())
    assert out["probe_recall"] == 1.0, out["unanswered"]


def test_benchmark_fixture_carries_probe_questions():
    fixture = [f for f in load_fixtures() if f["name"] == "rule-heavy-session"][0]
    assert len(fixture["probe_questions"]) >= 2
