"""Issue #325 tests: cross-family judge calibration — Spearman, dual
constraint, coverage."""

import pytest

from fusion_harness.judge_calibration import (
    CalibrationError,
    calibrate,
    spearman_rho,
)


def test_spearman_perfect_and_inverse():
    xs = [1, 2, 3, 4, 5]
    assert abs(spearman_rho(xs, xs) - 1.0) < 1e-9
    assert abs(spearman_rho(xs, list(reversed(xs))) + 1.0) < 1e-9


def test_spearman_ties_average_ranks():
    xs = [1, 2, 2, 3]
    ys = [10, 20, 30, 40]
    rho = spearman_rho(xs, ys)
    assert 0.0 < rho < 1.0, "ties reduce correlation below 1"


def test_calibration_passes_aligned_scores():
    samples = [(4.0, 4.1), (3.9, 4.0), (4.2, 4.3), (4.5, 4.4), (4.1, 4.2), (3.8, 3.9)]
    report = calibrate(
        samples,
        judge_model_id="gpt-5.2-vision-2026-10-15",
        judge_prompt_sha="abc",
        seed_set_sha="def",
    )
    assert report.passed, report.reasons
    assert abs(report.mean_bias) <= 0.30
    assert report.mean_offline_judge >= 3.8
    assert report.judge_model_id == "gpt-5.2-vision-2026-10-15"


def test_calibration_fails_on_systematic_inflation():
    """Perfect rank agreement but VisualQA systematically +1.0 higher."""
    samples = [(4.0, 3.0), (4.5, 3.5), (5.0, 4.0), (4.2, 3.2), (4.8, 3.8)]
    report = calibrate(samples)
    assert not report.passed
    assert any("systematic inflation" in r for r in report.reasons), (
        "rho alone is blind to constant drift"
    )


def test_calibration_fails_on_low_offline_mean():
    samples = [(2.0, 2.0), (2.5, 2.5), (3.0, 3.0)]
    report = calibrate(samples)
    assert not report.passed
    assert any("OfflineJudge mean" in r for r in report.reasons)


def test_calibration_fails_on_rank_disagreement():
    samples = [(4.0, 2.0), (2.0, 4.0), (4.5, 2.5), (2.5, 4.5)]
    report = calibrate(samples)
    assert not report.passed
    assert any("Spearman rho" in r for r in report.reasons)


def test_coverage_below_20pct_fails():
    samples = [(4.0, 4.1), (4.2, 4.0), (4.1, 4.3), (3.9, 4.0), (4.4, 4.2)]
    report = calibrate(samples, total_ga_run_size=50)
    assert not report.passed
    assert any("coverage" in r for r in report.reasons)


def test_validation_errors():
    with pytest.raises(CalibrationError):
        calibrate([])
    with pytest.raises(CalibrationError):
        spearman_rho([1, 2], [1])
    with pytest.raises(CalibrationError):
        spearman_rho([1], [1])
    with pytest.raises(CalibrationError):
        spearman_rho([1, 1, 1], [2, 2, 2])
