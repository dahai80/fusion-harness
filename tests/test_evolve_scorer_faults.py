"""Scorer-fault hardening for evolve_prompt: a transient scorer fault
(exception) is an infrastructure event, not a measurement of the prompt.
Recorded as a zero it is indistinguishable from a structural zero and
poisons both the paired gate and the satisfiability probe. Opt-in
scorer_retries: faulting calls are retried; fixtures whose scorer still
fails after retries are EXCLUDED and reported in invalid_fixtures, never
scored as 0. Default 0 keeps behavior unchanged (exception propagates).

Also: EvolutionRecord.eval_context carries a setup_digest (component,
prompts, fixture names, scorer identity) so records produced under
different setups are detectable and never silently pooled."""

import pytest

from fusion_harness.evolution_memory import EvolutionMemory
from fusion_harness.prompt_evolution import evolve_prompt, setup_digest


def _fixture(name):
    return {"name": name, "messages": [], "task_markers": [], "rules": []}


BASE = "base prompt"
GOOD = "base prompt plus: copy every marker verbatim"


def _proposer(_incumbent, _failures, _lessons):
    return {
        "prompt": GOOD,
        "rationale": "copy markers",
        "predicted_outcomes": ["markers survive"],
    }


def _healthy_score(prompt, fixture):
    if prompt != GOOD:
        return 0.0
    return 0.0 if fixture["name"].startswith("fx-broken") else 1.0


def test_default_zero_retries_lets_exception_propagate():
    def flaky(prompt, fixture):
        raise RuntimeError("connection reset")

    with pytest.raises(RuntimeError):
        evolve_prompt(BASE, [_fixture("fx-0")], _proposer, flaky, rounds=1, trials=1, seed=0)


def test_transient_fault_retried_and_gate_proceeds():
    calls = {"n": 0}

    def flaky(prompt, fixture):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("transient")
        return _healthy_score(prompt, fixture)

    out = evolve_prompt(
        BASE,
        [_fixture("fx-%d" % i) for i in range(8)],
        _proposer,
        flaky,
        rounds=1,
        trials=1,
        seed=0,
        scorer_retries=2,
    )
    assert out["invalid_fixtures"] == []
    assert out["keeps"] == 1


def test_persistent_fault_excludes_fixture_never_scores_zero():
    def flaky(prompt, fixture):
        if fixture["name"] == "fx-broken":
            raise RuntimeError("dead scorer shard")
        return _healthy_score(prompt, fixture)

    out = evolve_prompt(
        BASE,
        [_fixture("fx-%d" % i) for i in range(8)] + [_fixture("fx-broken")],
        _proposer,
        flaky,
        rounds=1,
        trials=1,
        seed=0,
        scorer_retries=2,
    )
    assert out["invalid_fixtures"] == ["fx-broken"]
    assert out["keeps"] == 1


def test_all_invalid_aborts_loudly_inconclusive():
    def flaky(_prompt, _fixture):
        raise RuntimeError("total outage")

    out = evolve_prompt(
        BASE,
        [_fixture("fx-%d" % i) for i in range(4)],
        _proposer,
        flaky,
        rounds=1,
        trials=1,
        seed=0,
        scorer_retries=1,
    )
    assert out["keeps"] == 0
    assert out["rounds"][-1]["verdict"] == "inconclusive"


def test_setup_digest_stable_and_sensitive():
    fxs = [_fixture("fx-%d" % i) for i in range(4)]
    d1 = setup_digest("compaction:prompt", BASE, GOOD, fxs, _healthy_score)
    d2 = setup_digest("compaction:prompt", BASE, GOOD, fxs, _healthy_score)
    d3 = setup_digest("compaction:prompt", "other incumbent", GOOD, fxs, _healthy_score)
    d4 = setup_digest("other:component", BASE, GOOD, fxs, _healthy_score)
    assert d1 == d2
    assert d1 != d3
    assert d1 != d4


def test_setup_digest_recorded_in_memory(tmp_path):
    mem = EvolutionMemory(path=str(tmp_path / "mem.jsonl"))
    evolve_prompt(
        BASE,
        [_fixture("fx-%d" % i) for i in range(8)],
        _proposer,
        _healthy_score,
        memory=mem,
        rounds=1,
        trials=1,
        seed=0,
    )
    rec = mem._records[-1]
    assert rec.eval_context.get("setup_digest")
