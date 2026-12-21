"""Selection protocol (issue #186, proposed): eval-gated A/B comparator.
Winner's Curse discipline (arXiv 2610.09239): max-score selection on
noisy small evals picks luck — a promotion needs effect beyond the
incumbent's noise band AND permutation significance; noise-only pairs
must resolve inconclusive. Plus HoldoutSplit enforcing train/holdout
separation at the data layer. Pure stdlib, deterministic given seed."""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "evals"))

from fusion_harness.selection import (  # noqa: E402
    HoldoutSplit,
    anchor_severity,
    anchor_violations,
    compare,
    noise_band_from_trials,
)


def test_first_fixture_pair_requires_equal_trial_counts():
    import pytest

    with pytest.raises(ValueError, match="trials per fixture must be equal"):
        noise_band_from_trials([[0.0, 1.0, 2.0]], [[0.0, 1.0]])


def test_anchor_helpers_reject_mismatched_parallel_inputs():
    import pytest

    anchors = {"f1": 1.0, "f2": 1.0, "f3": 1.0}
    with pytest.raises(ValueError, match="same length"):
        anchor_violations(anchors, ["f1", "f2", "f3"], [0.0, 0.0], 0.0)
    with pytest.raises(ValueError, match="same length"):
        anchor_severity(anchors, ["f1", "f2", "f3"], [0.0, 0.0], 0.0)


def test_identical_scores_inconclusive():
    result = compare([0.7, 0.72, 0.69], [0.7, 0.72, 0.69], seed=7)
    assert result["verdict"] == "inconclusive"
    assert result["p"] > 0.05


def test_clear_improvement_keeps():
    incumbent = [0.60, 0.61, 0.59, 0.62, 0.60]
    candidate = [0.85, 0.86, 0.84, 0.87, 0.85]
    result = compare(incumbent, candidate, seed=7)
    assert result["verdict"] == "keep"
    assert result["p"] < 0.05


def test_clear_regression_rolls_back():
    incumbent = [0.85, 0.86, 0.84, 0.87, 0.85]
    candidate = [0.60, 0.61, 0.59, 0.62, 0.60]
    result = compare(incumbent, candidate, seed=7)
    assert result["verdict"] == "rollback"


def test_noise_only_pair_inconclusive():
    incumbent = [0.60, 0.75, 0.55, 0.80, 0.50, 0.70]
    candidate = [0.72, 0.58, 0.78, 0.52, 0.74, 0.60]
    result = compare(incumbent, candidate, seed=7)
    assert result["verdict"] == "inconclusive"


def test_small_effect_within_noise_band_inconclusive():
    incumbent = [0.60, 0.75, 0.55, 0.80, 0.50, 0.70]
    candidate = [0.68, 0.62, 0.75, 0.58, 0.72, 0.65]
    result = compare(incumbent, candidate, seed=7, alpha=0.05)
    assert result["verdict"] == "inconclusive"


def test_report_fields_present():
    result = compare([0.5, 0.6], [0.7, 0.8], seed=7)
    assert set(result) >= {
        "verdict",
        "p",
        "noise_band",
        "incumbent_mean",
        "candidate_mean",
        "delta",
    }


def test_deterministic_given_seed():
    a = compare([0.5, 0.6, 0.55], [0.65, 0.58, 0.7], seed=42)
    b = compare([0.5, 0.6, 0.55], [0.65, 0.58, 0.7], seed=42)
    assert a == b


def test_empty_scores_inconclusive_not_crash():
    result = compare([], [0.5], seed=7)
    assert result["verdict"] == "inconclusive"
    result = compare([0.5], [], seed=7)
    assert result["verdict"] == "inconclusive"


def test_holdout_split_disjoint_and_deterministic():
    cases = ["c%d" % i for i in range(20)]
    s1 = HoldoutSplit(cases, holdout_frac=0.25, seed=11)
    s2 = HoldoutSplit(cases, holdout_frac=0.25, seed=11)
    assert s1.holdout == s2.holdout
    assert not set(s1.train) & set(s1.holdout)
    assert sorted(s1.train + s1.holdout) == sorted(cases)
    assert len(s1.holdout) == 5


