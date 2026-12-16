"""Annealed edit budget for prompt evolution (P5, deferred from the
fusion-proposals arc). Early rounds allow large prompt mutations; later
rounds anneal toward small, surgical edits. The budget is a per-round
edit-distance cap between the incumbent and the candidate, enforced by a
proposer wrapper that refuses (and optionally truncates) over-budget
proposals. The gate itself is unchanged — this is a proposer-side
constraint, not an acceptance-side one.

Annealing schedule: linear decay from max_edit_distance (round 1) to
min_edit_distance (final round). A candidate whose edit distance to the
incumbent exceeds the round's budget is rejected by the wrapper (the
proposer must re-propose within budget)."""

import difflib
import logging
from typing import Any, Callable, Dict, List, Optional

logger = logging.getLogger(__name__)


def edit_distance(a: str, b: str) -> int:
    """Character-level edit distance (Levenshtein) between two prompts.
    Used as the mutation-size metric for the annealed budget."""
    sm = difflib.SequenceMatcher(None, a, b)
    # SequenceMatcher.ratio() is 1 - (distance / max_len); we want the
    # raw count of insert/delete/replace operations.
    return sum(max(i2 - i1, j2 - j1) for tag, i1, i2, j1, j2 in sm.get_opcodes() if tag != "equal")


class AnnealedProposer:
    """Wraps a proposer callable with a per-round edit-distance budget.
    The wrapper tracks the current round (set by the caller via
    set_round) and refuses candidates whose edit distance to the
    incumbent exceeds the annealed budget for that round."""

    def __init__(
        self,
        proposer: Callable[[str, List[str], str], Dict[str, Any]],
        max_edit_distance: int = 2000,
        min_edit_distance: int = 200,
        total_rounds: int = 10,
    ):
        self._proposer = proposer
        self.max_edit_distance = max_edit_distance
        self.min_edit_distance = min_edit_distance
        self.total_rounds = max(1, total_rounds)
        self._current_round = 0

    def set_round(self, r: int) -> None:
        self._current_round = r

    def budget_for_round(self, r: Optional[int] = None) -> int:
        """Linear decay: max at round 0, min at total_rounds-1."""
        if r is None:
            r = self._current_round
        if self.total_rounds <= 1:
            return self.min_edit_distance
        frac = min(1.0, r / (self.total_rounds - 1))
        return int(
            self.max_edit_distance - frac * (self.max_edit_distance - self.min_edit_distance)
        )

    def __call__(self, incumbent: str, failures: List[str], lessons: str) -> Dict[str, Any]:
        proposal = self._proposer(incumbent, failures, lessons)
        candidate = proposal.get("prompt") or incumbent
        dist = edit_distance(incumbent, candidate)
        budget = self.budget_for_round()
        if dist > budget:
            logger.warning(
                "annealed-proposer: candidate edit distance %d exceeds round %d budget %d — refusing",
                dist,
                self._current_round,
                budget,
            )
            return {
                "prompt": incumbent,
                "rationale": f"annealed-budget: refused (edit distance {dist} > budget {budget})",
                "predicted_outcomes": ["no change"],
                "annealed_refusal": True,
                "edit_distance": dist,
                "budget": budget,
            }
        if proposal.get("prompt") is None:
            proposal["prompt"] = incumbent
        return proposal
