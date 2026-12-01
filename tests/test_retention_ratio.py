"""Retention-ratio reporting (CompAct-Bench arXiv 2611.25673, IRC-lite):
compaction comparisons confound quality with output length unless
retention is reported and comparable. run_fixture already records
tokens_full/tokens_compacted; expose the character-level retention
ratio alongside so cross-compactor results can be stratified at matched
retention. Pure reporting — no calibration loop, no behavior change."""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "evals"))

from compact_bench import load_fixtures, run_fixture  # noqa: E402
from fusion_harness.compactor import CompactionConfig, Compactor  # noqa: E402


class _Passthrough:
    def compact(self, messages, level="warning"):
        return list(messages)


class _Halver:
    def compact(self, messages, level="warning"):
        out = []
        for m in messages:
            c = str(m.get("content") or "")
            out.append({**m, "content": c[: len(c) // 2]})
        return out


def test_retention_ratio_fields_present():
    out = run_fixture(_Passthrough(), load_fixtures()[0])
    assert out["retention_ratio"] == 1.0
    assert out["char_retention_ratio"] == 1.0


def test_retention_ratio_tracks_shrinkage():
    out = run_fixture(_Halver(), load_fixtures()[0])
    assert 0.0 < out["retention_ratio"] < 1.0
    assert out["char_retention_ratio"] <= 0.55


def test_real_compactor_reports_ratio_below_one():
    config = CompactionConfig(
        context_window=1400,
        warning_buffer=400,
        error_buffer=300,
        manual_buffer=100,
        keep_recent_rounds=3,
        clear_tool_results=True,
    )
    out = run_fixture(Compactor(config=config), load_fixtures()[0])
    assert 0.0 < out["retention_ratio"] <= 1.0


def test_empty_fixture_ratio_neutral():
    out = run_fixture(_Halver(), {"name": "empty", "messages": [], "task_markers": [], "rules": []})
    assert out["retention_ratio"] == 1.0
    assert out["char_retention_ratio"] == 1.0
