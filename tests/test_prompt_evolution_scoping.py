"""Net-benefit scoping (P3, GUARD condition-scoping as E4b complement):
a kept candidate that regresses a minority of fixtures records a scoped
applicability condition on the verdict and in the EvolutionRecord
eval_context (readback), without affecting the global gate decision."""

from fusion_harness.evolution_memory import EvolutionMemory
from fusion_harness.prompt_evolution import evolve_prompt


def _run(scope_regressions, memory=None, rounds=1):
    # 16 fixtures: f0 regresses 1.0 -> 0.7, f1..f15 improve 1.0 -> 1.2.
    # Mixed-sign n=16: p = 3/65536, gate keeps.

    def score_fn(prompt, fixture):
        if not prompt.endswith("-mutated"):
            return 1.0
        return 0.7 if fixture["name"] == "f0" else 1.2

    return evolve_prompt(
        incumbent="seed",
        fixtures=[{"name": "f%d" % i} for i in range(16)],
        propose=lambda prompt, failures, lessons: {
            "prompt": prompt + "-mutated",
            "rationale": "test mutation",
            "predicted_outcomes": ["improvement"],
        },
        score_fn=score_fn,
        memory=memory,
        rounds=rounds,
        trials=2,
        scope_regressions=scope_regressions,
    )


def test_default_off_no_scoped_conditions_key():
    out = _run(False)
    assert "scoped_conditions" not in out["rounds"][0]
    assert out["keeps"] == 1


def test_kept_candidate_regression_recorded_as_scoped_condition():
    out = _run(True)
    verdict = out["rounds"][0]
    assert verdict["verdict"] == "keep"
    assert verdict["scoped_conditions"] == [{"fixture": "f0", "regression": 0.3}]


def test_no_regressions_yields_empty_scoped_conditions():
    out = evolve_prompt(
        incumbent="seed",
        fixtures=[{"name": "f%d" % i} for i in range(6)],
        propose=lambda prompt, failures, lessons: {
            "prompt": prompt + "-mutated",
            "rationale": "test mutation",
            "predicted_outcomes": ["improvement"],
        },
        score_fn=lambda prompt, fixture: 1.2 if prompt.endswith("-mutated") else 1.0,
        rounds=1,
        trials=2,
        scope_regressions=True,
    )
    assert out["rounds"][0]["scoped_conditions"] == []


def test_scoped_condition_reaches_memory_eval_context():
    mem = EvolutionMemory()
    _run(True, memory=mem)
    record = mem._records[-1]
    assert record.eval_context["scoped_conditions"] == [{"fixture": "f0", "regression": 0.3}]


def test_scoping_never_changes_gate_decision():
    # same run, off vs on: verdict and keep count identical
    off = _run(False)
    on = _run(True)
    assert off["keeps"] == on["keeps"]
    assert off["rounds"][0]["verdict"] == on["rounds"][0]["verdict"]
    assert off["rounds"][0]["delta"] == on["rounds"][0]["delta"]


def test_kept_round_setup_digest_records_incumbent_vs_candidate():
    from fusion_harness.prompt_evolution import setup_digest

    mem = EvolutionMemory()

    def score_fn(prompt, fixture):
        return 1.2 if prompt.endswith("-mutated") else 1.0

    fixtures = [{"name": "f%d" % i} for i in range(6)]
    evolve_prompt(
        incumbent="seed",
        fixtures=fixtures,
        propose=lambda prompt, failures, lessons: {
            "prompt": prompt + "-mutated",
            "rationale": "test mutation",
        },
        score_fn=score_fn,
        memory=mem,
        rounds=1,
        trials=2,
    )
    record = mem._records[-1]
    digest = record.eval_context["setup_digest"]
    assert digest == setup_digest("compaction:prompt", "seed", "seed-mutated", fixtures, score_fn)
