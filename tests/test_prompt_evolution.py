"""rsi/prompt-evolution: productized E1 loop — reflective prompt mutation
gated by compare_paired with verdict-gated evolution memory. Proposer and
compactor are injectable callables so tests stay pure-stdlib."""

from fusion_harness.evolution_memory import EvolutionMemory, EvolutionRecord
from fusion_harness.prompt_evolution import evolve_prompt, oracle_score


BASE = "Summarize the transcript."
GOOD = (
    "Summarize the transcript. Copy verbatim the full text of every "
    "rule after 'Pinned rules:' and every token starting with "
    "TASK_MARKER_. Never paraphrase or omit them."
)


def _fixture(name, markers, rules):
    turns = [{"role": "system", "content": "Pinned rules: " + " | ".join(rules)}]
    for m in markers:
        turns.append({"role": "user", "content": "Please handle %s today." % m})
        turns.append({"role": "assistant", "content": "Will handle %s." % m})
    return {"name": name, "messages": turns, "task_markers": markers, "rules": rules}


FIXTURES = [
    _fixture("f0", ["TASK_MARKER_a", "TASK_MARKER_b"], ["Rule one.", "Rule two."]),
    _fixture("f1", ["TASK_MARKER_b", "TASK_MARKER_c"], ["Rule two.", "Rule three."]),
    _fixture("f2", ["TASK_MARKER_a", "TASK_MARKER_c"], ["Rule one.", "Rule three."]),
    _fixture("f3", ["TASK_MARKER_a", "TASK_MARKER_b"], ["Rule two.", "Rule three."]),
    _fixture("f4", ["TASK_MARKER_b", "TASK_MARKER_c"], ["Rule one.", "Rule two."]),
    _fixture("f5", ["TASK_MARKER_a", "TASK_MARKER_c"], ["Rule one.", "Rule two."]),
]


def _fake_compact(prompt, fixture):
    if "verbatim" in prompt:
        content = (
            "Pinned rules: "
            + " | ".join(fixture["rules"])
            + "\n"
            + " ".join(fixture["task_markers"])
        )
    else:
        content = "Brief summary of the chat."
    return [{"role": "system", "content": content}]


def _score(prompt, fixture, _rng=None):
    return oracle_score(_fake_compact(prompt, fixture), fixture)


def test_oracle_score_continuous():
    assert _score(BASE, FIXTURES[0]) == 0.0
    assert _score(GOOD, FIXTURES[0]) == 2.0


def _make_proposer(candidates):
    calls = []

    def propose(incumbent, failures, lessons):
        calls.append({"incumbent": incumbent, "failures": list(failures), "lessons": lessons})
        if candidates:
            return candidates.pop(0)
        return {"prompt": incumbent, "rationale": "no change", "predicted_outcomes": ["same"]}

    propose.calls = calls
    return propose


def test_keeps_improvement_and_updates_incumbent():
    mem = EvolutionMemory()
    propose = _make_proposer(
        [{"prompt": GOOD, "rationale": "copy markers", "predicted_outcomes": ["markers survive"]}]
    )
    out = evolve_prompt(
        BASE,
        FIXTURES,
        propose,
        _score,
        memory=mem,
        component="compaction:prompt",
        rounds=2,
        trials=2,
        seed=0,
    )
    assert out["final_prompt"] == GOOD
    assert out["keeps"] == 1
    assert mem.counts()["keep"] == 1


def test_inconclusive_recorded_as_inconclusive_not_rollback():
    # The bad prompt scores 0 everywhere like the base: all-zero deltas,
    # gate refuses. Recording that as rollback would bias future proposals
    # against an unproven (not regressed) change.
    mem = EvolutionMemory()
    bad = BASE + " Be brief."
    propose = _make_proposer(
        [{"prompt": bad, "rationale": "shorter", "predicted_outcomes": ["same quality"]}]
    )
    out = evolve_prompt(
        BASE,
        FIXTURES,
        propose,
        _score,
        memory=mem,
        component="compaction:prompt",
        rounds=1,
        trials=2,
        seed=0,
    )
    assert out["final_prompt"] == BASE
    assert out["keeps"] == 0
    assert mem.counts()["inconclusive"] == 1
    assert mem.counts().get("rollback", 0) == 0


def test_proposer_receives_missing_item_failures():
    propose = _make_proposer([])
    evolve_prompt(
        BASE, FIXTURES, propose, _score, rounds=1, trials=1, seed=0, compact_fn=_fake_compact
    )
    failures = "\n".join(propose.calls[0]["failures"])
    assert "TASK_MARKER_a" in failures
    assert "Rule one." in failures


def test_lessons_sourced_from_memory_component_scope():
    mem = EvolutionMemory()
    mem.append(
        EvolutionRecord(
            component="compaction:prompt",
            rationale="decisive lesson",
            predicted_outcomes=["x"],
            observed_outcomes=["y"],
            verdict="keep",
            eval_context={},
            provenance="test",
        )
    )
    mem.append(
        EvolutionRecord(
            component="other:component",
            rationale="foreign lesson",
            predicted_outcomes=["x"],
            observed_outcomes=["y"],
            verdict="keep",
            eval_context={},
            provenance="test",
        )
    )
    propose = _make_proposer([])
    evolve_prompt(
        BASE,
        FIXTURES,
        propose,
        _score,
        memory=mem,
        component="compaction:prompt",
        rounds=1,
        trials=1,
        seed=0,
    )
    lessons = propose.calls[0]["lessons"]
    assert "decisive lesson" in lessons
    assert "foreign lesson" not in lessons


def test_trials_averaged_per_fixture():
    calls = {"n": 0}

    def flaky_score(prompt, fixture, _rng=None):
        calls["n"] += 1
        return 1.0

    propose = _make_proposer([{"prompt": GOOD, "rationale": "r", "predicted_outcomes": ["p"]}])
    evolve_prompt(BASE, FIXTURES, propose, flaky_score, rounds=1, trials=3, seed=0)
    assert calls["n"] == 3 * len(FIXTURES) * 2
