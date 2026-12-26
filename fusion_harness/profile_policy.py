"""Harness profile variants: lite / medium / heavy (C-2 step 2, HarnessPro).

A profile is named stdlib config data mapping onto real harness
primitives only:

- ``read_only`` restricts a ToolFunnel to its readonly tool set
  (ToolFunnel(readonly_tools=...)).
- ``total_token_budget`` feeds TaskBudgetLedger.balance_max_compute_tokens
  (None = no ledger cap).

Budget constants are starting defaults pending night-loop measurement
(the Pareto frontier from pareto_frontier.py is the mechanism that
replaces them with measured values). Routing here is the static
fallback used when no frontier data exists; recommend_profile mirrors
recommend_tier's fail-open shape (issue #142 ruling: hint only, the
consumer resolves). Zero model calls.
"""

import logging
from dataclasses import dataclass
from typing import Any, Dict, Optional

logger = logging.getLogger(__name__)

# Starting defaults; the night loop's measured Pareto frontier supersedes
# these once profile-level cost data exists.
_LITE_BUDGET_TOKENS = 50_000
_MEDIUM_BUDGET_TOKENS = 200_000


class UnknownProfileError(ValueError):
    pass


@dataclass(frozen=True)
class HarnessProfile:
    name: str
    read_only: bool
    total_token_budget: Optional[int]

    def to_dict(self) -> Dict[str, Any]:
        return {
            "name": self.name,
            "read_only": self.read_only,
            "total_token_budget": self.total_token_budget,
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "HarnessProfile":
        try:
            profile = cls(
                name=str(data["name"]),
                read_only=bool(data["read_only"]),
                total_token_budget=data["total_token_budget"],
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise UnknownProfileError("malformed profile data: %s" % exc) from exc
        if profile.name not in HARNESS_PROFILES or profile != HARNESS_PROFILES[profile.name]:
            raise UnknownProfileError("unknown or altered profile: %r" % profile.name)
        return profile


HARNESS_PROFILES: Dict[str, HarnessProfile] = {
    "lite": HarnessProfile(
        name="lite",
        read_only=True,
        total_token_budget=_LITE_BUDGET_TOKENS,
    ),
    "medium": HarnessProfile(
        name="medium",
        read_only=False,
        total_token_budget=_MEDIUM_BUDGET_TOKENS,
    ),
    "heavy": HarnessProfile(
        name="heavy",
        read_only=False,
        total_token_budget=None,
    ),
}

# Same step-kind axes as tier_policy (issue #142): strong-tier steps are
# high-stakes and get the heavy profile; cheap-tier steps get lite.
_PROFILE_BY_TASK_CLASS = {
    "verification": "heavy",
    "decision": "heavy",
    "synthesis": "heavy",
    "tool_call": "lite",
    "planning": "lite",
    "member_execution": "lite",
}


def get_profile(name: str) -> HarnessProfile:
    profile = HARNESS_PROFILES.get(name)
    if profile is None:
        raise UnknownProfileError(
            "unknown profile %r (known: %s)" % (name, ", ".join(sorted(HARNESS_PROFILES)))
        )
    return profile


def recommend_profile(task_class: str) -> str:
    """Static routing fallback (no frontier data available); "" -shaped
    fail-open is replaced by the explicit medium default per select_profile's
    contract — unknown classes never guess."""
    return _PROFILE_BY_TASK_CLASS.get(task_class, "medium")


__all__ = [
    "HARNESS_PROFILES",
    "HarnessProfile",
    "UnknownProfileError",
    "get_profile",
    "recommend_profile",
]