def test_holdout_split_contains_sealed_flag():
    s = HoldoutSplit(["a", "b", "c", "d"], holdout_frac=0.5, seed=3)
    assert s.sealed is True
    assert s.opened is False
    s.open()
    assert s.opened is True


def test_holdout_double_open_raises():
    s = HoldoutSplit(["a", "b", "c", "d"], holdout_frac=0.5, seed=3)
    s.open()
    try:
        s.open()
    except ValueError as exc:
        assert "single-use" in str(exc)
    else:
        raise AssertionError("second open() must raise — holdout is single-use")


def test_holdout_frac_validated():
    for bad in (0.0, 1.0, -0.2, 1.5):
        try:
            HoldoutSplit(["a", "b"], holdout_frac=bad, seed=0)
        except ValueError:
            pass
        else:
            raise AssertionError("holdout_frac=%r must be rejected" % bad)


def test_compare_paired_rejects_degenerate_trim_frac():
    import pytest

    from fusion_harness.selection import compare_paired

    with pytest.raises(ValueError, match="trim_frac"):
        compare_paired([0.1, 0.2], [0.3, 0.4], stat="trimmed_mean", trim_frac=0.5)


def test_compare_paired_clear_improvement_keeps():
    from fusion_harness.selection import compare_paired

    inc = [0.40, 0.50, 0.45, 0.55, 0.42, 0.48]
    cand = [0.90, 0.95, 0.88, 0.92, 0.91, 0.89]
    result = compare_paired(inc, cand, seed=7)
    assert result["verdict"] == "keep"


def test_compare_paired_clear_regression_rolls_back():
    from fusion_harness.selection import compare_paired

    inc = [0.9] * 8
    cand = [0.1] * 8
    result = compare_paired(inc, cand, seed=7)
    assert result["verdict"] == "rollback"
    assert abs(result["p"] - 2 / 256) < 1e-12


def test_compare_paired_hand_computed_floor():
    # Deltas [2,2,2,2]: observed |mean| = 2; of 16 sign-flip masks only the
    # all-keep and all-flip masks reach |sum| >= 8, so p = 2/16 = 0.125 —
    # exactly the n=4 permutation floor 2/2^(n-1). Assert against the hand
    # value, not against another call into the same code path.
    from fusion_harness.selection import compare_paired

    result = compare_paired([0.0, 0.0, 0.0, 0.0], [2.0, 2.0, 2.0, 2.0], seed=0)
    assert result["p"] == 0.125
    assert result["verdict"] == "inconclusive"


def test_compare_paired_noisy_absolute_gap_but_consistent_deltas_keeps():
    """The E1 failure mode: cross-fixture variance swamps the two-sample
    band, but per-fixture deltas are uniformly positive — paired test
    must keep where compare() said inconclusive."""
    from fusion_harness.selection import compare, compare_paired

    inc = [0.30, 0.60, 0.45, 0.75, 0.50, 0.55]
    cand = [0.45, 0.75, 0.60, 0.90, 0.65, 0.70]
    two_sample = compare(inc, cand, seed=7)
    paired = compare_paired(inc, cand, seed=7)
    assert two_sample["verdict"] == "inconclusive"
    assert paired["verdict"] == "keep"


def test_compare_paired_mixed_deltas_inconclusive():
    from fusion_harness.selection import compare_paired

    inc = [0.50, 0.60, 0.70, 0.80]
    cand = [0.55, 0.58, 0.65, 0.95]
    result = compare_paired(inc, cand, seed=7)
    assert result["verdict"] == "inconclusive"


def test_compare_paired_length_mismatch_raises():
    from fusion_harness.selection import compare_paired

    try:
        compare_paired([0.5, 0.6], [0.5], seed=7)
    except ValueError as exc:
        assert "same length" in str(exc)
    else:
        raise AssertionError("mismatched pairs must raise")


