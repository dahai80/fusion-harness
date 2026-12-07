"""Compaction-placement cache checks (issue #254, arXiv 2610.28577).

A compaction rewriting a MIDDLE segment of a cached trajectory invalidates
the KV cache for every later turn — savings get repaid as recomputation.
Suffix-local compaction keeps the cached head byte-identical and replaces
the tail with fresh content. Deterministic, zero model calls.
"""

import logging

from fusion_harness.cache_discipline import (
    CompactionPlacementTracker,
    compaction_placement_report,
    estimate_context_tokens,
)

logging.getLogger().setLevel(logging.CRITICAL)


def _msg(role, content):
    return {"role": role, "content": content}


def _trajectory():
    return [
        _msg("system", "kernel prompt"),
        _msg("user", "task: read the config"),
        _msg("assistant", "reading"),
        _msg("user", "now grep for timeouts"),
        _msg("assistant", "found 3 timeouts"),
        _msg("user", "summarize findings"),
    ]


def test_suffix_local_compaction_passes():
    original = _trajectory()
    compacted = [original[0], _msg("user", "summary: config read, 3 timeouts found, deploy next")]
    report = compaction_placement_report(original, compacted)
    assert report["suffix_local"] is True
    assert report["mid_prefix_rewrite"] is False
    assert report["cache_ok"] is True
    assert report["rewrite_start"] == 1


def test_pure_append_passes():
    original = _trajectory()
    extended = original + [_msg("assistant", "deploying now")]
    report = compaction_placement_report(original, extended)
    assert report["cache_ok"] is True
    assert report["prefix_intact_msgs"] == len(original)


def test_identical_context_is_neutral():
    original = _trajectory()
    report = compaction_placement_report(original, list(original))
    assert report["cache_ok"] is True
    assert report["token_savings"] == 0
    assert report["invalidation_tokens"] == 0


def test_kept_tail_splice_is_flagged_as_mid_prefix_rewrite():
    original = _trajectory()
    compacted = [original[0], _msg("user", "summary of early turns"), original[4], original[5]]
    report = compaction_placement_report(original, compacted)
    assert report["mid_prefix_rewrite"] is True
    assert report["suffix_local"] is False
    assert report["cache_ok"] is False
    assert report["invalidation_tokens"] > 0
    assert report["rewrite_start"] == 1


def test_mid_prefix_replacement_with_later_survivor_is_flagged():
    original = _trajectory()
    compacted = [
        original[0],
        original[1],
        original[2],
        original[3],
        _msg("assistant", "folded the tool sweep"),
        original[5],
    ]
    report = compaction_placement_report(original, compacted)
    assert report["mid_prefix_rewrite"] is True
    assert report["rewrite_start"] == 4


def test_hard_truncate_to_tail_still_rewrites_from_zero():
    original = _trajectory()
    report = compaction_placement_report(original, original[-2:])
    assert report["mid_prefix_rewrite"] is True
    assert report["rewrite_start"] == 0
    assert report["invalidation_tokens"] == report["original_tokens"]


def test_full_fresh_rewrite_is_suffix_local_with_full_invalidation():
    original = _trajectory()
    compacted = [_msg("system", "fresh summary of the whole task")]
    report = compaction_placement_report(original, compacted)
    assert report["suffix_local"] is True
    assert report["invalidation_tokens"] == report["original_tokens"]
    assert report["token_savings"] > 0


def test_cost_report_pairs_savings_with_invalidation():
    original = _trajectory()
    compacted = [original[0], _msg("user", "summary of early turns"), original[4], original[5]]
    report = compaction_placement_report(original, compacted)
    assert report["original_tokens"] > report["compacted_tokens"]
    assert report["token_savings"] == report["original_tokens"] - report["compacted_tokens"]
    assert report["invalidation_tokens"] >= report["token_savings"]
    assert report["net_savings"] == report["token_savings"] - report["invalidation_tokens"]


def test_estimate_context_tokens_counts_tool_calls():
    msgs = [
        _msg("user", "12345678"),
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [{"function": {"name": "grep", "arguments": "12345678"}}],
        },
    ]
    assert estimate_context_tokens(msgs, chars_per_token=4) == 5


def test_tracker_records_boundaries_and_flags_mid_rewrite():
    original = _trajectory()
    compacted = [original[0], _msg("user", "summary"), original[4], original[5]]
    tracker = CompactionPlacementTracker()
    report = tracker.check("session-1", original, compacted)
    assert report["mid_prefix_rewrite"] is True
    assert report["session"] == "session-1"
    assert len(tracker.boundaries("session-1")) == 1
    assert tracker.boundaries("session-1")[0]["rewrite_start"] == report["rewrite_start"]
    fresh_tail = [original[0], _msg("user", "summary: deploy next")]
    report2 = tracker.check("session-1", original, fresh_tail)
    assert report2["suffix_local"] is True
    assert len(tracker.boundaries("session-1")) == 2


def test_tracker_sessions_are_isolated():
    tracker = CompactionPlacementTracker()
    tracker.record("a", 0, 5)
    assert tracker.boundaries("b") == []
