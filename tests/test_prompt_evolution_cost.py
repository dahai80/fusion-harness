"""Cost-rule tests for the prompt-evolution accept predicate (P1, from
RRSI's cost rule: added inference tokens per trial must be paid for by
measured mean gain, checked at accept time)."""

import pytest

from fusion_harness.prompt_evolution import evolve_prompt


def _make_loop(inc_score, cand_score, inc_tokens, cand_tokens):
    """One-round loop with deterministic scores and token counts."""

    def propose(prompt, failures, lessons):
        return {
            "prompt": prompt + "-mutated",
            "rationale": "test mutation",
            "predicted_outcomes": ["improvement"],
        }

    def score_fn(prompt, fixture):
        return cand_score if prompt.endswith("-mutated") else inc_score

    def token_fn(prompt, fixture):
        return cand_tokens if prompt.endswith("-mutated") else inc_tokens

    return propose, score_fn, token_fn


def _run(cost_ratio, token_fn, inc_score=1.0, cand_score=1.0, inc_tokens=100, cand_tokens=100):
    propose, score_fn, tok = _make_loop(inc_score, cand_score, inc_tokens, cand_tokens)
    return evolve_prompt(
        incumbent="seed",
        # 6 fixtures: one-sided sign-flip p-floor 2/64 = 0.03125 < alpha,
        # so the gate itself can keep (n=2 would floor at 0.5 and refuse
        # regardless of the cost rule).
        fixtures=[{"name": "f%d" % i} for i in range(6)],
        propose=propose,
        score_fn=score_fn,
        rounds=1,
        trials=2,
        cost_ratio=cost_ratio,
        token_fn=token_fn,
    )


def test_cost_rule_disabled_by_default_keeps_token_blowup():
    out = _run(
        None, lambda p, f: 10000 if p.endswith("-mutated") else 100, inc_score=1.0, cand_score=1.2
    )
    assert out["keeps"] == 1


def test_gain_without_token_increase_kept():
    out = _run(1.0, lambda p, f: 100, inc_score=1.0, cand_score=1.2)
    assert out["keeps"] == 1
    assert out["final_prompt"] == "seed-mutated"


def test_token_blowup_without_gain_refused():
    out = _run(
        1.0, lambda p, f: 10000 if p.endswith("-mutated") else 100, inc_score=1.0, cand_score=1.2
    )
    assert out["keeps"] == 0
    assert out["final_prompt"] == "seed"
    verdict = out["rounds"][0]
    assert verdict["verdict"] == "rollback"
    cv = verdict["cost_violation"]
    assert cv["added_tokens_per_trial"] == 9900.0
    assert cv["delta_mean"] == pytest.approx(0.2)
    assert cv["threshold"] == pytest.approx(0.2)


def test_boundary_equality_kept_above_refused():
    # added == cost_ratio * delta exactly: rule refuses strictly above
    # the paid threshold, equality keeps. Values chosen exactly
    # representable in binary floats (delta 0.25, ratio 8 -> 2.0) so
    # the equality case is exact, not tolerance-dependent.
    out = _run(
        8.0, lambda p, f: 102 if p.endswith("-mutated") else 100, inc_score=1.0, cand_score=1.25
    )
    assert out["keeps"] == 1
    out = _run(
        8.0, lambda p, f: 103 if p.endswith("-mutated") else 100, inc_score=1.0, cand_score=1.25
    )
    assert out["keeps"] == 0
    assert out["rounds"][0]["verdict"] == "rollback"


def test_token_blowup_paid_by_gain_kept():
    # delta 0.2, added 1.0 tokens, ratio 10 -> 1.0 <= 2.0: keep.
    out = _run(
        10.0, lambda p, f: 101 if p.endswith("-mutated") else 100, inc_score=1.0, cand_score=1.2
    )
    assert out["keeps"] == 1


def test_cost_ratio_without_token_fn_raises():
    with pytest.raises(ValueError, match="token_fn"):
        _run(1.0, None)


def test_negative_cost_ratio_raises():
    with pytest.raises(ValueError, match="cost_ratio"):
        _run(-1.0, lambda p, f: 100)


def test_candidate_cheaper_than_incumbent_never_refused():
    out = _run(
        1.0, lambda p, f: 50 if p.endswith("-mutated") else 100, inc_score=1.0, cand_score=1.2
    )
    assert out["keeps"] == 1
