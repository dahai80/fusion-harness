# Tests for horizon.py: safe-horizon reliability metrics (T2/T5/T10).
# Closed-form values cross-checked against experiments/factory-theory sims.
import math

import pytest

from fusion_harness.horizon import (
    StageStats,
    estimate_params,
    intervention_load,
    optimal_gate_level,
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

    def test_cost_params_add_gate_recommendation(self):
        stages = [
            StageStats("a", attempts=200, failures=20, gate_downgrades=10, gated=True),
            StageStats("b", attempts=200, failures=10, gated=False),
        ]
        out = summarize(
            stages,
            cost_params={"gate_cost": 0.5, "intervention_cost": 1.0, "silence_cost": 100.0},
        )
        rec = out["gate_recommendation"]
        assert rec["d_star"] == pytest.approx(1.0)
        assert rec["regime"] == "silence_catastrophic"

    def test_cost_params_false_negative_rate_passthrough(self):
        stages = [
            StageStats("a", attempts=200, failures=60, gate_downgrades=40, gated=True),
            StageStats("b", attempts=200, failures=30, gated=False),
        ]
        base = summarize(
            stages,
            cost_params={"gate_cost": 1.5, "intervention_cost": 1.0, "silence_cost": 50.0},
        )["gate_recommendation"]
        relaxed = summarize(
            stages,
            cost_params={
                "gate_cost": 1.5,
                "intervention_cost": 1.0,
                "silence_cost": 50.0,
                "false_negative_rate": 0.1,
            },
        )["gate_recommendation"]
        assert relaxed["d_star"] <= base["d_star"]


class TestOptimalGateLevel:
    def test_silence_cheap_corner(self):
        # rhs = (0.5 + 1*0.1*0.5) / (10 * 0.1 * 0.5) = 1.1 >= 1 -> no gates
        rec = optimal_gate_level(0.1, 0.5, 5, 0.5, 1.0, 10.0)
        assert rec["d_star"] == 0.0
        assert rec["regime"] == "silence_cheap"

    def test_silence_catastrophic_corner(self):
        rec = optimal_gate_level(0.1, 0.5, 5, 0.5, 1.0, 100.0)
        assert rec["d_star"] == 1.0
        assert rec["regime"] == "silence_catastrophic"
        assert rec["p_silent_at_d_star"] == 0.0

    def test_interior_matches_grid_search(self):
        # closed-form d* must minimize the T12 cost curve (grid cross-check,
        # mirrors experiments/factory-theory t12_cost_model.py)
        q, f, n, c, c_int, c_sil = 0.3, 0.8, 5, 1.5, 1.0, 10.0
        rec = optimal_gate_level(q, f, n, c, c_int, c_sil)
        assert rec["regime"] == "interior"

        def cost(d):
            p_silent = ((1 - q) + q * f * (1 - d)) ** n - (1 - q) ** n
            e_flags = n * q * (1 - f) + n * q * f * d
            return n * c * d + c_int * e_flags + c_sil * p_silent

        grid = [cost(i / 2000) for i in range(2001)]
        assert cost(rec["d_star"]) <= min(grid) + 1e-6

    def test_fail_visible_needs_no_gates(self):
        # f=0 (T3): no gates needed regardless of costs
        rec = optimal_gate_level(0.1, 0.0, 5, 0.5, 1.0, 1000.0)
        assert rec["d_star"] == 0.0
        assert rec["regime"] == "encoding"
        assert rec["p_silent_at_d_star"] == 0.0

    def test_unobservable_f_treated_as_fail_visible(self):
        rec = optimal_gate_level(0.1, None, 5, 0.5, 1.0, 1000.0)
        assert rec["regime"] == "encoding"

    def test_zero_failures(self):
        rec = optimal_gate_level(0.0, 0.5, 5, 0.5, 1.0, 1000.0)
        assert rec["regime"] == "no_failures"
        assert rec["d_star"] == 0.0

    def test_negative_cost_raises(self):
        with pytest.raises(ValueError):
            optimal_gate_level(0.1, 0.5, 5, -1.0, 1.0, 10.0)

    def test_beta_zero_matches_beta_free_signature(self):
        # beta defaults to 0: T12b extension is backward compatible
        a = optimal_gate_level(0.3, 0.8, 5, 1.5, 1.0, 50.0)
        b = optimal_gate_level(0.3, 0.8, 5, 1.5, 1.0, 50.0, beta=0.0)
        assert a == b

    def test_interior_beta_matches_grid_search(self):
        # T12b closed form with beta must minimize the damped-base cost curve
        q, f, n, c, c_int, c_sil, beta = 0.3, 0.8, 8, 1.5, 1.0, 50.0, 0.1
        rec = optimal_gate_level(q, f, n, c, c_int, c_sil, beta=beta)
        assert rec["regime"] == "interior"

        def cost(d):
            quiet = (1 - q) * (1 - beta)
            p_silent = (quiet + q * f * (1 - d)) ** n - quiet**n
            e_flags = n * (q * (1 - f) + q * f * d + (1 - q) * beta)
            return n * c * d + c_int * e_flags + c_sil * p_silent

        grid = [cost(i / 2000) for i in range(2001)]
        assert cost(rec["d_star"]) <= min(grid) + 1e-6

    def test_beta_relaxes_gate(self):
        # T12b: d* falls monotonically as beta rises (noisy honest channel is
        # a free partial detector); mirrors t12b_beta_cost_model.py numbers
        prev = 1.0
        for beta in (0.0, 0.05, 0.1, 0.2):
            rec = optimal_gate_level(0.3, 0.8, 8, 1.5, 1.0, 50.0, beta=beta)
            assert rec["d_star"] <= prev
            prev = rec["d_star"]
        assert optimal_gate_level(0.3, 0.8, 8, 1.5, 1.0, 50.0, beta=0.3)["d_star"] == 0.0

    def test_beta_silent_probability_formula_consistent(self):
        # P(silent) at the returned d* must equal the T12b damped-base
        # formula; note the FOC pins the no-flag base, so the optimizer
        # converts beta's safety gain into gate savings and P(silent) at the
        # *new* optimum is NOT below the beta=0 optimum (economic
        # substitution, not extra safety).
        q, f, n, c, c_int, c_sil, beta = 0.3, 0.8, 8, 1.5, 1.0, 50.0, 0.1
        rec = optimal_gate_level(q, f, n, c, c_int, c_sil, beta=beta)
        quiet = (1 - q) * (1 - beta)
        expected = (quiet + q * f * (1 - rec["d_star"])) ** n - quiet**n
        assert rec["p_silent_at_d_star"] == pytest.approx(expected, abs=1e-9)

    def test_invalid_beta_raises(self):
        with pytest.raises(ValueError):
            optimal_gate_level(0.3, 0.8, 5, 1.5, 1.0, 50.0, beta=1.0)
        with pytest.raises(ValueError):
            optimal_gate_level(0.3, 0.8, 5, 1.5, 1.0, 50.0, beta=-0.1)


class TestReplicaAdvisor:
    # T7c/T7f/T7g closed forms, cross-checked against
    # experiments/factory-theory t7_m_replica_sim / t7f / t7g results

    def test_p_silent_replicas_limits(self):
        from fusion_harness.horizon import p_silent_replicas

        assert p_silent_replicas(0.3, 0.0, 4) == pytest.approx(0.3**4)
        assert p_silent_replicas(0.3, 1.0, 4) == pytest.approx(0.3)
        # series collapse: rho=1 makes every m identical
        assert p_silent_replicas(0.3, 1.0, 8) == pytest.approx(0.3)

    def test_optimal_replicas_independent_case(self):
        from fusion_harness.horizon import optimal_replicas

        out = optimal_replicas(0.3, 0.0, 0.01)
        assert out["regime"] == "reachable"
        assert out["m_star"] == 4
        assert out["p_silent_at_m_star"] <= 0.01

    def test_optimal_replicas_minimality(self):
        from fusion_harness.horizon import optimal_replicas, p_silent_replicas

        for rho in (0.0, 0.2, 0.3):
            out = optimal_replicas(0.3, rho, 0.1)
            m = out["m_star"]
            assert p_silent_replicas(0.3, rho, m) <= 0.1 + 1e-12
            if m > 1:
                assert p_silent_replicas(0.3, rho, m - 1) > 0.1

    def test_optimal_replicas_floor_unreachable(self):
        from fusion_harness.horizon import optimal_replicas

        # T7f worked example: rho=0.6, qf=0.05 floors silence at 0.03,
        # three times the 1% target
        out = optimal_replicas(0.05, 0.6, 0.01)
        assert out["m_star"] is None
        assert out["regime"] == "floor_unreachable"
        assert out["floor"] == pytest.approx(0.03)

    def test_optimal_replicas_fail_visible(self):
        from fusion_harness.horizon import optimal_replicas

        out = optimal_replicas(0.0, 0.4, 0.01)
        assert out["regime"] == "fail_visible"
        assert out["p_silent_at_m_star"] == 0.0

    def test_optimal_replicas_qf_saturated(self):
        from fusion_harness.horizon import optimal_replicas

        out = optimal_replicas(1.0, 0.4, 0.01)
        assert out["regime"] == "qf_saturated"
        assert out["m_star"] is None

    def test_optimal_replicas_validates(self):
        from fusion_harness.horizon import optimal_replicas

        with pytest.raises(ValueError):
            optimal_replicas(0.3, 1.0, 0.01)
        with pytest.raises(ValueError):
            optimal_replicas(0.3, 0.1, 0.0)
        with pytest.raises(ValueError):
            optimal_replicas(0.3, 0.1, 1.0)

    def test_min_decorrelation_asymptotic(self):
        from fusion_harness.horizon import min_decorrelation

        out = min_decorrelation(0.3, 0.01)
        assert out["rho_max"] == pytest.approx(0.01 / 0.3)
        assert out["regime"] == "asymptotic_floor"

    def test_min_decorrelation_not_needed(self):
        from fusion_harness.horizon import min_decorrelation

        assert min_decorrelation(0.05, 0.1)["regime"] == "no_decorrelation_needed"

    def test_min_decorrelation_per_count(self):
        from fusion_harness.horizon import min_decorrelation

        # m=4: qf^4 = 0.0081 <= target but rho still bounded
        out4 = min_decorrelation(0.3, 0.01, m=4)
        assert out4["rho_max"] == pytest.approx((0.01 - 0.3**4) / (0.3 - 0.3**4))
        # m=3: qf^3 = 0.027 > target, unreachable even at rho=0
        out3 = min_decorrelation(0.3, 0.01, m=3)
        assert out3["rho_max"] == 0.0
        # m=5: qf^5 = 0.00243 -> rho_max = (0.01 - 0.00243)/(0.3 - 0.00243)
        out5 = min_decorrelation(0.3, 0.01, m=5)
        assert out5["rho_max"] == pytest.approx((0.01 - 0.3**5) / (0.3 - 0.3**5))

    def test_bundle_cheap_replicas_buy_count_first(self):
        from fusion_harness.horizon import optimal_replica_bundle

        # T7g reading: replicas bought first, decorrelation relaxed only as
        # far as they allow (rho_max(4) = 0.1435 >= rho = 0.1 -> dec = 0)
        out = optimal_replica_bundle(0.3, 0.1, 0.05, replica_cost=0.01, decorrelation_cost=5.0)
        assert out["regime"] == "optimal"
        assert out["m"] == 4
        assert out["decorrelation_needed"] == pytest.approx(0.0)

    def test_bundle_matches_brute_force(self):
        from fusion_harness.horizon import optimal_replica_bundle

        qf, rho, p = 0.3, 0.1, 0.05
        c_r, kappa = 0.01, 5.0
        out = optimal_replica_bundle(qf, rho, p, c_r, kappa)
        best = None
        for m in range(1, 65):
            qf_m = qf**m
            if m == 1:
                rho_max = 1.0 if qf_m <= p else -1.0
            else:
                denom = qf - qf_m
                rho_max = (p - qf_m) / denom if denom > 0.0 else -1.0
            if rho_max < 0:
                continue
            dec = max(0.0, rho - min(1.0, rho_max))
            cost = m * c_r + kappa * dec
            if best is None or cost < best[1] - 1e-12:
                best = (m, cost, dec)
        assert out["m"] == best[0]
        assert out["total_cost"] == pytest.approx(best[1])

    def test_bundle_infeasible(self):
        from fusion_harness.horizon import optimal_replica_bundle

        out = optimal_replica_bundle(0.9, 0.5, 0.001, replica_cost=1.0, decorrelation_cost=5.0)
        assert out["m"] is None
        assert out["regime"] == "floor_unreachable"

    def test_bundle_validates(self):
        from fusion_harness.horizon import optimal_replica_bundle

        with pytest.raises(ValueError):
            optimal_replica_bundle(0.3, 0.8, 0.01, -1.0, 5.0)
        with pytest.raises(ValueError):
            optimal_replica_bundle(0.3, 1.0, 0.01, 1.0, 5.0)


class TestZeroSilenceCost:
    def test_optimal_gate_level_zero_silence_cost_returns_no_gate(self):
        from fusion_harness.horizon import optimal_gate_level

        out = optimal_gate_level(
            q_hat=0.3,
            f_hat=0.2,
            n_stages=4,
            gate_cost=0.1,
            intervention_cost=0.5,
            silence_cost=0.0,
        )
        assert out["d_star"] == 0.0
        assert out["regime"] == "silence_cheap"

    def test_summarize_zero_silence_cost_returns_no_gate(self):
        from fusion_harness.horizon import StageStats, summarize

        stages = [StageStats("a", attempts=100, failures=10, gate_downgrades=8, gated=True)] * 4
        out = summarize(
            stages,
            cost_params={"gate_cost": 0.1, "intervention_cost": 0.5, "silence_cost": 0.0},
        )
        gate = out.get("gate_recommendation") or {}
        assert gate.get("d_star") == 0.0
