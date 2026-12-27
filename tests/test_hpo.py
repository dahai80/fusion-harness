"""Self-HPO moving search set + re-search gate (no-RL adoption).

Self-HPO's operational rule (harness-policy co-optimization, arXiv
2509.xxxxx lineage in the research report): re-search harness
configuration after every policy change, against a MOVING search set —
the failing-case library, not a frozen fixture list. Two deterministic
pieces:

- FailingCaseLibrary: recurrence-tracked failing-case keys, ranked by
  (recurrence, recency), with age-based pruning. Feeds evolve_prompt's
  `fixtures` parameter; the set moves as failures are fixed and new
  ones arrive.
- ReSearchGate: fingerprint bookkeeping — a policy change marks the
  last accepted search stale; is_stale() is the deterministic trigger
  for re-running the search loop.

Runner: pytest tests/test_hpo.py
"""

from __future__ import annotations

import pytest

from fusion_harness.hpo import FailingCaseLibrary, ReSearchGate


class FakeClock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t

    def advance(self, seconds: float) -> None:
        self.t += seconds


class TestFailingCaseLibrary:
    def test_recurrence_accumulates(self):
        lib = FailingCaseLibrary()
        lib.update(["task-a", "task-b", "task-a"])
        assert lib.recurrence("task-a") == 2
        assert lib.recurrence("task-b") == 1

    def test_refresh_ranks_by_recurrence_then_recency(
        self,
    ):
        clock = FakeClock()
        lib = FailingCaseLibrary(clock=clock)
        lib.update(["rare"])
        clock.advance(10)
        lib.update(["common", "common"])
        clock.advance(10)
        lib.update(["fresh-fail"])
        ranked = [key for key, _ in lib.refresh(limit=10)]
        assert ranked == ["common", "fresh-fail", "rare"]

    def test_refresh_caps_size(self):
        lib = FailingCaseLibrary()
        lib.update([f"t{i}" for i in range(10)])
        assert len(lib.refresh(limit=3)) == 3

    def test_age_prune_drops_stale_cases(self):
        clock = FakeClock()
        lib = FailingCaseLibrary(clock=clock)
        lib.update(["old"])
        clock.advance(500)
        lib.update(["new"])
        lib.prune(max_age_s=100)
        assert lib.recurrence("old") == 0
        assert lib.recurrence("new") == 1

    def test_fixed_case_can_be_cleared(self):
        lib = FailingCaseLibrary()
        lib.update(["fixed-task", "fixed-task"])
        lib.clear("fixed-task")
        assert lib.recurrence("fixed-task") == 0

    def test_persistence_roundtrip(self, tmp_path):
        path = str(tmp_path / "fails.json")
        lib = FailingCaseLibrary(path)
        lib.update(["task-a", "task-a"])
        reopened = FailingCaseLibrary(path)
        assert reopened.recurrence("task-a") == 2

    def test_corrupt_lines_skipped(self, tmp_path):
        path = tmp_path / "fails.json"
        path.write_text(
            '{"schema_version": 1, "key": "ok", "recurrence": 3, "last_seen": 5.0}\njunk\n',
            encoding="utf-8",
        )
        lib = FailingCaseLibrary(str(path))
        assert lib.recurrence("ok") == 3


class TestReSearchGate:
    def test_stale_after_policy_change(self):
        gate = ReSearchGate()
        gate.mark_searched("fp-1")
        assert gate.is_stale("fp-1") is False
        gate.mark_policy_change("fp-2")
        assert gate.is_stale("fp-1") is True
        assert gate.is_stale("fp-2") is True

    def test_fresh_after_research(self):
        gate = ReSearchGate()
        gate.mark_policy_change("fp-2")
        gate.mark_searched("fp-2")
        assert gate.is_stale("fp-2") is False

    def test_never_searched_is_stale(self):
        assert ReSearchGate().is_stale("anything") is True

    def test_persistence_roundtrip(self, tmp_path):
        path = str(tmp_path / "research.json")
        gate = ReSearchGate(path)
        gate.mark_searched("fp-1")
        gate.mark_policy_change("fp-2")
        reopened = ReSearchGate(path)
        assert reopened.is_stale("fp-1") is True
        assert reopened.last_searched_fingerprint() == "fp-1"

    def test_empty_fingerprint_rejected(self):
        gate = ReSearchGate()
        with pytest.raises(ValueError):
            gate.mark_searched("  ")
