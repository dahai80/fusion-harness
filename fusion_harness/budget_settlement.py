"""RFC-012 stage 1b: attribute attempts and settle them against task
budgets (issue #279).

Harness-side mechanism for the stage 0 contracts
(`efficiency_contract.py`); first consumers are fusion-code (CLI) and
fusion-console (brain/worker orchestration) via their own issues.

- Every model/tool call is correlated to
  `(tenant, work_item_id, attempt_id, turn_id, request_id)`; cross-entry
  dispatches carry the parent work_item_id plus distinct `entry_role`
  (brain) and `executor_role` (worker) fields so both usages are visible
  separately and the parent total equals the sum of unique requests —
  ledger records are keyed on request_id, so console-side aggregates can
  never double count.
- Uncached-input + max-output is RESERVED from a per-task shared balance
  BEFORE each call; parallel branches draw from the same balance; over
  budget calls are reduced (smaller max_output) or rejected before
  dispatch; on completion the call settles on real usage and the unused
  reservation difference is released.
- Failed attempts are still billed with their actual compute
  E = U + R + O; settlement is idempotent under event replay.
- Turn-level waste attribution: repeated error signatures, protocol or
  format failures (counted once per turn), compaction evidence.
- Policy transitions (WARN_COMPACT / DEGRADE / CIRCUIT_BREAK) are emitted
  as RECORDS ONLY in this stage; enforcement is stage 2a (#280).
"""

import logging
import uuid
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

from fusion_harness.efficiency_contract import (
    ContractError,
    SettlementLedger,
    compute_usage_metrics,
)

logger = logging.getLogger(__name__)

RESERVATION_REJECTED = "rejected"


@dataclass
class Reservation:
    tenant: str
    work_item_id: str
    attempt_id: str
    turn_id: str
    request_id: str
    reserved_tokens: int
    entry_role: str = ""
    executor_role: str = ""

    def key(self) -> Tuple[str, str, str, str, str]:
        return (
            self.tenant,
            self.work_item_id,
            self.attempt_id,
            self.turn_id,
            self.request_id,
        )


class BalanceExceeded(ContractError):
    """The shared task balance cannot cover the request — reject BEFORE
    dispatch (the caller may retry with a reduced max_output)."""


