"""Issue #474: CAS human-approval gate authority + stop-evidence recorder.

Harness is the approval authority: gates.create / gates.query / gates.decide
with compare-and-swap so two concurrent decides leave exactly one winner.
Harness is also the stop-evidence recorder: emitters only report, the
stop_evidence lifecycle event is journal-persisted here.
"""

import json
import os
import tempfile
import threading

import pytest

from fusion_harness import LifecycleBus
from fusion_harness.cas_gate import (
    STOP_REASON_BUDGET,
    STOP_REASON_CANCEL,
    STOP_REASON_NATURAL,
    GateAuthority,
    GateAuthorityError,
    emit_stop_evidence,
)


def _bus(jsonl_dir=None):
    return LifecycleBus(jsonl_dir=jsonl_dir)


class TestCasGateContract:
    def test_create_query_decide_contract(self):
        bus = _bus()
        authority = GateAuthority(bus=bus)
        created = authority.create(
            "human_approval", ref="run-42", payload={"amount": 5}, session_id="s1"
        )
        assert created["gate_id"]
        assert created["cas_token"]

        state = authority.query(created["gate_id"])
        assert state["state"] == "pending"
        assert state["decided_by"] == ""
        assert state["decided_at"] is None

        decided = authority.decide(
            created["gate_id"], "approved", actor="alice", cas_token=created["cas_token"]
        )
        assert decided["state"] == "approved"
        assert decided["decided_by"] == "alice"
        assert decided["decided_at"] is not None

        after = authority.query(created["gate_id"])
        assert after["state"] == "approved"

    def test_reject_path(self):
        authority = GateAuthority(bus=_bus())
        created = authority.create("human_approval", ref="run-7")
        decided = authority.decide(
            created["gate_id"], "rejected", actor="bob", cas_token=created["cas_token"]
        )
        assert decided["state"] == "rejected"
        assert decided["decided_by"] == "bob"

    def test_cas_two_concurrent_decides_exactly_one_succeeds(self):
        authority = GateAuthority(bus=_bus())
        created = authority.create("human_approval", ref="run-9")
        gate_id = created["gate_id"]
        token = created["cas_token"]

        barrier = threading.Barrier(2, timeout=5)
        results = {"ok": [], "err": []}
        lock = threading.Lock()

        def decide_once(actor):
            barrier.wait()
            try:
                state = authority.decide(gate_id, "approved", actor=actor, cas_token=token)
                with lock:
                    results["ok"].append(state["decided_by"])
            except GateAuthorityError as exc:
                with lock:
                    results["err"].append(str(exc))

        threads = [threading.Thread(target=decide_once, args=(name,)) for name in ("alice", "bob")]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=5)

        assert len(results["ok"]) == 1
        assert len(results["err"]) == 1
        assert authority.query(gate_id)["decided_by"] == results["ok"][0]

    def test_decide_rejects_stale_or_wrong_token(self):
        authority = GateAuthority(bus=_bus())
        created = authority.create("human_approval", ref="r1")
        with pytest.raises(GateAuthorityError):
            authority.decide(created["gate_id"], "approved", actor="eve", cas_token="wrong")

    def test_decide_validates_decision_and_actor(self):
        authority = GateAuthority(bus=_bus())
        created = authority.create("human_approval", ref="r2")
        with pytest.raises(GateAuthorityError):
            authority.decide(created["gate_id"], "maybe", actor="a", cas_token=created["cas_token"])
        with pytest.raises(GateAuthorityError):
            authority.decide(
                created["gate_id"], "approved", actor="", cas_token=created["cas_token"]
            )

    def test_query_unknown_gate_raises(self):
        authority = GateAuthority(bus=_bus())
        with pytest.raises(GateAuthorityError):
            authority.query("nope")

    def test_create_validates_gate_type_and_ref(self):
        authority = GateAuthority(bus=_bus())
        with pytest.raises(GateAuthorityError):
            authority.create("", ref="r")
        with pytest.raises(GateAuthorityError):
            authority.create("human_approval", ref="")

    def test_transitions_audited_on_bus(self):
        bus = _bus()
        authority = GateAuthority(bus=bus)
        created = authority.create("human_approval", ref="r3", session_id="s9")
        authority.decide(
            created["gate_id"],
            "approved",
            actor="a",
            cas_token=created["cas_token"],
            session_id="s9",
        )
        events = [(e.event, e.payload.get("gate_id")) for e in bus.replay(session_id="s9")]
        assert ("gate_created", created["gate_id"]) in events
        assert ("gate_decided", created["gate_id"]) in events


