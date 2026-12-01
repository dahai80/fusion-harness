"""Satisfiability gating inside evolve_prompt (E4b replay follow-on):
structural-zero fixtures pinned every aggregate stat regardless of stat
choice (mean p=0.0625, trimmed_mean p=0.1250) — containment/oracle
satisfiability is upstream of stat. Opt-in per-round partition: fixtures
where BOTH round prompts score ~0 across trials are excluded from the
gate and reported, never silently dropped. Default off — behavior and
result shape unchanged."""

from fusion_harness.prompt_evolution import evolve_prompt


def _fixture(name):
    return {"name": name, "messages": [], "task_markers": [], "rules": []}


BASE = "base prompt"
GOOD = "base prompt plus: copy every marker verbatim"


def _score(prompt, fixture):
    # GOOD scores 1 on every healthy fixture; zero-fixtures score 0 for
    # any prompt. Everything else 0.
    if prompt != GOOD:
        return 0.0
    return 0.0 if fixture["name"].startswith("fx-zero") else 1.0


def _proposer(_incumbent, _failures, _lessons):
    return {
        "prompt": GOOD,
        "rationale": "copy markers",
        "predicted_outcomes": ["markers survive"],
    }


def test_default_off_keeps_zero_fixture_in_gate():
    fixtures = [_fixture("fx-%d" % i) for i in range(8)]
    out = evolve_prompt(
        BASE, fixtures, _proposer, _score, rounds=1, trials=1, seed=0
    )
    assert out["excluded_fixtures"] == []


def test_structural_zero_excluded_and_reported():
    fixtures = [_fixture("fx-%d" % i) for i in range(8)] + [_fixture("fx-zero")]
    out = evolve_prompt(
        BASE,
        fixtures,
        _proposer,
        _score,
        rounds=1,
        trials=2,
        seed=0,
        satisfiability_trials=2,
    )
    assert out["excluded_fixtures"] == ["fx-zero"]
    # Gate decided on the 8 healthy fixtures: candidate wins all → keep.
    assert out["keeps"] == 1
    assert out["rounds"][-1]["verdict"] == "keep"


def test_healthy_fixtures_never_excluded():
    fixtures = [_fixture("fx-%d" % i) for i in range(8)]
    out = evolve_prompt(
        BASE,
        fixtures,
        _proposer,
        _score,
        rounds=1,
        trials=2,
        seed=0,
        satisfiability_trials=2,
    )
    assert out["excluded_fixtures"] == []
    assert out["keeps"] == 1


def test_all_excluded_aborts_loudly():
    fixtures = [_fixture("fx-zero-%d" % i) for i in range(4)]
    out = evolve_prompt(
        BASE,
        fixtures,
        _proposer,
        _score,
        rounds=1,
        trials=2,
        seed=0,
        satisfiability_trials=2,
    )
    assert sorted(out["excluded_fixtures"]) == ["fx-zero-0", "fx-zero-1", "fx-zero-2", "fx-zero-3"]
    assert out["keeps"] == 0
    assert out["rounds"][-1]["verdict"] == "inconclusive"
