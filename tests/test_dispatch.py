"""Dispatch policy layer over the transactional outbox.

Always-on guide primitive 5: the outbox needs a dispatcher that decides
when/how to deliver — rate limiting and merging. Retry already lives in
settle() persisted backoff; the dispatcher adds:
- admission-controlled drain: at most max_per_window deliveries per
  window_s, budget counted from DURABLE state (done rows in the window),
  so the limit holds across process restarts
- merge: claimed effects sharing (node_id, action) are handed to deliver
  as one batch and settled together
- deliver outcomes map onto the tri-state settle contract

Runner: pytest tests/test_dispatch.py
"""

from __future__ import annotations

from pathlib import Path

import pytest

from fusion_harness import OutboxStore
from fusion_harness.dispatch import DispatchReport, Dispatcher


class FakeClock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t

    def advance(self, seconds: float) -> None:
        self.t += seconds


@pytest.fixture()
def clock():
    return FakeClock()


@pytest.fixture()
def store(tmp_path: Path, clock):
    s = OutboxStore(str(tmp_path / "outbox.db"), clock=clock)
    yield s
    s.close()


def _commit(store, run_id, node_id, action, payload=None):
    return store.commit_step(
        run_id,
        [],
        [{"node_id": node_id, "action": action, "payload": payload or {}}],
    )


class TestDispatchReport:
    def test_report_shape(self):
        r = DispatchReport(batches=0, delivered=0, failed=0, unknown=0)
        assert r.batches == 0 and r.delivered == 0


class TestDrainDelivers:
    def test_single_effect_delivered_and_settled_done(self, store, clock):
        _commit(store, "run-1", "mailer", "send", {"to": "x"})
        seen = []

        def deliver(batch):
            seen.append(list(batch))
            return "ok"

        report = Dispatcher(store).drain(deliver)
        assert seen and seen[0][0].action == "send"
        assert report.delivered == 1 and report.batches == 1
        assert store.effects_for_run("run-1")[0].status == "done"

    def test_empty_outbox_returns_zero_report(self, store):
        report = Dispatcher(store).drain(lambda batch: "ok")
        assert report == DispatchReport(batches=0, delivered=0, failed=0, unknown=0)


class TestMerging:
    def test_same_node_action_merge_into_one_batch(self, store, clock):
        _commit(store, "run-1", "mailer", "send", {"n": 1})
        _commit(store, "run-2", "mailer", "send", {"n": 2})
        seen = []

        def deliver(batch):
            seen.append(list(batch))
            return "ok"

        report = Dispatcher(store).drain(deliver)
        assert len(seen) == 1 and len(seen[0]) == 2
        assert report.batches == 1 and report.delivered == 2
        statuses = [e.status for e in store.effects_for_run("run-1")]
        statuses += [e.status for e in store.effects_for_run("run-2")]
        assert statuses == ["done", "done"]

    def test_different_actions_not_merged(self, store, clock):
        _commit(store, "run-1", "mailer", "send")
        _commit(store, "run-2", "mailer", "audit")
        seen = []

        def deliver(batch):
            seen.append([e.action for e in batch])
            return "ok"

        Dispatcher(store).drain(deliver)
        assert len(seen) == 2
        assert all(len(b) == 1 for b in seen)


class TestRateLimit:
    def test_budget_caps_deliveries_per_window(self, store, clock):
        for i in range(5):
            _commit(store, f"run-{i}", "mailer", "send", {"i": i})
        report = Dispatcher(store, max_per_window=2).drain(lambda b: "ok")
        assert report.batches == 1 and report.delivered == 2
        assert store.pending_count() == 3

    def test_budget_counts_done_rows_from_durable_state(self, store, clock):
        _commit(store, "run-old", "mailer", "send")
        Dispatcher(store, max_per_window=2, window_s=60.0).drain(lambda b: "ok")
        assert store.pending_count() == 0
        # Three more arrive inside the same window: only 1 delivery left.
        for i in range(3):
            _commit(store, f"run-new-{i}", "mailer", "send")
        report = Dispatcher(store, max_per_window=2, window_s=60.0).drain(
            lambda b: "ok"
        )
        assert report.batches == 1
        assert store.pending_count() == 2

    def test_window_slide_frees_budget(self, store, clock):
        for i in range(3):
            _commit(store, f"run-{i}", "mailer", "send")
        Dispatcher(store, max_per_window=2, window_s=60.0).drain(lambda b: "ok")
        assert store.pending_count() == 1
        clock.advance(61.0)
        report = Dispatcher(store, max_per_window=2, window_s=60.0).drain(
            lambda b: "ok"
        )
        assert report.batches == 1 and store.pending_count() == 0


class TestOutcomes:
    def test_deliver_failure_requeues_with_backoff(self, store, clock):
        _commit(store, "run-1", "mailer", "send")

        def deliver(batch):
            raise RuntimeError("smtp down")

        report = Dispatcher(store).drain(deliver)
        assert report.failed == 1
        eff = store.effects_for_run("run-1")[0]
        assert eff.status == "pending"
        assert eff.available_at > clock()

    def test_deliver_unknown_requeues(self, store, clock):
        _commit(store, "run-1", "mailer", "send")
        report = Dispatcher(store).drain(lambda b: "unknown")
        assert report.unknown == 1
        eff = store.effects_for_run("run-1")[0]
        assert eff.status == "pending"
        assert eff.available_at > clock()

    def test_merged_batch_failure_settles_all_members(self, store, clock):
        _commit(store, "run-1", "mailer", "send", {"n": 1})
        _commit(store, "run-2", "mailer", "send", {"n": 2})
        report = Dispatcher(store).drain(lambda b: "unknown")
        assert report.unknown == 2
        statuses = [e.status for e in store.effects_for_run("run-1")]
        statuses += [e.status for e in store.effects_for_run("run-2")]
        assert statuses == ["pending", "pending"]
