"""Tests for EvolutionMemory.latest_record — public read access to the
most recent record for a component, so one-round-per-invocation drivers
(agent-studio evolution_driver) can persist per-fixture anchor levels
across invocations and implement the record anchor (best level ever
deployed) without touching private state."""

from fusion_harness.evolution_memory import EvolutionMemory, EvolutionRecord


def _record(component, verdict="keep", levels=None):
    return EvolutionRecord(
        component=component,
        rationale="r",
        predicted_outcomes=["p"],
        observed_outcomes=["o"],
        verdict=verdict,
        eval_context={"anchor_levels": levels} if levels else {},
        provenance="test",
    )


def test_latest_record_returns_last_for_component(tmp_path):
    mem = EvolutionMemory(path=str(tmp_path / "mem.jsonl"))
    mem.append(_record("comp:a", levels={"fx-0": 0.5}))
    mem.append(_record("comp:b"))
    mem.append(_record("comp:a", levels={"fx-0": 0.9}))
    latest = mem.latest_record("comp:a")
    assert latest is not None
    assert latest.eval_context["anchor_levels"] == {"fx-0": 0.9}


def test_latest_record_none_when_unknown_component(tmp_path):
    mem = EvolutionMemory(path=str(tmp_path / "mem.jsonl"))
    mem.append(_record("comp:a"))
    assert mem.latest_record("comp:missing") is None


def test_latest_record_survives_reload(tmp_path):
    path = str(tmp_path / "mem.jsonl")
    mem = EvolutionMemory(path=path)
    mem.append(_record("comp:a", levels={"fx-0": 1.0}))
    reloaded = EvolutionMemory(path=path)
    latest = reloaded.latest_record("comp:a")
    assert latest is not None
    assert latest.eval_context["anchor_levels"] == {"fx-0": 1.0}


def test_latest_record_in_memory_only(tmp_path):
    mem = EvolutionMemory()
    mem.append(_record("comp:a"))
    assert mem.latest_record("comp:a") is not None
