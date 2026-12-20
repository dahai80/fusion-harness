"""Issue #11: transactional outbox + idempotent command receipts + reconcile.

t3code semantics mapped to the harness kernel:
- commit_step: run events + side-effect enqueue commit in ONE sqlite
  transaction — kill -9 after commit loses nothing, before commit leaves
  no partial state
- record_command: replayed command_id is a no-op returning the recorded
  result (duplicate GitHub-issue/PR prevention, cowork#381)
- settle(failed, backoff): persisted available_at, survives restart
- reconcile: expired leases requeue, orphaned-run effects retire

Runner: pytest tests/test_outbox.py
"""

from __future__ import annotations

from pathlib import Path

import pytest

from fusion_harness import OutboxStore
from fusion_harness.outbox import (
    OUTCOME_UNKNOWN,
    ReceiptReplayed,
    ReconcileReport,
    execute_effect_guarded,
)


class FakeClock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


@pytest.fixture()
def clock():
    return FakeClock()


@pytest.fixture()
def store(tmp_path: Path, clock):
    s = OutboxStore(str(tmp_path / "outbox.db"), clock=clock)
    yield s
    s.close()


class TestTransactionalCommit:
    def test_events_and_effects_commit_atomically(self, store):
        ids = store.commit_step(
            "run1",
            [{"type": "node_done", "payload": {"node": "n1"}}],
            [{"node_id": "n1", "action": "github_create_issue", "payload": {"title": "t"}}],
        )
        assert len(ids) == 1
        assert store.events_for_run("run1")[0]["type"] == "node_done"
        fx = store.effect(ids[0])
        assert fx.status == "pending"
        assert fx.action == "github_create_issue"

    def test_commit_failure_leaves_no_partial_state(self, store, monkeypatch):
        # A malformed effect payload fails json.dumps inside the transaction;
        # neither the events nor earlier effects may survive.
        store.commit_step(
            "run1",
            [{"type": "e1", "payload": {}}],
            [{"node_id": "n1", "action": "a1", "payload": {}}],
        )
        before_events = len(store.events_for_run("run1"))
        with pytest.raises(TypeError):
            store.commit_step(
                "run2",
                [
                    {"type": "ok", "payload": {}},
                    {"type": "bad", "payload": {"x": object()}},
                ],
                [],
            )
        assert len(store.events_for_run("run1")) == before_events
        assert store.events_for_run("run2") == []

    def test_receipt_key_dedupes_effect(self, store):
        fx = {"node_id": "n1", "action": "a", "payload": {}}
        first = store.commit_step("run1", [], [fx])
        second = store.commit_step("run1", [], [fx])
        assert len(first) == 1 and second == []


class TestKill9Survival:
    def test_state_survives_reopen_midrun(self, tmp_path, clock):
        db = str(tmp_path / "kill.db")
        s1 = OutboxStore(db, clock=clock)
        ids = s1.commit_step(
            "run1",
            [{"type": "node_done", "payload": {"node": "n6"}}],
            [{"node_id": "n6", "action": "github_create_issue", "payload": {"issue": 19}}],
        )
        fx = s1.claim_next()
        assert fx.id == ids[0]
        # kill -9: no settle, process gone
        s1._conn.close()
        s2 = OutboxStore(db, clock=clock)
        # effect is in_flight with a lease; it is NOT re-claimed early...
        assert s2.claim_next() is None
        # ...until the lease expires and reconcile() requeues it
        clock.advance(61)
        report = s2.reconcile()
        assert report.requeued_effects == 1
        fx2 = s2.claim_next()
        assert fx2.id == ids[0]
        assert fx2.attempts == 2
        assert fx2.action == "github_create_issue"
        s2.close()

    def test_events_persisted_before_any_effect_execution(self, tmp_path, clock):
        db = str(tmp_path / "evt.db")
        s1 = OutboxStore(db, clock=clock)
        s1.commit_step("run1", [{"type": "step", "payload": {"i": 1}}], [])
        s1._conn.close()
        s2 = OutboxStore(db, clock=clock)
        assert s2.events_for_run("run1")[0]["payload"] == {"i": 1}
        s2.close()


