"""CAS human-approval gate authority + stop-evidence recorder (issue #474).

Platform settlement P3: the harness is the approval authority — approval
engines duplicated across consumers (factory-ai internal/approvals, console,
agent-studio) collapse onto this contract:

- gates.create {gate_type, ref, payload?, deadline?} -> {gate_id, cas_token}
- gates.query  {gate_id} -> {state: pending|approved|rejected, decided_by,
  decided_at}
- gates.decide {gate_id, decision, actor, cas_token} — compare-and-swap:
  the token must match the gate's current token and the gate must still be
  pending, so two concurrent decides leave exactly one winner. Every
  transition is audited on the lifecycle bus.

The harness is also the stop-evidence recorder: emitters (console,
agent-studio) only report — the stop_evidence lifecycle event carries the
contract-03 shape {request: {reason, requested_at}, receipt, terminal,
final_cost} and is journal-persisted through the lifecycle bus. Natural
completion emits nothing. Zero model calls, pure stdlib.
"""

import logging
import threading
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Dict, Optional

logger = logging.getLogger(__name__)

GATE_TYPE_HUMAN_APPROVAL = "human_approval"
GATE_PENDING = "pending"
GATE_APPROVED = "approved"
GATE_REJECTED = "rejected"

STOP_REASON_CANCEL = "cancel_or_timeout"
STOP_REASON_BUDGET = "budget_cap"
STOP_REASON_NATURAL = "natural"

_DECISIONS = (GATE_APPROVED, GATE_REJECTED)


class GateAuthorityError(ValueError):
    """Raised on unknown gates, bad decisions, and CAS token mismatches."""


@dataclass
class GateRecord:
    gate_id: str
    gate_type: str
    ref: str
    payload: Dict[str, Any]
    deadline: Optional[float]
    state: str = GATE_PENDING
    cas_token: str = ""
    decided_by: str = ""
    decided_at: Optional[float] = None
    audit: list = field(default_factory=list)


class GateAuthority:
    """Host-side authority for human-approval gates with CAS decide."""

    def __init__(self, bus=None, clock: Any = time.time) -> None:
        self.bus = bus
        self._clock = clock or time.time
        self._lock = threading.Lock()
        self._gates: Dict[str, GateRecord] = {}

    def create(
        self,
        gate_type: str,
        ref: str,
        payload: Optional[Dict[str, Any]] = None,
        deadline: Optional[float] = None,
        session_id: str = "",
    ) -> Dict[str, Any]:
        """Open a gate. Returns gate_id plus the CAS token the deciding
        party must present back — the token is not queryable."""
        gate_type = str(gate_type or "").strip()
        ref = str(ref or "").strip()
        if not gate_type:
            raise GateAuthorityError("gate_type is required")
        if not ref:
            raise GateAuthorityError("ref is required")
        gate_id = "gate_%s" % uuid.uuid4().hex[:16]
        cas_token = "cgt_%s" % uuid.uuid4().hex[:16]
        record = GateRecord(
            gate_id=gate_id,
            gate_type=gate_type,
            ref=ref,
            payload=dict(payload or {}),
            deadline=deadline,
            cas_token=cas_token,
        )
        with self._lock:
            self._gates[gate_id] = record
        record.audit.append({"action": "created", "ts": self._clock()})
        self._emit("gate_created", gate_id, {"gate_type": gate_type, "ref": ref}, session_id)
        logger.info("gate created id=%s type=%s ref=%s", gate_id, gate_type, ref)
        return {"gate_id": gate_id, "cas_token": cas_token}

    def query(self, gate_id: str) -> Dict[str, Any]:
        with self._lock:
            record = self._gates.get(str(gate_id or ""))
        if record is None:
            raise GateAuthorityError("unknown gate %s" % gate_id)
        return {
            "gate_id": record.gate_id,
            "state": record.state,
            "decided_by": record.decided_by,
            "decided_at": record.decided_at,
        }

    def decide(
        self,
        gate_id: str,
        decision: str,
        actor: str,
        cas_token: str,
        session_id: str = "",
    ) -> Dict[str, Any]:
        """Compare-and-swap decide: succeeds only when cas_token matches
        the gate's current token and the gate is still pending. The winner
        consumes the token — the loser of a race gets GateAuthorityError."""
        actor = str(actor or "").strip()
        if not actor:
            raise GateAuthorityError("actor is required")
        if decision not in _DECISIONS:
            raise GateAuthorityError(
                "decision must be one of %s, got %r" % (", ".join(_DECISIONS), decision)
            )
        with self._lock:
            record = self._gates.get(str(gate_id or ""))
            if record is None:
                raise GateAuthorityError("unknown gate %s" % gate_id)
            if record.state != GATE_PENDING:
                raise GateAuthorityError(
                    "gate %s already %s (CAS rejected)" % (gate_id, record.state)
                )
            if not cas_token or cas_token != record.cas_token:
                logger.warning("gate CAS token mismatch id=%s actor=%s", gate_id, actor)
                raise GateAuthorityError("CAS token mismatch on gate %s" % gate_id)
            now = self._clock()
            record.state = decision
            record.decided_by = actor
            record.decided_at = now
            record.cas_token = ""
            record.audit.append(
                {"action": "decided", "decision": decision, "actor": actor, "ts": now}
            )
        self._emit(
            "gate_decided",
            gate_id,
            {
                "decision": decision,
                "actor": actor,
                "gate_type": record.gate_type,
                "ref": record.ref,
            },
            session_id,
        )
        logger.info("gate decided id=%s decision=%s actor=%s", gate_id, decision, actor)
        return self.query(gate_id)

    def _emit(self, event: str, gate_id: str, payload: Dict[str, Any], session_id: str) -> None:
        if self.bus is None:
            return
        try:
            self.bus.emit(
                "approval",
                event,
                {"gate_id": gate_id, **payload},
                session_id=session_id,
            )
        except Exception as exc:
            logger.warning("gate telemetry emit failed: %s", exc)


