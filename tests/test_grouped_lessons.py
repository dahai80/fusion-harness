"""Grouped-lessons wire (P4 follow-up): evolve_prompt must be able to
feed the SIM-style root-cause digest (summarize_for(grouped=True)) to
the proposer — without it the grouping exists but its main consumer
never reads it. Default False keeps the raw digest (behavior
unchanged)."""

from fusion_harness.evolution_memory import EvolutionMemory, EvolutionRecord
from fusion_harness.prompt_evolution import evolve_prompt


def _seed_memory(mem):
    for _ in range(2):
        mem.append(
            EvolutionRecord(
                component="bench:grouped",
                rationale="minority-trading candidate",
                predicted_outcomes=["improvement"],
                observed_outcomes=[
                    "delta 0.500 band 0.000 p 0.031 verdict rollback",
                    "anchor violations: f0",
                ],
                verdict="rollback",
                eval_context={"round": 1},
                provenance="test",
            )
        )


def test_grouped_lessons_reach_proposer():
    mem = EvolutionMemory()
    _seed_memory(mem)
    captured = []

    def propose(prompt, failures, lessons):
        captured.append(lessons)
        return {
            "prompt": prompt,
            "rationale": "noop",
            "predicted_outcomes": ["same"],
        }

    evolve_prompt(
        incumbent="seed",
        fixtures=[{"name": "f%d" % i} for i in range(6)],
        propose=propose,
        score_fn=lambda prompt, fixture: 1.0,
        memory=mem,
        component="bench:grouped",
        rounds=1,
        trials=1,
        grouped_lessons=True,
    )
    assert "root-cause groups for bench:grouped" in captured[0]
    assert "rollback|anchor-violations x2" in captured[0]


def test_default_raw_lessons_unchanged():
    mem = EvolutionMemory()
    _seed_memory(mem)
    captured = []

    def propose(prompt, failures, lessons):
        captured.append(lessons)
        return {
            "prompt": prompt,
            "rationale": "noop",
            "predicted_outcomes": ["same"],
        }

    evolve_prompt(
        incumbent="seed",
        fixtures=[{"name": "f%d" % i} for i in range(6)],
        propose=propose,
        score_fn=lambda prompt, fixture: 1.0,
        memory=mem,
        component="bench:grouped",
        rounds=1,
        trials=1,
    )
    assert captured[0].startswith("evolution lessons for bench:grouped")
    assert "root-cause" not in captured[0]