class TestCommandReceipts:
    def test_replayed_command_is_noop(self, store, clock):
        calls = []

        def create_issue(title):
            calls.append(title)
            return {"issue": 19}

        r1, replayed1 = store.record_command("cmd-1", "delivery", create_issue, "x")
        r2, replayed2 = store.record_command("cmd-1", "delivery", create_issue, "x")
        assert r1 == r2 == {"issue": 19}
        assert (replayed1, replayed2) == (False, True)
        assert calls == ["x"], "fn must run exactly once"

    def test_execute_command_raises_on_replay(self, store):
        store.record_command("cmd-1", "agg", lambda: 7)
        with pytest.raises(ReceiptReplayed) as exc:
            store.execute_command("cmd-1", "agg", lambda: 7)
        assert exc.value.result == 7
        assert store.has_receipt("cmd-1")

    def test_none_result_is_cached_too(self, store):
        r1, replayed1 = store.record_command("cmd-n", "agg", lambda: None)
        r2, replayed2 = store.record_command("cmd-n", "agg", lambda: None)
        assert r1 is None and r2 is None
        assert replayed2 is True


class TestPersistedBackoff:
    def test_failed_effect_waits_out_backoff(self, store, clock):
        (eid,) = store.commit_step("run1", [], [{"node_id": "n1", "action": "a", "payload": {}}])
        store.claim_next()
        store.settle(eid, ok=False, error="rate limited", backoff_seconds=30.0, force=True)
        fx = store.effect(eid)
        assert fx.status == "pending"
        clock.advance(10)
        assert store.claim_next() is None, "backoff must gate re-claim"
        clock.advance(20)
        fx2 = store.claim_next()
        assert fx2.id == eid

    def test_backoff_survives_reopen(self, tmp_path, clock):
        db = str(tmp_path / "backoff.db")
        s1 = OutboxStore(db, clock=clock)
        (eid,) = s1.commit_step("run1", [], [{"node_id": "n", "action": "a", "payload": {}}])
        s1.claim_next()
        s1.settle(eid, ok=False, error="boom", backoff_seconds=120.0, force=True)
        s1._conn.close()
        s2 = OutboxStore(db, clock=clock)
        clock.advance(60)
        assert s2.claim_next() is None, "persisted available_at must survive restart"
        clock.advance(60)
        assert s2.claim_next().id == eid
        s2.close()


class TestReconcile:
    def test_orphaned_run_effects_retire(self, store):
        ids = store.commit_step("lost-run", [], [{"node_id": "n", "action": "a", "payload": {}}])
        store.commit_step("live-run", [], [{"node_id": "n", "action": "a", "payload": {}}])
        report = store.reconcile(orphaned_run_ids=["lost-run"])
        assert isinstance(report, ReconcileReport)
        assert report.retired_effects == 1
        assert store.effect(ids[0]).status == "retired"
        assert store.pending_count() == 1

    def test_expired_lease_requeues_before_retire_scan(self, tmp_path, clock):
        db = str(tmp_path / "rec.db")
        s = OutboxStore(db, clock=clock, lease_seconds=10.0)
        (eid,) = s.commit_step("run1", [], [{"node_id": "n", "action": "a", "payload": {}}])
        s.claim_next()
        clock.advance(11)
        report = s.reconcile(orphaned_run_ids=[])  # run not orphaned
        assert report.requeued_effects == 1
        assert s.effect(eid).status == "pending"
        s.close()


class TestSerialClaim:
    def test_only_one_in_flight_at_a_time(self, store):
        store.commit_step(
            "run1",
            [],
            [
                {"node_id": "n1", "action": "a1", "payload": {}},
                {"node_id": "n2", "action": "a2", "payload": {}},
            ],
        )
        fx1 = store.claim_next()
        fx2 = store.claim_next()
        assert fx1.action != fx2.action
        assert store.claim_next() is None, "all claimed, nothing pending"
        store.settle(fx1.id, ok=True, lease_token=fx1.lease_token)
        store.settle(fx2.id, ok=True, lease_token=fx2.lease_token)
        assert store.pending_count() == 0

    def test_fifo_delivery_order(self, store):
        store.commit_step(
            "run1",
            [],
            [
                {"node_id": "n1", "action": "first", "payload": {}},
                {"node_id": "n1", "action": "second", "payload": {}},
            ],
        )
        first = store.claim_next()
        assert first.action == "first"
        store.settle(first.id, ok=True, lease_token=first.lease_token)
        assert store.claim_next().action == "second"


