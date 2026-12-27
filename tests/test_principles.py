"""Self-distilled principle library (EvolveR, arXiv 2510.16079) — no-RL adoption.

The deterministic half of EvolveR's principle-library maintenance:
per-principle dynamic score with Laplace smoothing,
s(p) = (successes + 1) / (uses + 2), periodic pruning of low scorers,
and text-normalization dedup. Principle EXTRACTION (distilling natural
language from trajectories) is a model decision and stays upstream —
this library only maintains scores for caller-supplied principle texts,
keeping the probabilistic/deterministic split of the kernel intact.

Runner: pytest tests/test_principles.py
"""

from __future__ import annotations

import pytest

from fusion_harness import PrincipleLibrary
from fusion_harness.principles import laplace_score


class TestLaplaceScore:
    def test_formula(self):
        assert laplace_score(successes=3, uses=5) == pytest.approx(4 / 7)
        assert laplace_score(successes=0, uses=0) == pytest.approx(0.5)

    def test_negative_raises(self):
        with pytest.raises(ValueError):
            laplace_score(successes=-1, uses=2)
        with pytest.raises(ValueError):
            laplace_score(successes=1, uses=-2)
        with pytest.raises(ValueError):
            laplace_score(successes=3, uses=2)


class TestRecordAndScore:
    def test_new_principle_scores_half(self):
        lib = PrincipleLibrary()
        lib.record("prefer small diffs", success=True)
        assert lib.score("prefer small diffs") == pytest.approx(2 / 3)

    def test_successes_and_failures_accumulate(self):
        lib = PrincipleLibrary()
        lib.record("prefer small diffs", success=True)
        lib.record("prefer small diffs", success=True)
        lib.record("prefer small diffs", success=False)
        assert lib.score("prefer small diffs") == pytest.approx(3 / 5)

    def test_text_normalized_dedup(self):
        lib = PrincipleLibrary()
        lib.record("  Prefer   SMALL diffs ", success=True)
        lib.record("prefer small diffs", success=True)
        assert len(lib.principles()) == 1
        assert lib.score("PREFER small diffs") == pytest.approx(3 / 4)

    def test_score_unknown_principle_is_prior(self):
        lib = PrincipleLibrary()
        assert lib.score("never seen") == pytest.approx(0.5)


class TestPrune:
    def test_low_scorer_pruned_after_min_uses(self):
        lib = PrincipleLibrary()
        for _ in range(5):
            lib.record("bad habit", success=False)
        lib.record("good habit", success=True)
        removed = lib.prune(min_uses=3, min_score=0.4)
        assert removed == 1
        assert lib.score("bad habit") == pytest.approx(0.5)  # back to prior
        assert lib.score("good habit") == pytest.approx(2 / 3)

    def test_young_principle_survives_below_min_uses(self):
        lib = PrincipleLibrary()
        lib.record("bad habit", success=False)
        assert lib.prune(min_uses=3, min_score=0.9) == 0

    def test_prune_empty_library(self):
        assert PrincipleLibrary().prune(min_uses=1, min_score=0.5) == 0


class TestTopAndPersistence:
    def test_top_orders_by_score(self):
        lib = PrincipleLibrary()
        lib.record("b", success=True)
        lib.record("a", success=True)
        lib.record("a", success=True)
        lib.record("c", success=False)
        top = lib.top(2)
        assert [name for name, _ in top] == ["a", "b"]

    def test_persistence_roundtrip(self, tmp_path):
        path = str(tmp_path / "principles.json")
        lib = PrincipleLibrary(path)
        lib.record("keep secrets out of prompts", success=True)
        lib.record("keep secrets out of prompts", success=False)
        reopened = PrincipleLibrary(path)
        assert reopened.score("keep secrets out of prompts") == pytest.approx(2 / 4)

    def test_corrupt_lines_skipped(self, tmp_path):
        path = tmp_path / "principles.json"
        path.write_text(
            '{"schema_version": 1, "name": "ok", "successes": 1, "uses": 1}\nnot json\n',
            encoding="utf-8",
        )
        lib = PrincipleLibrary(str(path))
        assert lib.score("ok") == pytest.approx(2 / 3)
