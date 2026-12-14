"""Client contract for fusion-gateway deterministic tier routing (issue #297).

Companion to fusion-gateway#820-#823: the gateway honors request headers
that let the harness drive deterministic tier routing. This module is the
single place that builds and consumes them — agent loops call
build_headers() before each inference iteration and observe_receipt() /
react_to_budget_warn() on the way out. Retry with backoff stays
harness-side (the gateway does not retry); security/permission denials
never enter the escalation channel — escalation raises capability and a
guard denial must not be laundered into a stronger model.

Zero model calls, pure stdlib.
"""

import json
import logging
from dataclasses import dataclass
from typing import Any, Dict, Optional

logger = logging.getLogger(__name__)

HEADER_TASK_CONTEXT = "X-Fusion-Task-Context"
HEADER_ESCALATION = "X-Fusion-Escalation"
HEADER_DEADLINE = "X-Fusion-Deadline"
HEADER_TIER = "X-Fusion-Tier"
HEADER_ROUTE_RECEIPT = "X-Fusion-Route-Receipt"
HEADER_BUDGET_STATE = "X-Fusion-Budget-State"

TIER_HINTS = ("auto", "local_preferred", "advisor", "cloud_required")

BUDGET_WARN_VALUE = "warn"

NON_ESCALATABLE_MARKERS = ("permission", "guard", "policy")

DEFAULT_WINDOW_FACTOR = 0.5


class RoutingContractError(Exception):
    pass


@dataclass
class TierRoutingState:
    """Per-loop escalation state (issue #297).

    consecutive_failures counts retryable failures only — format/contract
    violations, repeated logic failures, transport errors. Permission and
    guard denials are non-escalatable: they block the escalation channel
    instead of counting, so a denied call can never be retried through a
    stronger model. record_success() resets the counter (reset-on-success
    semantics the gateway's threshold logic depends on)."""

    attempt_idx: int = 0
    consecutive_failures: int = 0
    last_error_code: str = ""
    escalation_blocked: bool = False

    def record_success(self) -> None:
        self.consecutive_failures = 0
        self.last_error_code = ""
        self.escalation_blocked = False

    def record_failure(self, error_code: str = "", count_attempt: bool = True) -> None:
        if count_attempt:
            self.attempt_idx += 1
        self.last_error_code = error_code or "unknown"
        lowered = self.last_error_code.lower()
        if any(marker in lowered for marker in NON_ESCALATABLE_MARKERS):
            self.escalation_blocked = True
            logger.warning(
                "failure %s is non-escalatable; escalation channel blocked", self.last_error_code
            )
            return
        self.escalation_blocked = False
        self.consecutive_failures += 1


def build_headers(
    state: TierRoutingState,
    task_context: str,
    deadline_ms: Optional[int] = None,
    tier_hint: str = "auto",
) -> Dict[str, str]:
    """Headers for one agent-loop inference call. task_context is required —
    the gateway's task plane (fusion-gateway#790) keys per-task budget
    accounting and the escalation trust gate on it."""
    if not task_context:
        raise RoutingContractError("task_context is required for tier routing")
    if tier_hint not in TIER_HINTS:
        raise RoutingContractError(
            "unknown tier hint %r; expected one of %s" % (tier_hint, TIER_HINTS)
        )
    headers = {
        HEADER_TASK_CONTEXT: task_context,
        HEADER_TIER: tier_hint,
        HEADER_ESCALATION: json.dumps(
            {
                "attempt_idx": state.attempt_idx,
                "consecutive_failures": state.consecutive_failures,
                "last_error_code": state.last_error_code,
                "escalation_blocked": state.escalation_blocked,
            },
            sort_keys=True,
        ),
    }
    if deadline_ms is not None:
        headers[HEADER_DEADLINE] = str(int(deadline_ms))
    return headers


@dataclass
class BudgetWarnReaction:
    """Reaction to X-Fusion-Budget-State: warn (issue #297) — tighten the
    context window and stop Best-of-N sampling BEFORE the gateway
    hard-cuts."""

    context_window: int
    best_of_n: int = 1


def react_to_budget_warn(
    context_window: int, best_of_n: int = 1, window_factor: float = DEFAULT_WINDOW_FACTOR
) -> BudgetWarnReaction:
    if context_window <= 0:
        raise RoutingContractError("context_window must be positive")
    if not 0.0 < window_factor <= 1.0:
        raise RoutingContractError("window_factor must be in (0, 1]")
    if best_of_n < 1:
        raise RoutingContractError("best_of_n must be >= 1")
    return BudgetWarnReaction(
        context_window=max(1, int(context_window * window_factor)), best_of_n=1
    )


def observe_receipt(headers: Dict[str, str]) -> Dict[str, Any]:
    """Read the gateway's response headers: route receipt plus whether the
    budget state is a warning (callers then react via react_to_budget_warn)."""
    receipt = headers.get(HEADER_ROUTE_RECEIPT, "")
    budget_state = headers.get(HEADER_BUDGET_STATE, "")
    return {"route_receipt": receipt, "budget_warn": budget_state == BUDGET_WARN_VALUE}
