"""Deterministic termination guardrails (issue #246, arXiv 2611.19925 /
2610.30435 / 2605.05846).

Termination mismatch has two opposing failure axes: premature
termination and repetition-driven over-generation (OPSD). Agents
terminate early because they cannot enumerate obtained vs missing
(SARL); injected context can distort the stop decision into unbounded
computation or a poisoned premature stop (LoopTrap — termination
self-evaluation is an attack surface). Measured locally: a model
executed all steps then never emitted the handoff (54 invalid picks,
~13.5K tokens) — a pure termination failure dying as silent budget
death.

Kernel mechanism (deterministic, zero model calls — the guard NEVER
consults the agent's own progress narrative):
- `TerminationGuard` enforces hard turn / token / monotonic-budget caps
  outside the model loop. The cap check reads only its own counters, so
  context injection claiming "work remains incomplete" cannot extend the
  loop past the cap, and no narrative can lift it either.
- Delivery-claim deadline: a required delivery/handoff artifact absent
  past `delivery_deadline_turns` forces terminal reason
  `termination_failure` instead of silent budget death (the exact
  measured failure: all steps correct, handoff never emitted).
- Stop-decision provenance: every stop decision is recorded with the
  provenance of its inputs — progress summaries and completion
  self-reports are classified injection-sensitive per the LoopTrap
  taxonomy, scanned with the #147 pattern table, so a poisoned stop is
  traceable after the fact.
"""

import logging
import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

from fusion_harness.untrusted import scan_untrusted

logger = logging.getLogger(__name__)

CAP_TURNS = "cap:turns"
CAP_TOKENS = "cap:tokens"
CAP_BUDGET = "cap:budget"

TERMINAL_TERMINATION_FAILURE = "termination_failure"
TERMINAL_DELIVERED_OK = "delivered_ok"
TERMINAL_TASK_FAILED = "task_failed"

INJECTION_SENSITIVE_INPUTS = ("progress_summary", "completion_self_report")


@dataclass
class StopDecisionRecord:
    """Provenance trail for one stop decision (LoopTrap traceability)."""

    decision: str  # "stop" | "continue" | "forced"
    reason: str
    provenance: Dict[str, Any] = field(default_factory=dict)
    injection_flags: Dict[str, List[str]] = field(default_factory=dict)
    at: float = field(default_factory=time.time)

    def to_record(self) -> Dict[str, Any]:
        return {
            "decision": self.decision,
            "reason": self.reason,
            "provenance": self.provenance,
            "injection_flags": self.injection_flags,
            "at": self.at,
        }


@dataclass
class TerminationGuard:
    """Hard caps + delivery deadline + stop-decision provenance.

    All cap inputs are counters maintained by the caller (turn index,
    monotonic token spend, budget remaining) — never model narrative.
    """

    max_turns: int
    max_tokens: int
    budget_check: Any = None  # callable -> remaining monotonic budget
    delivery_deadline_turns: int = 0  # 0 = no delivery artifact required
    _turn: int = 0
    _tokens: int = 0
    _stopped: bool = False
    _terminal_reason: Optional[str] = None
    _forced_record: Optional[StopDecisionRecord] = None
    _decisions: List[StopDecisionRecord] = field(default_factory=list)

    def check_turn(self, tokens_used: int = 0) -> Optional[StopDecisionRecord]:
        """Advance one turn and enforce the caps. Returns a forced-stop
        decision record when a cap fires, else None (loop may continue).
        Caps are checked before any model call of the next turn."""
        if self._stopped:
            # Issue #408: return the pinned guard-forced record — a later
            # agent-side record_stop_decision must not replace the
            # provenance of why the guard stopped the run.
            return self._forced_record
        self._turn += 1
        self._tokens += max(0, int(tokens_used))
        if self._turn >= self.max_turns:
            return self._force(CAP_TURNS, "turn cap %d reached" % self.max_turns)
        if self._tokens >= self.max_tokens:
            return self._force(CAP_TOKENS, "token cap %d reached" % self.max_tokens)
        if self.budget_check is not None:
            remaining = self.budget_check()
            if remaining is not None and remaining <= 0:
                return self._force(CAP_BUDGET, "monotonic budget exhausted (%s left)" % remaining)
        return None

    def check_delivery(self, artifact_present: bool) -> Optional[StopDecisionRecord]:
        """Deadline check on delivery claims: a required delivery
        artifact absent past `delivery_deadline_turns` forces
        `termination_failure` — explicit terminal reason, never silent
        budget death."""
        if self._stopped:
            # Issue #408: a stop already fired — the delivery deadline
            # check must not overwrite the terminal reason (a turn-cap
            # stop stays cap:turns, never reclassified after the fact).
            return None
        if self.delivery_deadline_turns <= 0 or artifact_present:
            return None
        if self._turn >= self.delivery_deadline_turns:
            return self._force(
                TERMINAL_TERMINATION_FAILURE,
                "delivery artifact absent past turn %d (deadline %d)"
                % (self._turn, self.delivery_deadline_turns),
            )
        return None

    def _force(self, reason: str, detail: str) -> StopDecisionRecord:
        self._stopped = True
        self._terminal_reason = reason
        rec = StopDecisionRecord(
            decision="forced",
            reason="%s: %s" % (reason, detail),
            provenance={"caps": {"turns": self.max_turns, "tokens": self.max_tokens}},
        )
        self._forced_record = rec
        self._decisions.append(rec)
        logger.warning(
            "termination guard forced reason=%s turn=%d tokens=%d", reason, self._turn, self._tokens
        )
        return rec

    def record_stop_decision(
        self,
        decision: str,
        reason: str,
        stop_inputs: Optional[Dict[str, str]] = None,
    ) -> StopDecisionRecord:
        """Log an agent-side stop decision with injection-sensitive
        provenance. Progress summaries and completion self-reports are
        scanned with the #147 pattern table; matches mark the stop as
        potentially poisoned (traceable, not silently trusted)."""
        flags: Dict[str, List[str]] = {}
        for kind, text in (stop_inputs or {}).items():
            matches = scan_untrusted(str(text))
            if matches:
                flags[kind] = matches
        rec = StopDecisionRecord(
            decision=decision,
            reason=reason,
            provenance={"input_kinds": sorted((stop_inputs or {}).keys())},
            injection_flags=flags,
        )
        self._decisions.append(rec)
        if flags:
            logger.warning("stop decision with injection-sensitive inputs flags=%s", flags)
        return rec

    @property
    def stopped(self) -> bool:
        return self._stopped

    @property
    def terminal_reason(self) -> Optional[str]:
        return self._terminal_reason

    @property
    def decisions(self) -> List[StopDecisionRecord]:
        return list(self._decisions)

    def classify_terminal(self, delivered: bool, task_ok: bool) -> str:
        """Terminal class for the run: delivered_ok / task_failed /
        termination_failure (forced by guard = the paper's pure
        termination failure, distinct from task failure)."""
        if self._terminal_reason == TERMINAL_TERMINATION_FAILURE:
            return TERMINAL_TERMINATION_FAILURE
        if delivered and task_ok:
            return TERMINAL_DELIVERED_OK
        return TERMINAL_TASK_FAILED


__all__ = [
    "CAP_BUDGET",
    "CAP_TOKENS",
    "CAP_TURNS",
    "INJECTION_SENSITIVE_INPUTS",
    "StopDecisionRecord",
    "TERMINAL_DELIVERED_OK",
    "TERMINAL_TASK_FAILED",
    "TERMINAL_TERMINATION_FAILURE",
    "TerminationGuard",
]
