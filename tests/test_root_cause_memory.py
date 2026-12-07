"""SIM-style root-cause memory (P4, from arXiv SIM): history entries
grouped by recurring failure pattern with predicted-vs-observed
outcomes; failures and rollbacks included. Deterministic stdlib
grouping — the root-cause key is verdict + failure-kind tag read off
observed_outcomes lines."""

from fusion_harness.evolution_memory import EvolutionMemory, EvolutionRecord
from fusion_harness.prompt_evolution import evolve_prompt, root_cause_key


def _record(component, verdict, observed, rationale="r", predicted=("improvement",)):
    return EvolutionRecord(
        component=component,
        rationale=rationale,
        predicted_outcomes=list(predicted),
        observed_outcomes=list(observed),
        verdict=verdict,
        eval_context={"round": 1},
        provenance="test",
    )


def test_root_cause_key_plain_lines():
    rec = _record("c", "keep", ["delta 0.200 band 0.000 p 0.031 verdict keep"])
    assert root_cause_key(rec) == "keep|plain"


def test_root_cause_key_anchor_violation():
    rec = _record(
        "c",
        "rollback",
        ["delta 0.500 band 0.000 p 0.031 verdict rollback", "anchor violations: f0"],
    )
    assert root_cause_key(rec) == "rollback|anchor-violations"


def test_root_cause_key_cost_violation():
    rec = _record(
        "c",
        "rollback",
        [
            "delta 0.200 band 0.000 p 0.031 verdict rollback",
            "cost violation: added 9900.0 > 2.0000",
        ],
    )
    assert root_cause_key(rec) == "rollback|cost-violation"


def test_group_by_root_cause_empty_component():
    mem = EvolutionMemory()
    assert mem.group_by_root_cause("missing") == []


def test_groups_count_and_sample_predicted_vs_observed():
    mem = EvolutionMemory()
    for _ in range(3):
        mem.append(
            _record(
                "c",
                "rollback",
                [
                    "delta 0.200 band 0.000 p 0.031 verdict rollback",
                    "cost violation: added 9900.0 > 2.0000",
                ],
                rationale="token-heavy mutation",
            )
        )
    mem.append(
        _record(
            "c", "keep", ["delta 0.300 band 0.000 p 0.016 verdict keep"], rationale="cheap mutation"
        )
    )
    groups = mem.group_by_root_cause("c")
    by_key = {g["key"]: g for g in groups}
    assert by_key["rollback|cost-violation"]["count"] == 3
    assert by_key["rollback|cost-violation"]["sample"]["rationale"] == "token-heavy mutation"
    assert by_key["rollback|cost-violation"]["sample"]["predicted_outcomes"] == ["improvement"]
    assert "cost violation" in by_key["rollback|cost-violation"]["sample"]["observed_outcomes"][1]
    assert by_key["keep|plain"]["count"] == 1
    # largest group first
    assert groups[0]["key"] == "rollback|cost-violation"
    # failures and rollbacks are included, never filtered out
    assert {g["key"] for g in groups} == {"rollback|cost-violation", "keep|plain"}


def test_summarize_for_grouped_renders_cause_groups():
    mem = EvolutionMemory()
    for _ in range(2):
        mem.append(
            _record(
                "c",
                "rollback",
                ["delta 0.500 band 0.000 p 0.031 verdict rollback", "anchor violations: f0"],
                rationale="minority-trading candidate",
            )
        )
    out = mem.summarize_for("c", grouped=True)
    assert "root-cause groups for c (2 records):" in out
    assert "rollback|anchor-violations x2" in out
    assert "predicted: improvement" in out
    assert "observed: delta 0.500" in out


def test_summarize_for_default_unchanged():
    mem = EvolutionMemory()
    mem.append(_record("c", "keep", ["delta 0.200 band 0.000 p 0.031 verdict keep"]))
    out = mem.summarize_for("c")
    assert "root-cause" not in out
    assert out.startswith("evolution lessons for c")


def test_cost_refusal_records_cost_violation_line_in_memory():
    mem = EvolutionMemory()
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
        cost_ratio=1.0,
        token_fn=lambda prompt, fixture: 10000 if prompt.endswith("-mutated") else 100,
        memory=mem,
    )
    assert out["keeps"] == 0
    record = mem._records[-1]
    assert any(line.startswith("cost violation:") for line in record.observed_outcomes)
    assert root_cause_key(record) == "rollback|cost-violation"