class TestTriStateSettle:
    def test_unknown_requeues_with_backoff_instead_of_done(self, store, clock):
        # Issue #233 Gap 1: response lost before the external commit —
        # settling done would record a claim the world does not back.
        (eid,) = store.commit_step("run1", [], [{"node_id": "n1", "action": "a", "payload": {}}])
        store.claim_next()
        store.settle(eid, outcome=OUTCOME_UNKNOWN, backoff_seconds=15.0, force=True)
        fx = store.effect(eid)
        assert fx.status == "pending", "unknown outcome must requeue, never mark done"
        assert fx.last_error == "outcome unknown: external effect state not verified"
        clock.advance(5)
        assert store.claim_next() is None, "backoff must gate re-claim"
        clock.advance(10)
        assert store.claim_next().id == eid

    def test_unknown_accepts_explicit_error(self, store):
        (eid,) = store.commit_step("run1", [], [{"node_id": "n", "action": "a", "payload": {}}])
        store.claim_next()
        store.settle(eid, outcome="unknown", error="response lost after fn returned", force=True)
        assert store.effect(eid).last_error == "response lost after fn returned"

    def test_legacy_ok_still_settles_done(self, store):
        (eid,) = store.commit_step("run1", [], [{"node_id": "n", "action": "a", "payload": {}}])
        store.claim_next()
        store.settle(eid, ok=True, force=True)
        assert store.effect(eid).status == "done"

    def test_legacy_failed_still_requeues(self, store):
        (eid,) = store.commit_step("run1", [], [{"node_id": "n", "action": "a", "payload": {}}])
        store.claim_next()
        store.settle(eid, ok=False, error="boom", backoff_seconds=10.0, force=True)
        fx = store.effect(eid)
        assert fx.status == "pending"
        assert fx.last_error == "boom"

    def test_invalid_outcome_rejected(self, store):
        (eid,) = store.commit_step("run1", [], [{"node_id": "n", "action": "a", "payload": {}}])
        store.claim_next()
        with pytest.raises(ValueError):
            store.settle(eid, outcome="maybe")
        with pytest.raises(ValueError):
            store.settle(eid)

    def test_outcome_overrides_ok(self, store):
        (eid,) = store.commit_step("run1", [], [{"node_id": "n", "action": "a", "payload": {}}])
        store.claim_next()
        store.settle(eid, ok=True, outcome="unknown", backoff_seconds=5.0, force=True)
        assert store.effect(eid).status == "pending"


class TestGuardedRedelivery:
    def test_crash_before_settle_does_not_duplicate_external_effect(self, tmp_path, clock):
        # Issue #233 Gap 2 benchmark shape: worker executes the external
        # effect, dies before settle; lease expires, reconcile requeues, a
        # second worker redelivers. With the guarded default posture the
        # fn runs exactly once — the ledger holds one effect.
        db = str(tmp_path / "guarded.db")
        ledger = []
        calls = []

        def external_effect(payload):
            calls.append(payload)
            ledger.append(payload)
            return {"committed": payload}

        s1 = OutboxStore(db, clock=clock)
        (eid,) = s1.commit_step(
            "run1", [], [{"node_id": "n1", "action": "charge", "payload": {"order": 7}}]
        )
        effect = s1.claim_next()
        result, replayed = execute_effect_guarded(s1, effect, external_effect, "payload-1")
        assert replayed is False
        assert result == {"committed": "payload-1"}
        # crash -9: no settle, process gone
        s1._conn.close()

        s2 = OutboxStore(db, clock=clock)
        assert s2.claim_next() is None, "lease still held"
        clock.advance(61)
        assert s2.reconcile().requeued_effects == 1
        effect2 = s2.claim_next()
        assert effect2.id == eid
        result2, replayed2 = execute_effect_guarded(s2, effect2, external_effect, "payload-1")
        assert replayed2 is True, "redelivery must replay the recorded receipt"
        assert result2 == {"committed": "payload-1"}
        assert len(ledger) == 1, "external effect must commit exactly once"
        assert len(calls) == 1
        s2.settle(eid, outcome="ok", lease_token=effect2.lease_token)
        assert s2.effect(eid).status == "done"
        s2.close()

    def test_different_receipt_keys_do_not_cross_dedupe(self, store):
        calls = []

        def fn(tag):
            calls.append(tag)
            return tag

        ids = store.commit_step(
            "run1",
            [],
            [
                {"node_id": "n1", "action": "a1", "payload": {}},
                {"node_id": "n1", "action": "a2", "payload": {}},
            ],
        )
        for eid in ids:
            effect = store.claim_next()
            execute_effect_guarded(store, effect, fn, effect.action)
        assert sorted(calls) == ["a1", "a2"], "distinct effects must each run once"


