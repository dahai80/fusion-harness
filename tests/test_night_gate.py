from __future__ import annotations

import json

import pytest

from fusion_harness.evolution_memory import EvolutionMemory, EvolutionRecord
from fusion_harness.night_gate import (
    DEFAULT_INCUMBENT,
    GateManifest,
    NightGate,
    NightGateError,
)

pytestmark = pytest.mark.timeout(30)

SUITE = {
    "decision": ["d1", "d2", "d3", "d4", "d5"],
    "tool_call": ["t1", "t2", "t3", "t4", "t5"],
}
PROFILES = ("lite", "medium", "heavy")


def _record(task_class, profile, epoch, pass_rate, cost, verdict="keep"):
    return EvolutionRecord(
        component="night_gate",
        rationale="suite run",
        predicted_outcomes=["stable pass"],
        observed_outcomes=["pass %s" % pass_rate],
        verdict=verdict,
        eval_context={
            "night_suite": True,
            "task_class": task_class,
            "profile": profile,
            "epoch": epoch,
            "metrics": {
                "pass_rate": pass_rate,
                "cost_per_task": cost,
                "profile": profile,
            },
        },
    )


def _seed(memory, rows):
    for row in rows:
        memory.append(_record(*row))


class TestManifest:
    def test_roundtrip_and_defaults(self, tmp_path):
        m = GateManifest(suite=SUITE)
        assert m.epoch == 0
        assert m.incumbents == {}
        data = json.loads(json.dumps(m.to_dict()))
        m2 = GateManifest.from_dict(data)
        assert m2.suite == SUITE and m2.epoch == 0

    def test_from_dict_rejects_bad_suite(self):
        with pytest.raises(NightGateError):
            GateManifest.from_dict({"epoch": 0, "suite": {"decision": []}})

    def test_load_or_create_freezes_suite(self, tmp_path):
        gate = NightGate(str(tmp_path / "manifest.json"), EvolutionMemory())
        gate.load_or_create(SUITE)
        gate2 = NightGate(str(tmp_path / "manifest.json"), EvolutionMemory())
        m = gate2.load_or_create(SUITE)
        assert m.epoch == 0
        assert m.suite == SUITE

    def test_suite_edit_resets_epoch(self, tmp_path):
        path = str(tmp_path / "manifest.json")
        gate = NightGate(path, EvolutionMemory())
        gate.load_or_create(SUITE)
        gate.start_epoch()
        gate.start_epoch()
        edited = {
            "decision": ["d1", "d2", "d3", "d4", "d6"],
            "tool_call": SUITE["tool_call"],
        }
        m = gate.load_or_create(edited)
        assert m.epoch == 0
        assert m.suite == edited

    def test_start_epoch_increments_and_persists(self, tmp_path):
        path = str(tmp_path / "manifest.json")
        gate = NightGate(path, EvolutionMemory())
        gate.load_or_create(SUITE)
        gate.start_epoch()
        gate2 = NightGate(path, EvolutionMemory())
        assert gate2.load_or_create(SUITE).epoch == 1


