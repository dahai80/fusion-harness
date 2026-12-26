"""Pareto frontier + profile routing over evolution records (C-2, HarnessPro).

Maximize pass_rate, minimize cost_per_task. Deterministic tie-breaks.
Router is a pure hint (consumer resolves), mirroring tier_policy.py.
"""

import pytest

from fusion_harness import EvolutionMemory, EvolutionRecord
from fusion_harness.pareto_frontier import ParetoPoint, pareto_front, select_profile


def _pt(rid, pr, cost, profile="medium"):
    return ParetoPoint(record_id=rid, pass_rate=pr, cost_per_task=cost, profile=profile)


class TestParetoFront:
    def test_dominated_point_dropped(self):
        pts = [_pt("a", 0.9, 10), _pt("b", 0.5, 20)]
        front = pareto_front(pts)
        assert [p.record_id for p in front] == ["a"]

    def test_tradeoff_keeps_both(self):
        pts = [_pt("lite", 0.8, 5), _pt("heavy", 0.95, 20)]
        front = pareto_front(pts)
        assert sorted(p.record_id for p in front) == ["heavy", "lite"]

    def test_equal_pass_rate_lower_cost_wins(self):
        pts = [_pt("a", 0.9, 10), _pt("b", 0.9, 4)]
        front = pareto_front(pts)
        assert [p.record_id for p in front] == ["b"]

    def test_identical_points_tie_break_by_record_id(self):
        pts = [_pt("b", 0.9, 10), _pt("a", 0.9, 10)]
        front = pareto_front(pts)
        assert len(front) == 1 and front[0].record_id == "a"

    def test_empty_input(self):
        assert pareto_front([]) == []

    def test_front_is_deterministic_across_input_order(self):
        a = [_pt("x", 0.8, 5), _pt("y", 0.95, 20), _pt("z", 0.5, 20)]
        b = [_pt("z", 0.5, 20), _pt("y", 0.95, 20), _pt("x", 0.8, 5)]
        assert pareto_front(a) == pareto_front(b)

    def test_rejects_nan_and_out_of_range(self):
        with pytest.raises(ValueError):
            pareto_front([_pt("a", float("nan"), 10)])
        with pytest.raises(ValueError):
            pareto_front([_pt("a", 1.5, 10)])
        with pytest.raises(ValueError):
            pareto_front([_pt("a", 0.9, -1)])


class TestSelectProfile:
    def test_high_stakes_routes_to_max_pass_rate(self):
        front = [_pt("lite", 0.8, 5, "lite"), _pt("heavy", 0.95, 20, "heavy")]
        assert select_profile(front, "verification") == "heavy"

    def test_batch_routes_to_max_cost_efficiency(self):
        front = [_pt("lite", 0.8, 5, "lite"), _pt("heavy", 0.95, 20, "heavy")]
        assert select_profile(front, "tool_call") == "lite"

    def test_unknown_class_fails_open_medium(self):
        front = [_pt("lite", 0.8, 5, "lite")]
        assert select_profile(front, "mystery") == "medium"

    def test_empty_front_fails_open_medium(self):
        assert select_profile([], "verification") == "medium"

    def test_single_point_routed_for_both_classes(self):
        front = [_pt("only", 0.9, 7, "heavy")]
        assert select_profile(front, "verification") == "heavy"
        assert select_profile(front, "tool_call") == "heavy"


class TestEvolutionMemoryFrontier:
    def _rec(self, rid, pass_rate, cost, profile, verdict="keep"):
        return EvolutionRecord(
            component="funnels",
            rationale="r-%s" % rid,
            predicted_outcomes=["p"],
            observed_outcomes=["o"],
            verdict=verdict,
            eval_context={
                "metrics": {
                    "pass_rate": pass_rate,
                    "cost_per_task": cost,
                    "profile": profile,
                }
            },
            change_id=rid,
        )

    def test_keep_and_inconclusive_contribute_rollback_does_not(self):
        mem = EvolutionMemory()
        mem.append(self._rec("k1", 0.9, 10, "medium", verdict="keep"))
        mem.append(self._rec("i1", 0.7, 3, "lite", verdict="inconclusive"))
        mem.append(self._rec("rb", 0.95, 30, "heavy", verdict="rollback"))
        pts = mem.frontier_points()
        assert sorted(p.record_id for p in pts) == ["i1", "k1"]

    def test_records_without_metrics_skipped_loudly(self, caplog):
        mem = EvolutionMemory()
        mem.append(
            EvolutionRecord(
                component="funnels",
                rationale="no metrics",
                predicted_outcomes=["p"],
                observed_outcomes=["o"],
                verdict="keep",
                change_id="nom",
            )
        )
        with caplog.at_level("WARNING"):
            pts = mem.frontier_points()
        assert pts == []
        assert any("nom" in r.message for r in caplog.records)

    def test_frontier_end_to_end(self):
        mem = EvolutionMemory()
        mem.append(self._rec("rb", 0.95, 30, "heavy", verdict="rollback"))
        mem.append(self._rec("lite", 0.8, 5, "lite"))
        mem.append(self._rec("heavy", 0.95, 20, "heavy"))
        front = mem.frontier()
        assert sorted(p.profile for p in front) == ["heavy", "lite"]
        assert select_profile(front, "verification") == "heavy"
