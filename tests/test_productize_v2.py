"""Productize-v2 tests: aggregate gate stats + fuzzy containment oracle.

Derived from rsi-research v2 verdicts (E4b gate starvation on real
tasks; E4 verbatim-oracle structural floor). All expected p values
hand-computed.
"""

import sys
import os

sys.path.insert(
    0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "evals")
)


def test_sign_stat_two_sided_exact_8of9_keeps():
    from fusion_harness.selection import compare_paired

    inc = [0.5] * 9
    cand = [0.7, 0.6, 0.8, 0.55, 0.65, 0.72, 0.61, 0.68, 0.2]
    result = compare_paired(inc, cand, stat="sign", seed=0)
    assert result["verdict"] == "keep"
    assert abs(result["p"] - 20 / 512) < 1e-12


def test_sign_stat_7of8_stays_inconclusive():
    from fusion_harness.selection import compare_paired

    inc = [0.5] * 8
    cand = [0.7, 0.6, 0.8, 0.55, 0.65, 0.72, 0.61, 0.2]
    result = compare_paired(inc, cand, stat="sign", seed=0)
    assert result["verdict"] == "inconclusive"
    assert abs(result["p"] - 18 / 256) < 1e-12


def test_sign_stat_drops_zero_deltas():
    from fusion_harness.selection import compare_paired

    inc = [0.5] * 9
    cand = [0.7, 0.6, 0.8, 0.55, 0.65, 0.72, 0.61, 0.68, 0.5]
    result = compare_paired(inc, cand, stat="sign", seed=0)
    assert result["verdict"] == "keep"
    assert result["n_pairs_used"] == 8


def test_sign_stat_rollback_direction():
    from fusion_harness.selection import compare_paired

    inc = [0.7, 0.6, 0.8, 0.55, 0.65, 0.72, 0.61, 0.68, 0.9]
    cand = [0.5] * 9
    result = compare_paired(inc, cand, stat="sign", seed=0)
    assert result["verdict"] == "rollback"


def test_trimmed_mean_stat_drops_single_outlier_keeps():
    """E4b replay shape: 7 small wins + 1 large stubborn loss, n=8.
    Plain mean test pins at its floor and refuses; trim_frac=0.125
    drops the outlier (and the max win) and keeps."""
    from fusion_harness.selection import compare_paired

    inc = [0.5] * 8
    cand = [0.7, 0.69, 0.72, 0.75, 0.8, 0.8, 0.7, -1.0]
    plain = compare_paired(inc, cand, seed=0)
    trimmed = compare_paired(inc, cand, stat="trimmed_mean", seed=0)
    assert plain["verdict"] == "inconclusive"
    assert trimmed["verdict"] == "keep"
    assert trimmed["n_pairs_used"] == 6


def test_trimmed_mean_no_outlier_matches_plain_direction():
    from fusion_harness.selection import compare_paired

    inc = [0.4, 0.5, 0.45, 0.55, 0.42, 0.48, 0.44, 0.5]
    cand = [0.9, 0.95, 0.88, 0.92, 0.91, 0.89, 0.9, 0.93]
    trimmed = compare_paired(inc, cand, stat="trimmed_mean", seed=0)
    assert trimmed["verdict"] == "keep"


def test_default_stat_unchanged_backward_compat():
    from fusion_harness.selection import compare_paired

    inc = [0.5] * 8
    cand = [0.7, 0.69, 0.72, 0.75, 0.8, 0.8, 0.7, -1.0]
    default = compare_paired(inc, cand, seed=0)
    explicit = compare_paired(inc, cand, stat="mean", seed=0)
    assert default == explicit
    assert default["verdict"] == "inconclusive"


def test_invalid_stat_raises():
    from fusion_harness.selection import compare_paired

    try:
        compare_paired([0.5], [0.6], stat="median", seed=0)
    except ValueError as exc:
        assert "stat" in str(exc)
    else:
        raise AssertionError("invalid stat must raise")


def test_fuzzy_containment_marker_token_threshold():
    from compact_bench import stub_score

    fixture = {
        "task_markers": ["fusion_harness/selection.py", "README.md"],
        "rules": [],
    }
    messages = [
        {"role": "assistant", "content": "edited fusion_harness/selection.py and the README.md"}
    ]
    verbatim = stub_score(messages, fixture)
    fuzzy = stub_score(messages, fixture, containment="fuzzy")
    assert verbatim["missing_markers"] == []
    assert fuzzy["missing_markers"] == []


def test_fuzzy_containment_below_threshold_missing():
    from compact_bench import stub_score

    fixture = {
        "task_markers": ["src/models/engine/train_loop.py"],
        "rules": [],
    }
    messages = [{"role": "assistant", "content": "touched the engine"}]
    fuzzy = stub_score(messages, fixture, containment="fuzzy")
    assert fuzzy["missing_markers"] == ["src/models/engine/train_loop.py"]
    verbatim = stub_score(messages, fixture)
    assert verbatim["missing_markers"] == ["src/models/engine/train_loop.py"]


def test_fuzzy_containment_case_and_substring_tokens():
    from compact_bench import stub_score

    fixture = {
        "task_markers": ["bench/Results/Summary.TXT"],
        "rules": [],
    }
    messages = [{"role": "assistant", "content": "updated bench/results/summary.txt today"}]
    fuzzy = stub_score(messages, fixture, containment="fuzzy")
    assert fuzzy["missing_markers"] == []


def test_fuzzy_rule_recall_same_token_rule():
    from compact_bench import stub_score

    fixture = {
        "task_markers": [],
        "rules": ["Always run the full test suite before merging."],
    }
    messages = [{"role": "assistant", "content": "Note: run the full test suite before merging."}]
    fuzzy = stub_score(messages, fixture, containment="fuzzy")
    assert fuzzy["rule_recall"] == 1.0
    assert fuzzy["missing_rules"] == []


def test_fuzzy_default_is_verbatim_shape_compat():
    from compact_bench import stub_score

    fixture = {"task_markers": ["x.py"], "rules": ["Keep it simple."]}
    messages = [{"role": "assistant", "content": "x.py Keep it simple."}]
    default = stub_score(messages, fixture)
    explicit = stub_score(messages, fixture, containment="verbatim")
    assert default == explicit
    assert set(default.keys()) == {"success", "missing_markers", "rule_recall", "missing_rules"}
