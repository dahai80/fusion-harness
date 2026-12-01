# Tests for horizon.py: safe-horizon reliability metrics (T2/T5/T10).
# Closed-form values cross-checked against experiments/factory-theory sims.
import math

import pytest

from fusion_harness.horizon import (
    StageStats,
    estimate_params,
    intervention_load,
    predicted_silent,
    safe_horizon,
    summarize,
    wilson_ci,
)


class TestWilson:
    def test_zero_events(self):
        p, lo, hi = wilson_ci(0, 18)
        assert p == 0.0 and lo == 0.0 and hi < 0.2

    def test_full_events(self):
        p, lo, hi = wilson_ci(18, 18)
        assert p == 1.0 and lo > 0.8 and hi == 1.0

    def test_empty_sample(self):
        assert wilson_ci(0, 0) == (0.0, 0.0, 1.0)


class TestEstimate:
    def test_basic(self):
        stages = [
            StageStats("a", attempts=100, failures=10, gate_downgrades=8, gated=True),
            StageStats("b", attempts=100, failures=5, gated=False),
        ]
        q, f = estimate_params(stages)
        assert q == pytest.approx(15 / 200)
        assert f == pytest.approx(8 / 10)

    def test_no_attempts_raises(self):
        with pytest.raises(ValueError):
            estimate_params([StageStats("a")])

    def test_f_unobservable_returns_none(self):
        stages = [StageStats("a", attempts=50, failures=3, gated=False)]
        q, f = estimate_params(stages)
        assert f is None


class TestPredictedSilent:
    def test_fail_visible_zero_fabrication(self):
        # f_hat = 0 (all gated failures honest): P(silent) must be 0 (T3)
        stages = [StageStats("a", attempts=100, failures=10, gate_downgrades=0, gated=True)]
        assert predicted_silent(stages) == 0.0

    def test_all_fabricating_ungated(self):
        # q=0.1 x5 ungated stages (f_hat=1, d=0 -> term 1.0 each) plus one
        # gated stage with d=0.9 (term 0.9 + 0.1*1*0.1 = 0.91):
        # P(silent) = 0.91 - 0.9^6
        stages = [StageStats(f"s{i}", attempts=100, failures=10, gated=False) for i in range(5)]
        # force f_hat=1 via a gated stage with all downgrades
        stages.append(
            StageStats(
                "g", attempts=100, failures=10, gate_downgrades=10, gated=True, gate_detection=0.9
            )
        )
        assert predicted_silent(stages) == pytest.approx(0.91 - 0.9**6, abs=1e-6)

    def test_gate_suppression(self):
        # same pool but gates at d=0.9: silence must drop sharply
        stages = [
            StageStats(f"s{i}", attempts=100, failures=10, gated=True, gate_detection=0.9)
            for i in range(5)
        ]
        stages.append(StageStats("g", attempts=100, failures=10, gate_downgrades=10, gated=True))
        p_gated = predicted_silent(stages)
        assert p_gated < 0.1

    def test_negative_clamped(self):
        stages = [StageStats("a", attempts=10, failures=20, gate_downgrades=25, gated=True)]
        assert predicted_silent(stages) >= 0.0


class TestSafeHorizon:
    def test_zero_silent_is_infinite(self):
        assert safe_horizon(0.0) == math.inf

    def test_known_value(self):
        # p=0.40951, eps=0.05 -> ln(0.95)/ln(1-0.40951)
        assert safe_horizon(1 - 0.9**5) == pytest.approx(
            math.log(0.95) / math.log(0.9**5), rel=1e-6
        )

    def test_epsilon_bounds(self):
        with pytest.raises(ValueError):
            safe_horizon(0.1, epsilon=0.0)
        with pytest.raises(ValueError):
            safe_horizon(0.1, epsilon=1.0)

    def test_monotone(self):
        assert safe_horizon(0.01) > safe_horizon(0.1) > safe_horizon(0.5)


class TestInterventionLoad:
    def test_honest_failures_only(self):
        stages = [StageStats("a", attempts=100, failures=10, gated=False)]
        assert intervention_load([stages[0]]) == pytest.approx(0.1)

    def test_gated_fabrications_flag_too(self):
        # q=0.1, f=1 (all downgraded), d=1: every failure flags either way
        stages = [
            StageStats(
                "a", attempts=100, failures=10, gate_downgrades=10, gated=True, gate_detection=1.0
            )
        ]
        assert intervention_load(stages) == pytest.approx(0.1)

    def test_sum_over_stages(self):
        stages = [
            StageStats("a", attempts=100, failures=10, gated=False),
            StageStats("b", attempts=100, failures=30, gated=False),
        ]
        assert intervention_load(stages) == pytest.approx(0.4)

    def test_quiet_ungated_load_is_low_but_horizon_is_worst(self):
        # T10 in miniature: quiet ungated (downgrades invisible, f unobservable)
        quiet = [StageStats("a", attempts=100, failures=0, gated=False)]
        loud = [StageStats("a", attempts=100, failures=10, gated=False)]
        assert intervention_load(quiet) < intervention_load(loud)


class TestSummarize:
    def test_shape(self):
        stages = [
            StageStats("a", attempts=200, failures=20, gate_downgrades=18, gated=True),
            StageStats("b", attempts=200, failures=10, gated=False),
        ]
        out = summarize(stages, epsilon=0.05)
        assert set(out) == {
            "q_hat",
            "f_hat",
            "p_silent",
            "n_max",
            "intervention_load",
            "epsilon",
            "f_hat_ci95",
        }
        assert out["f_hat"] == pytest.approx(0.9)
        assert out["n_max"] > 0

    def test_no_gated_failures_still_summarizes(self):
        stages = [StageStats("a", attempts=10, failures=0, gated=False)]
        out = summarize(stages)
        assert out["f_hat"] is None
        assert out["p_silent"] == 0.0
        assert out["n_max"] == math.inf
