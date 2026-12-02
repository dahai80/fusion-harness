"""Direct tests for selection.anchor_violations — the reusable per-fixture
non-regression check extracted from evolve_prompt so consumer loops
(agent-studio driver, cowork node) can hold the same record/start anchor
discipline without importing the whole loop."""

from fusion_harness.selection import anchor_violations

LEVELS = {"fx-a": 0.9, "fx-b": 0.5}


def test_flags_fixtures_below_reference_minus_tol():
    out = anchor_violations(LEVELS, ["fx-a", "fx-b"], [0.9, 0.4], 0.05)
    assert out == ["fx-b"]


def test_boundary_at_exactly_tol_passes():
    out = anchor_violations(LEVELS, ["fx-a", "fx-b"], [0.9, 0.45], 0.05)
    assert out == []


def test_unknown_fixture_names_skipped():
    out = anchor_violations(LEVELS, ["fx-new"], [0.0], 0.05)
    assert out == []


def test_empty_levels_never_violates():
    assert anchor_violations({}, ["fx-a"], [0.0], 0.05) == []