class TestStopEvidence:
    def test_cancel_emits_full_receipt(self):
        bus = _bus()
        ev = emit_stop_evidence(
            bus,
            reason=STOP_REASON_CANCEL,
            requested_at=1700000000.0,
            receipt="rcpt-1",
            terminal="exited_error",
            final_cost=0.42,
            session_id="s1",
        )
        assert ev is not None
        assert ev.event == "stop_evidence"
        assert ev.payload["request"] == {"reason": STOP_REASON_CANCEL, "requested_at": 1700000000.0}
        assert ev.payload["receipt"] == "rcpt-1"
        assert ev.payload["terminal"] == "exited_error"
        assert ev.payload["final_cost"] == 0.42

    def test_budget_kill_emits_budget_cap(self):
        bus = _bus()
        ev = emit_stop_evidence(
            bus,
            reason=STOP_REASON_BUDGET,
            requested_at=1700000001.0,
            receipt="rcpt-2",
            terminal="killed",
            final_cost=9.99,
        )
        assert ev.payload["request"]["reason"] == STOP_REASON_BUDGET
        assert ev.payload["terminal"] == "killed"

    def test_contract03_terminal_string_forms_accepted(self):
        # Issue #477: contract-03 (ST-04) records the ACTUAL terminal state
        # as a string — console "exited_error"/"killed"/
        # "exited_clean_after_kill", agent-studio "cancelled"/"done"/"error".
        bus = _bus()
        for state in (
            "exited_error",
            "killed",
            "exited_clean_after_kill",
            "cancelled",
            "done",
            "error",
        ):
            ev = emit_stop_evidence(
                bus,
                reason=STOP_REASON_CANCEL,
                requested_at=1700000004.0,
                receipt="rcpt-%s" % state,
                terminal=state,
                final_cost=0.0,
                session_id="st",
            )
            assert ev is not None
            assert ev.payload["terminal"] == state

    def test_natural_completion_emits_nothing(self):
        bus = _bus()
        ev = emit_stop_evidence(
            bus,
            reason=STOP_REASON_NATURAL,
            requested_at=1700000002.0,
            receipt="rcpt-3",
            terminal="done",
            final_cost=0.0,
        )
        assert ev is None
        assert bus.replay() == []

    def test_stop_evidence_journal_persisted(self):
        tmp = tempfile.mkdtemp(prefix="fh-stop-ev-")
        bus = _bus(jsonl_dir=tmp)
        emit_stop_evidence(
            bus,
            reason=STOP_REASON_CANCEL,
            requested_at=1700000003.0,
            receipt="rcpt-4",
            terminal="exited_clean_after_kill",
            final_cost=1.5,
            session_id="sj",
        )
        lines = [ln for ln in open(os.path.join(tmp, "sj.jsonl"), encoding="utf-8") if ln.strip()]
        records = [json.loads(ln) for ln in lines]
        stop = [r for r in records if r.get("event") == "stop_evidence"]
        assert len(stop) == 1
        assert stop[0]["payload"]["request"]["reason"] == STOP_REASON_CANCEL
        assert stop[0]["payload"]["receipt"] == "rcpt-4"
        assert stop[0]["payload"]["terminal"] == "exited_clean_after_kill"
        assert stop[0]["payload"]["final_cost"] == 1.5

    def test_emitter_fields_validated(self):
        bus = _bus()
        with pytest.raises(GateAuthorityError):
            emit_stop_evidence(
                bus,
                reason=STOP_REASON_CANCEL,
                requested_at=1.0,
                receipt="",
                terminal="exited_error",
                final_cost=0.0,
            )
        with pytest.raises(GateAuthorityError):
            emit_stop_evidence(
                bus,
                reason=STOP_REASON_CANCEL,
                requested_at=1.0,
                receipt="r",
                terminal="",
                final_cost=0.0,
            )

    def test_terminal_bool_rejected(self):
        # Issue #477 decision: bool is REJECTED, not mapped. A bare
        # true/false cannot distinguish "exited_error" from "killed" from
        # "exited_clean_after_kill" — mapping would invent evidence. The
        # shipped consumers already record strings (contract-03 ST-04).
        bus = _bus()
        with pytest.raises(GateAuthorityError):
            emit_stop_evidence(
                bus,
                reason=STOP_REASON_CANCEL,
                requested_at=1.0,
                receipt="r",
                terminal=True,
                final_cost=0.0,
            )
        with pytest.raises(GateAuthorityError):
            emit_stop_evidence(
                bus,
                reason=STOP_REASON_CANCEL,
                requested_at=1.0,
                receipt="r",
                terminal=False,
                final_cost=0.0,
            )