@dataclass
class TaskBudgetLedger:
    """Per-task shared compute balance over stage 0 settlement semantics.

    `balance_max_compute_tokens` is the task's hard cap on E. Reservations
    hold balance while calls are in flight; `settle()` charges the real E
    and releases the unused difference. Replaying the same settlement
    (same request_id) is a no-op, so event replay yields identical
    totals. Unfinished reservations hold their hold until explicitly
    cancelled (`cancel_reservation`) — a crash must cancel or settle, a
    leaked hold is visible in `active_holds()`."""

    tenant: str
    work_item_id: str
    balance_max_compute_tokens: int
    _reserved: int = 0
    _settled_tokens: int = 0
    _holds: Dict[str, Reservation] = field(default_factory=dict)
    _settled_keys: set = field(default_factory=set)
    settlements: List[Dict[str, Any]] = field(default_factory=list)

    def __post_init__(self) -> None:
        if self.balance_max_compute_tokens < 0:
            raise ContractError("balance must be >= 0")

    def available(self) -> int:
        return self.balance_max_compute_tokens - self._reserved - self._settled_tokens

    def plan_request(self, uncached_estimate: int, desired_max_output: int) -> Optional[int]:
        """Return the max_output to dispatch with, or None to reject.
        Over-budget calls are REDUCED first (output shrinks, input keeps
        its estimate); only a request whose uncached input alone cannot
        fit the balance is rejected before dispatch."""
        need = int(uncached_estimate) + int(desired_max_output)
        if need <= self.available():
            return int(desired_max_output)
        reduced = self.available() - int(uncached_estimate)
        if reduced > 0:
            logger.info(
                "budget reduce tenant=%s task=%s desired_output=%d allowed=%d",
                self.tenant,
                self.work_item_id,
                desired_max_output,
                reduced,
            )
            return reduced
        logger.warning(
            "budget reject tenant=%s task=%s uncached=%d available=%d",
            self.tenant,
            self.work_item_id,
            uncached_estimate,
            self.available(),
        )
        return None

    def reserve(
        self,
        uncached_estimate: int,
        max_output: int,
        attempt_id: str = "",
        turn_id: str = "",
        request_id: str = "",
        entry_role: str = "",
        executor_role: str = "",
    ) -> Reservation:
        """Hold uncached_estimate + max_output from the shared balance.
        Concurrent branches draw from the same balance — a reservation is
        only granted when the hold still fits."""
        hold = int(uncached_estimate) + int(max_output)
        # Issue #448: a duplicate ACTIVE request_id must never silently
        # replace its existing hold — the replaced amount stayed orphaned in
        # _reserved with no key able to release it. Reject before touching
        # the balance.
        if request_id and request_id in self._holds:
            raise ContractError(
                "duplicate active reservation request_id=%s task=%s"
                % (request_id, self.work_item_id)
            )
        if hold > self.available():
            raise BalanceExceeded(
                "task %s balance exceeded: hold=%d available=%d"
                % (self.work_item_id, hold, self.available())
            )
        self._reserved += hold
        res = Reservation(
            tenant=self.tenant,
            work_item_id=self.work_item_id,
            attempt_id=attempt_id,
            turn_id=turn_id,
            request_id=request_id or uuid.uuid4().hex[:12],
            reserved_tokens=hold,
            entry_role=entry_role,
            executor_role=executor_role,
        )
        self._holds[res.request_id] = res
        return res

    def settle(
        self,
        request_id: str,
        usage: Dict[str, Any],
        status: str = "settled",
        attempt_id: str = "",
        turn_id: str = "",
    ) -> Optional[Dict[str, Any]]:
        """Charge real usage (E) and release the reservation difference.
        Idempotent on request_id. Failed attempts are billed with their
        actual usage. Incomplete keeps the known lower bound."""
        if request_id in self._settled_keys:
            logger.debug("settlement replay ignored request_id=%s", request_id)
            return None
        if request_id not in self._holds:
            # Issue #448: settlement must correlate to an active reservation.
            # Charging an unreserved ID bills compute against the task
            # balance with no admission control ever having happened —
            # surface a contract error instead.
            raise ContractError(
                "unreserved settlement request_id=%s task=%s" % (request_id, self.work_item_id)
            )
        metrics = compute_usage_metrics(
            usage.get("prompt_total", 0),
            usage.get("prompt_cached", 0),
            usage.get("completion_total", 0),
            usage.get("reasoning_tokens"),
            usage.get("visible_tokens"),
        )
        effective = metrics["effective_compute"]
        res = self._holds.pop(request_id, None)
        if res is not None:
            self._reserved = max(0, self._reserved - res.reserved_tokens)
        # Charge at least what was actually spent; failed calls bill their
        # prompt compute too. Never negative (over-release is capped).
        self._settled_keys.add(request_id)
        record = {
            "tenant": self.tenant,
            "work_item_id": self.work_item_id,
            "status": status,
            "request_id": request_id,
            "attempt_id": attempt_id,
            "turn_id": turn_id,
            "metrics": metrics,
            "usage": dict(usage),
            "entry_role": res.entry_role if res else "",
            "executor_role": res.executor_role if res else "",
        }
        self.settlements.append(record)
        self._settled_tokens += effective
        logger.info(
            "settled task=%s request=%s E=%d status=%s spent=%d/%d",
            self.work_item_id,
            request_id,
            effective,
            status,
            self._settled_tokens,
            self.balance_max_compute_tokens,
        )
        return record

    def cancel_reservation(self, request_id: str) -> bool:
        res = self._holds.pop(request_id, None)
        if res is None:
            return False
        self._reserved = max(0, self._reserved - res.reserved_tokens)
        logger.info("reservation cancelled task=%s request=%s", self.work_item_id, request_id)
        return True

    def active_holds(self) -> List[str]:
        return list(self._holds)

    def spent(self) -> int:
        return self._settled_tokens

    def totals(self) -> Dict[str, int]:
        """Deterministic totals — identical under event replay."""
        out: Dict[str, int] = {
            "settled_tokens": self._settled_tokens,
            "reserved_tokens": self._reserved,
            "requests": len(self._settled_keys),
        }
        for role in ("brain", "worker"):
            out[role] = sum(
                1
                for s in self.settlements
                if (s["entry_role"] == role or s["executor_role"] == role)
            )
        return out


