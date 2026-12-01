"""Fixture satisfiability probe (arXiv 2610.37651 curates noisy tasks;
our tie-mass replay showed the sharper version: fixtures where NEITHER
arm can score are pure tie mass that no aggregate stat can lift — trim
corrects outlier magnitude, not tie mass). Partition fixtures BEFORE a
scoring run; flag structural zeros for exclusion (reported, not hidden).
Deterministic, zero model calls."""

from fusion_harness.satisfiability import partition_satisfiability


def _arm(low: float, high: float):
    def score(prompt, fixture):
        return high if prompt == "candidate" else low

    return score


FX_A = {"name": "fx-a"}
FX_B = {"name": "fx-b"}
FX_C = {"name": "fx-c"}


def test_structural_zero_flagged():
    def score(prompt, fixture):
        return 0.0

    satisfiable, zeros = partition_satisfiability(score, [FX_A, FX_B], trials=1)
    assert satisfiable == []
    assert [f["name"] for f in zeros] == ["fx-a", "fx-b"]


def test_healthy_fixture_passes():
    score = _arm(0.0, 1.0)
    satisfiable, zeros = partition_satisfiability(score, [FX_A], trials=1)
    assert [f["name"] for f in satisfiable] == ["fx-a"]
    assert zeros == []


def test_incumbent_only_success_is_not_structural():
    # incumbent scores, candidate does not: hard for the candidate but the
    # fixture still carries signal — keep it.
    def score(prompt, fixture):
        return 1.0 if prompt == "incumbent" else 0.0

    satisfiable, zeros = partition_satisfiability(score, [FX_A], trials=1)
    assert [f["name"] for f in satisfiable] == ["fx-a"]
    assert zeros == []


def test_intermittent_nonzero_counts_as_satisfiable():
    # probe uses max over arms/trials: any observed signal means the
    # oracle CAN score the fixture — noise, not a structural zero.
    calls = {"n": 0}

    def score(prompt, fixture):
        calls["n"] += 1
        return 0.5 if calls["n"] % 2 else 0.0

    satisfiable, zeros = partition_satisfiability(score, [FX_A], trials=2)
    assert [f["name"] for f in satisfiable] == ["fx-a"]
    assert zeros == []


def test_report_names_excluded():
    def score(prompt, fixture):
        return 0.0

    _, zeros = partition_satisfiability(score, [FX_A, FX_C], trials=1)
    assert [f["name"] for f in zeros] == ["fx-a", "fx-c"]