class TestEvaluate:
    def _gate(self, tmp_path, memory):
        gate = NightGate(str(tmp_path / "m.json"), memory)
        gate.load_or_create(SUITE)
        return gate

    def test_insufficient_samples_holds(self, tmp_path):
        memory = EvolutionMemory()
        gate = self._gate(tmp_path, memory)
        for epoch in (1, 2, 3):
            _seed(memory, [("decision", "lite", epoch, 0.9, 100.0)])  # 1 run only
        decisions = gate.evaluate()
        by_class = {d.task_class: d for d in decisions}
        assert by_class["decision"].action == "hold"
        assert "insufficient incumbent epochs" in by_class["decision"].reason
        assert "need 3" in by_class["decision"].reason

    def test_promotion_after_dominant_window(self, tmp_path):
        memory = EvolutionMemory()
        gate = self._gate(tmp_path, memory)
        for epoch in (1, 2, 3):
            for profile, rate, cost in (
                ("lite", 0.95, 50.0),
                ("medium", 0.90, 100.0),
                ("heavy", 0.90, 200.0),
            ):
                for _ in range(5):
                    memory.append(_record("decision", profile, epoch, rate, cost))
        decisions = gate.evaluate()
        by_class = {d.task_class: d for d in decisions}
        d = by_class["decision"]
        assert d.action == "promote"
        assert d.candidate == "lite"
        assert d.incumbent in PROFILES

    def test_hold_when_pass_within_noise_and_cost_similar(self, tmp_path):
        memory = EvolutionMemory()
        gate = self._gate(tmp_path, memory)
        for epoch in (1, 2, 3):
            for profile, rate, cost in (
                ("lite", 0.900, 100.0),
                ("medium", 0.905, 102.0),
                ("heavy", 0.90, 300.0),
            ):
                for _ in range(5):
                    memory.append(_record("decision", profile, epoch, rate, cost))
        by_class = {d.task_class: d for d in gate.evaluate()}
        assert by_class["decision"].action == "hold"

    def test_rollback_guard_on_regression(self, tmp_path):
        memory = EvolutionMemory()
        gate = self._gate(tmp_path, memory)
        gate.load_or_create(SUITE)
        gate.manifest.incumbents["decision"] = "medium"
        gate.manifest.previous["decision"] = "heavy"
        # medium healthy at epochs 1-3, regresses hard at 4-5
        for epoch in (1, 2, 3):
            for profile, rate, cost in (
                ("lite", 0.80, 50.0),
                ("medium", 0.95, 100.0),
                ("heavy", 0.96, 200.0),
            ):
                for _ in range(5):
                    memory.append(_record("decision", profile, epoch, rate, cost))
        for epoch in (4, 5):
            for profile, rate, cost in (
                ("lite", 0.80, 50.0),
                ("medium", 0.70, 100.0),
                ("heavy", 0.96, 200.0),
            ):
                for _ in range(5):
                    memory.append(_record("decision", profile, epoch, rate, cost))
        by_class = {d.task_class: d for d in gate.evaluate()}
        d = by_class["decision"]
        assert d.action == "rollback"
        assert d.revert_to == "heavy"

    def test_rollback_records_excluded(self, tmp_path):
        memory = EvolutionMemory()
        gate = self._gate(tmp_path, memory)
        for epoch in (1, 2, 3):
            for profile, rate, cost in (
                ("lite", 0.95, 50.0),
                ("medium", 0.90, 100.0),
                ("heavy", 0.90, 200.0),
            ):
                for _ in range(5):
                    memory.append(_record("decision", profile, epoch, rate, cost))
        # a rollback-annotated bad run must not poison the means
        for _ in range(5):
            memory.append(
                _record("decision", "lite", 3, 0.10, 50.0, verdict="rollback")
            )
        by_class = {d.task_class: d for d in gate.evaluate()}
        assert by_class["decision"].action == "promote"
        assert by_class["decision"].candidate == "lite"

    def test_apply_promotion_updates_manifest_and_records(self, tmp_path):
        memory = EvolutionMemory()
        gate = self._gate(tmp_path, memory)
        for epoch in (1, 2, 3):
            for profile, rate, cost in (
                ("lite", 0.95, 50.0),
                ("medium", 0.90, 100.0),
                ("heavy", 0.90, 200.0),
            ):
                for _ in range(5):
                    memory.append(_record("decision", profile, epoch, rate, cost))
        decisions = gate.evaluate()
        gate.apply(decisions)
        assert gate.manifest.incumbents["decision"] == "lite"
        assert gate.manifest.previous["decision"] == DEFAULT_INCUMBENT
        evidence = memory.query(component="night_gate")
        assert any("promote" in r.rationale for r in evidence)
        # re-apply is idempotent: incumbent already lite, no flip-flop
        gate.apply(gate.evaluate())
        assert gate.manifest.incumbents["decision"] == "lite"
