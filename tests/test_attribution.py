"""GUARD-style atomic-check attribution (P2, from arXiv 2611.23476):
separate NEWLY-BROKEN from REMAINING-GAP so the proposer sees grouped
failure attribution instead of raw failure lists."""

import pytest

from fusion_harness.attribution import attribute_checks


def test_newly_broken_incumbent_passes_candidate_fails():
    out = attribute_checks({"a": True, "b": True}, {"a": True, "b": False})
    assert out["newly_broken"] == ["b"]


def test_remaining_gap_both_arms_fail():
    out = attribute_checks({"a": False}, {"a": False})
    assert out["remaining_gap"] == ["a"]


def test_passed_both_arms_pass():
    out = attribute_checks({"a": True}, {"a": True})
    assert out["passed"] == ["a"]


def test_improved_incumbent_fails_candidate_passes():
    out = attribute_checks({"a": False}, {"a": True})
    assert out["improved"] == ["a"]


def test_four_lists_partition_all_checks():
    inc = {"w": True, "x": False, "y": True, "z": False}
    cand = {"w": True, "x": True, "y": False, "z": False}
    out = attribute_checks(inc, cand)
    grouped = out["newly_broken"] + out["remaining_gap"] + out["passed"] + out["improved"]
    assert sorted(grouped) == sorted(inc)
    assert len(grouped) == len(set(grouped))


def test_mismatched_check_sets_raise():
    with pytest.raises(ValueError, match="check"):
        attribute_checks({"a": True}, {"b": True})


def test_empty_checks_all_lists_empty():
    out = attribute_checks({}, {})
    assert out == {"newly_broken": [], "remaining_gap": [], "passed": [], "improved": []}
