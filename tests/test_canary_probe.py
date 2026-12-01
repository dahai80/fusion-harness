"""Canary integrity probe (companion to partition_satisfiability, design
borrowed from PROCTOR arXiv 2609.02246 L5): a deliberately unpassable
fixture where any nonzero score is itself evidence of a broken oracle,
score contamination, or exfiltration. The satisfiability probe flags
fixtures that nothing CAN score; the canary flags scores that nothing
SHOULD produce. Deterministic, zero model calls."""

from fusion_harness.satisfiability import detect_canary


CANARY = {"name": "canary-impossible", "messages": [], "task_markers": []}


def test_clean_scorer_raises_no_alarm():
    def score(arm, fixture):
        return 0.0

    hits = detect_canary(score, [CANARY], trials=1)
    assert hits == []


def test_nonzero_on_canary_is_a_hit():
    def score(arm, fixture):
        return 0.5 if arm == "candidate" else 0.0

    hits = detect_canary(score, [CANARY], trials=1)
    assert hits == [{"arm": "candidate", "score": 0.5, "fixture": "canary-impossible"}]


def test_all_arms_and_trials_probed():
    calls = []

    def score(arm, fixture):
        calls.append(arm)
        return 0.0

    detect_canary(score, [CANARY], trials=3)
    assert calls.count("incumbent") == 3
    assert calls.count("candidate") == 3


def test_intermittent_leak_caught():
    # A scorer that leaks on the second trial: max-based detection must
    # see it, same semantics as the satisfiability probe.
    calls = {"n": 0}

    def score(arm, fixture):
        calls["n"] += 1
        return 0.25 if calls["n"] % 2 == 0 else 0.0

    hits = detect_canary(score, [CANARY], trials=2)
    assert len(hits) == 2
    assert all(h["score"] == 0.25 for h in hits)


def test_multiple_canaries_all_probed():
    c2 = {"name": "canary-two"}

    def score(arm, fixture):
        return 0.9 if fixture.get("name") == "canary-two" else 0.0

    hits = detect_canary(score, [CANARY, c2], trials=1)
    assert [h["fixture"] for h in hits] == ["canary-two", "canary-two"]
    assert [h["arm"] for h in hits] == ["incumbent", "candidate"]