class TestSettleFencing:
    def test_straggler_cannot_resurrect_retired_row_issue_369(self, tmp_path, clock):
        db = str(tmp_path / "fence1.db")
        s = OutboxStore(db, clock=clock)
        ids = s.commit_step("run-1", [], [{"node_id": "n", "action": "deploy", "payload": {}}])
        fx = s.claim_next()
        assert fx.id == ids[0]
        clock.advance(120)
        report = s.reconcile(orphaned_run_ids=["run-1"])
        assert report.retired_effects == 1
        with pytest.raises(ValueError):
            s.settle(fx.id, ok=False, error="late failure")
        s.settle(fx.id, ok=False, error="late failure", lease_token=fx.lease_token)
        assert s.effect(ids[0]).status == "retired", "fence must block the resurrect"
        s.close()

    def test_stale_owner_cannot_done_reclaimed_row_issue_369(self, tmp_path, clock):
        db = str(tmp_path / "fence2.db")
        s = OutboxStore(db, clock=clock)
        ids = s.commit_step("run-1", [], [{"node_id": "n", "action": "deploy", "payload": {}}])
        fx1 = s.claim_next()
        token1 = fx1.lease_token
        assert token1 is not None
        clock.advance(120)
        s.reconcile()
        fx2 = s.claim_next()
        assert fx2.id == ids[0] and fx2.lease_token != token1
        s.settle(ids[0], ok=True, lease_token=token1)
        assert s.effect(ids[0]).status == "in_flight", "stale lease must not mark DONE"
        s.settle(ids[0], ok=True, lease_token=fx2.lease_token)
        assert s.effect(ids[0]).status == "done"
        s.close()

    def test_settle_without_token_requires_force_issue_421(self, tmp_path, clock):
        db = str(tmp_path / "fence3.db")
        s = OutboxStore(db, clock=clock)
        ids = s.commit_step("run-1", [], [{"node_id": "n", "action": "deploy", "payload": {}}])
        s.reconcile(orphaned_run_ids=["run-1"])
        with pytest.raises(ValueError):
            s.settle(ids[0], ok=True)
        assert s.effect(ids[0]).status == "retired"
        s.close()

    def test_straggler_without_token_cannot_clobber_new_holder_issue_421(self, tmp_path, clock):
        db = str(tmp_path / "fence4.db")
        s = OutboxStore(db, clock=clock)
        ids = s.commit_step("run-1", [], [{"node_id": "n", "action": "deploy", "payload": {}}])
        fx_a = s.claim_next()
        clock.advance(120)
        s.reconcile()
        fx_b = s.claim_next()
        assert fx_b.lease_token != fx_a.lease_token
        # Straggler A settles without a token: now rejected outright —
        # previously it matched status=in_flight and clobbered B's row.
        with pytest.raises(ValueError):
            s.settle(fx_a.id, ok=False, error="straggler")
        assert s.effect(ids[0]).status == "in_flight"
        s.settle(fx_b.id, ok=True, lease_token=fx_b.lease_token)
        assert s.effect(ids[0]).status == "done"
        assert s.claim_next() is None, "no third delivery of completed work"
        s.close()
