"""Annealed edit budget tests (P5)."""

import pytest

from fusion_harness.annealed import AnnealedProposer, edit_distance
from fusion_harness.prompt_evolution import evolve_prompt


def test_evolve_prompt_anneals_wrapper_each_round():
    proposer = AnnealedProposer(
        lambda incumbent, feedback, lessons: {"prompt": incumbent + "x" * 50},
        max_edit_distance=100,
        min_edit_distance=10,
        total_rounds=2,
    )
    fixtures = [{"name": "f%d" % index} for index in range(6)]
    out = evolve_prompt(
        "abc",
        fixtures,
        proposer,
        lambda prompt, fixture: float(len(prompt)),
        annealed_proposer=proposer,
        rounds=2,
        trials=1,
    )
    assert [entry["annealed_budget"] for entry in out["rounds"]] == [100, 10]
    assert out["rounds"][0]["delta"] == 50.0
    assert out["final_prompt"] == "abc" + "x" * 50
    assert "annealed_refusal" not in out["rounds"][0]
    assert out["rounds"][1]["annealed_refusal"] is True
    assert out["rounds"][1]["edit_distance"] == 50
    assert out["rounds"][1]["budget"] == 10


def test_evolve_prompt_without_annealing_unchanged():
    out = evolve_prompt(
        "abc",
        [{"name": "f0"}],
        lambda incumbent, feedback, lessons: {"prompt": incumbent + "x" * 50},
        lambda prompt, fixture: float(len(prompt)),
        rounds=1,
        trials=1,
    )
    assert "annealed_budget" not in out["rounds"][0]


def test_edit_distance_identical():
    assert edit_distance("abc", "abc") == 0


def test_edit_distance_insert():
    assert edit_distance("abc", "abcd") == 1


def test_edit_distance_replace():
    assert edit_distance("abc", "abd") == 1


def test_edit_distance_delete():
    assert edit_distance("abcd", "abc") == 1


def test_budget_linear_decay():
    p = AnnealedProposer(
        lambda incumbent, feedback, lessons: {"prompt": incumbent},
        max_edit_distance=1000,
        min_edit_distance=100,
        total_rounds=10,
    )
    assert p.budget_for_round(0) == 1000
    assert p.budget_for_round(9) == 100
    assert p.budget_for_round(4) == pytest.approx(600, abs=1)


def test_proposer_within_budget():
    p = AnnealedProposer(
        lambda incumbent, feedback, lessons: {"prompt": incumbent + "x"},
        max_edit_distance=10,
        min_edit_distance=1,
        total_rounds=5,
    )
    p.set_round(0)
    out = p("abc", [], "")
    assert out["prompt"] == "abcx"
    assert "annealed_refusal" not in out


def test_proposer_over_budget_refused():
    p = AnnealedProposer(
        lambda incumbent, feedback, lessons: {"prompt": incumbent + "x" * 100},
        max_edit_distance=10,
        min_edit_distance=1,
        total_rounds=5,
    )
    p.set_round(0)
    out = p("abc", [], "")
    assert out["prompt"] == "abc"
    assert out["annealed_refusal"] is True
    assert out["edit_distance"] == 100
    assert out["budget"] == 10


def test_proposer_anneals_over_rounds():
    p = AnnealedProposer(
        lambda incumbent, feedback, lessons: {"prompt": incumbent + "x" * 50},
        max_edit_distance=100,
        min_edit_distance=10,
        total_rounds=5,
    )
    p.set_round(0)
    out = p("abc", [], "")
    assert out["prompt"] == "abc" + "x" * 50  # budget 100, dist 50, allowed
    p.set_round(4)
    out = p("abc", [], "")
    assert out["prompt"] == "abc"  # budget 10, dist 50, refused
    assert out["annealed_refusal"] is True


def test_proposer_none_candidate():
    p = AnnealedProposer(
        lambda incumbent, feedback, lessons: {"prompt": None},
        max_edit_distance=10,
        min_edit_distance=1,
        total_rounds=5,
    )
    p.set_round(0)
    out = p("abc", [], "")
    assert out["prompt"] == "abc"  # None falls back to incumbent


def test_budget_single_round():
    p = AnnealedProposer(
        lambda incumbent, feedback, lessons: {"prompt": incumbent},
        max_edit_distance=1000,
        min_edit_distance=100,
        total_rounds=1,
    )
    assert p.budget_for_round(0) == 100