def test_compare_paired_noninferiority_accepts_within_margin():
    from fusion_harness.selection import compare_paired

    inc = [0.70, 0.72, 0.69, 0.71, 0.70, 0.73]
    cand = [0.68, 0.70, 0.67, 0.69, 0.68, 0.71]
    result = compare_paired(inc, cand, seed=7, noninferiority_margin=0.05)
    assert result["verdict"] == "keep"
    assert result["delta"] < 0.0
    assert result["noninferiority_margin"] == 0.05


def test_compare_paired_noninferiority_rejects_beyond_margin():
    from fusion_harness.selection import compare_paired

    inc = [0.70, 0.72, 0.69, 0.71, 0.70, 0.73]
    cand = [0.60, 0.62, 0.59, 0.61, 0.60, 0.63]
    result = compare_paired(inc, cand, seed=7, noninferiority_margin=0.05)
    assert result["verdict"] != "keep"


def test_compare_paired_noninferiority_zero_margin_is_default():
    from fusion_harness.selection import compare_paired

    inc = [0.70, 0.72, 0.69]
    cand = [0.68, 0.70, 0.67]
    result_default = compare_paired(inc, cand, seed=7)
    result_zero = compare_paired(inc, cand, seed=7, noninferiority_margin=0.0)
    assert result_default["verdict"] == result_zero["verdict"]
    assert result_default["p"] == result_zero["p"]


def test_compare_paired_noninferiority_improvement_still_keeps():
    from fusion_harness.selection import compare_paired

    inc = [0.60, 0.61, 0.59, 0.62, 0.60, 0.63]
    cand = [0.85, 0.86, 0.84, 0.87, 0.85, 0.88]
    result = compare_paired(inc, cand, seed=7, noninferiority_margin=0.05)
    assert result["verdict"] == "keep"
    assert result["delta"] > 0.0


def test_compare_paired_noninferiority_rollback_still_fires():
    from fusion_harness.selection import compare_paired

    inc = [0.85, 0.86, 0.84, 0.87, 0.85, 0.88]
    cand = [0.50, 0.51, 0.49, 0.52, 0.50, 0.53]
    result = compare_paired(inc, cand, seed=7, noninferiority_margin=0.05)
    assert result["verdict"] == "rollback"


def test_anchor_severity_returns_zero_when_no_violations():
    from fusion_harness.selection import anchor_severity

    anchors = {"math": 0.8, "code": 0.9}
    names = ["math", "code"]
    means = [0.85, 0.92]
    result = anchor_severity(anchors, names, means, anchor_tol=0.05)
    assert result["severity"] == 0.0
    assert result["violations"] == []


def test_anchor_severity_computes_weighted_loss():
    from fusion_harness.selection import anchor_severity

    anchors = {"math": 0.8, "code": 0.9}
    names = ["math", "code"]
    means = [0.7, 0.92]
    result = anchor_severity(anchors, names, means, anchor_tol=0.05)
    assert result["severity"] > 0.0
    assert "math" in result["violations"]
    assert result["total_loss"] > 0.0
    assert result["max_loss"] > 0.0


def test_anchor_severity_asymmetric_weight():
    from fusion_harness.selection import anchor_severity

    anchors = {"math": 0.8}
    names = ["math"]
    means = [0.7]
    symmetric = anchor_severity(anchors, names, means, anchor_tol=0.05)
    asymmetric = anchor_severity(anchors, names, means, anchor_tol=0.05, loss_weight=2.0)
    assert asymmetric["severity"] > symmetric["severity"]


def test_anchor_severity_skips_unknown_fixtures():
    from fusion_harness.selection import anchor_severity

    anchors = {"math": 0.8}
    names = ["math", "unknown_fixture"]
    means = [0.85, 0.1]
    result = anchor_severity(anchors, names, means, anchor_tol=0.05)
    assert result["severity"] == 0.0


def test_anchor_severity_within_tolerance():
    from fusion_harness.selection import anchor_severity

    anchors = {"math": 0.8}
    names = ["math"]
    means = [0.77]
    result = anchor_severity(anchors, names, means, anchor_tol=0.05)
    assert result["severity"] == 0.0
    assert result["violations"] == []