class TurnWasteTracker:
    """Turn-level waste fields (issue #279 scope): repeated error
    signatures, protocol/format failures counted ONCE per turn, and
    compaction evidence. Deterministic, per task."""

    def __init__(self) -> None:
        self._error_turns: Dict[str, Dict[str, set]] = {}
        self._format_failures: Dict[str, set] = {}
        self._compactions: Dict[str, set] = {}

    def record_error(self, work_item_id: str, turn_id: str, error_signature: str) -> int:
        """Count DISTINCT turns per error signature (issue #382): three
        identical failures inside one turn are one repeated error —
        cross-turn thresholds judge persistence, not retry storms."""
        turns = self._error_turns.setdefault(work_item_id, {})
        sig = str(error_signature or "")
        seen = turns.setdefault(sig, set())
        seen.add(turn_id)
        return len(seen)

    def repeated_errors(self, work_item_id: str, error_signature: str) -> int:
        return len(self._error_turns.get(work_item_id, {}).get(str(error_signature or ""), ()))

    def record_format_failure(self, work_item_id: str, turn_id: str, kind: str) -> bool:
        """True when this is the FIRST protocol/format failure for the
        turn (counted ONCE per turn for waste attribution, regardless of
        kind — issue #382)."""
        key = "%s:%s" % (work_item_id, turn_id)
        kinds = self._format_failures.setdefault(key, set())
        first = not kinds
        kinds.add(kind)
        return first

    def record_compaction(self, work_item_id: str, turn_id: str) -> None:
        self._compactions.setdefault(work_item_id, set()).add(turn_id)

    def fields(self, work_item_id: str, turn_id: str, error_signature: str = "") -> Dict[str, Any]:
        out: Dict[str, Any] = {
            "repeated_error_count": self.repeated_errors(work_item_id, error_signature),
            "format_failure_this_turn": bool(
                self._format_failures.get("%s:%s" % (work_item_id, turn_id))
            ),
            "compaction_evidence": turn_id in self._compactions.get(work_item_id, set()),
        }
        return out


POLICY_LEVELS = ("WARN_COMPACT", "DEGRADE", "CIRCUIT_BREAK")


def propose_policy_transition(
    context_utilization: float,
    repeated_error_count: int = 0,
    has_effective_diff: bool = True,
    waste_ratio: float = 0.0,
    limit_hit: bool = False,
    compacted_this_window: bool = False,
) -> Optional[Dict[str, Any]]:
    """Stage 1b: RECORD ONLY — no enforcement. Decision order per design:
    budget/turn limit or 3rd repeated error without an effective diff ->
    CIRCUIT_BREAK; 85% or 2nd repeated error -> DEGRADE; 70% or
    waste > 25% -> WARN_COMPACT (compact once per window). The 20% waste
    threshold is a report alert, never a runtime action."""
    transition = None
    reason = ""
    if limit_hit or (repeated_error_count >= 3 and not has_effective_diff):
        transition, reason = "CIRCUIT_BREAK", "limit hit or 3rd repeated error without diff"
    elif context_utilization >= 0.85 or repeated_error_count >= 2:
        transition, reason = "DEGRADE", "context 85%%+ or 2nd repeated error"
    elif (context_utilization >= 0.70 or waste_ratio > 0.25) and not compacted_this_window:
        transition, reason = "WARN_COMPACT", "context 70%%+ or waste >25%% (once per window)"
    if transition is None:
        return None
    record = {
        "policy_transition": transition,
        "reason": reason,
        "context_utilization": round(context_utilization, 4),
        "repeated_error_count": repeated_error_count,
        "waste_ratio": round(waste_ratio, 4),
        "enforced": False,
        "stage": "1b-record-only",
    }
    logger.info("policy transition proposed %s (%s)", transition, reason)
    return record


def project_to_settlements(
    ledger: SettlementLedger, records: List[Dict[str, Any]]
) -> Dict[str, Dict[str, int]]:
    """Fold raw call records (with console-side aggregates present) into
    the stage 0 ledger: request_id keying guarantees the parent total
    equals the sum of UNIQUE requests — duplicated console aggregates are
    idempotent no-ops. TaskBudgetLedger settlement records (inline
    `metrics`, no `usage`) are normalized to the settle() shape — the
    stage-0 total must equal the task ledger's settled compute, not zero
    (issue #382)."""
    for rec in records:
        if "usage" not in rec and isinstance(rec.get("metrics"), dict):
            m = rec["metrics"]
            rec = {
                **rec,
                "usage": {
                    "prompt_total": m.get("prompt_total", 0),
                    "prompt_cached": m.get("prompt_cached", 0),
                    "completion_total": m.get("reasoning", 0) + m.get("visible_output", 0),
                    "reasoning_tokens": m.get("reasoning", 0),
                },
            }
        ledger.settle(rec)
    return ledger.totals()


__all__ = [
    "BalanceExceeded",
    "POLICY_LEVELS",
    "Reservation",
    "TaskBudgetLedger",
    "TurnWasteTracker",
    "propose_policy_transition",
    "project_to_settlements",
]