def emit_stop_evidence(
    bus,
    reason: str,
    requested_at: Any,
    receipt: str,
    terminal: str,
    final_cost: Any,
    session_id: str = "",
) -> Optional[Any]:
    """Record a stop-evidence event (harness is the recorder; emitters
    only report). Natural completion emits nothing and returns None.
    The payload is the contract-03 shape; journal persistence rides on
    the lifecycle bus's JSONL sink."""
    reason = str(reason or "").strip()
    receipt = str(receipt or "").strip()
    if reason == STOP_REASON_NATURAL:
        logger.info("stop evidence: natural completion, nothing emitted")
        return None
    if reason not in (STOP_REASON_CANCEL, STOP_REASON_BUDGET):
        raise GateAuthorityError(
            "stop reason must be %s|%s|%s, got %r"
            % (STOP_REASON_CANCEL, STOP_REASON_BUDGET, STOP_REASON_NATURAL, reason)
        )
    if not receipt:
        raise GateAuthorityError("stop evidence receipt is required")
    # Issue #477: contract-03 (ST-04) records the ACTUAL terminal state as
    # a string ("exited_error", "killed", "exited_clean_after_kill",
    # "cancelled", "done", "error"). Booleans are rejected, not mapped — a
    # bare true/false cannot distinguish exited_error from killed from
    # exited_clean_after_kill, so a mapping would invent evidence.
    if not isinstance(terminal, str) or not terminal.strip():
        raise GateAuthorityError(
            "stop evidence terminal must be a non-empty contract-03 terminal-state string"
        )
    terminal = terminal.strip()
    if not isinstance(final_cost, (int, float)) or isinstance(final_cost, bool):
        raise GateAuthorityError("stop evidence final_cost must be numeric")
    payload = {
        "request": {"reason": reason, "requested_at": requested_at},
        "receipt": receipt,
        "terminal": terminal,
        "final_cost": final_cost,
    }
    ev = None
    if bus is not None:
        try:
            ev = bus.emit("lifecycle", "stop_evidence", payload, session_id=session_id)
        except Exception as exc:
            logger.warning("stop evidence emit failed: %s", exc)
    logger.info(
        "stop evidence recorded reason=%s receipt=%s terminal=%s final_cost=%s",
        reason,
        receipt,
        terminal,
        final_cost,
    )
    return ev


__all__ = [
    "GATE_APPROVED",
    "GATE_PENDING",
    "GATE_REJECTED",
    "GATE_TYPE_HUMAN_APPROVAL",
    "GateAuthority",
    "GateAuthorityError",
    "GateRecord",
    "STOP_REASON_BUDGET",
    "STOP_REASON_CANCEL",
    "STOP_REASON_NATURAL",
    "emit_stop_evidence",
]
