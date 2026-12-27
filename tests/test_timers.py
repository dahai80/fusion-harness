import time

from fusion_harness.inbox import EventInbox
from fusion_harness.timers import TimerStore


def test_one_shot_timer_fires_into_inbox(tmp_path):
    inbox = EventInbox(str(tmp_path / "inbox.db"))
    store = TimerStore(str(tmp_path / "timers.db"))
    tid = store.schedule("followup", {"task": "report"}, delay_s=5.0)
    now = time.time()
    assert store.poll_and_submit(inbox, now=now) == 0
    assert inbox.pending_count() == 0
    assert store.poll_and_submit(inbox, now=now + 6.0) == 1
    event = inbox.claim_batch(worker="w1")[0]
    assert event.source == "timer"
    assert event.payload["timer_id"] == tid
    assert event.payload["timer_source"] == "followup"
    assert event.payload["timer_payload"] == {"task": "report"}
    assert event.payload["kind"] == "once"
    assert event.payload["fire_count"] == 1
    assert store.get(tid).status == "fired"


def test_due_at_scheduling(tmp_path):
    store = TimerStore(str(tmp_path / "timers.db"))
    due = time.time() + 100.0
    tid = store.schedule("tick", {}, due_at=due)
    assert store.get(tid).due_at == due
    assert store.due_timers(now=time.time()) == []
    assert [t.timer_id for t in store.due_timers(now=due + 1)] == [tid]


def test_recurring_timer_fires_repeatedly(tmp_path):
    inbox = EventInbox(str(tmp_path / "inbox.db"))
    store = TimerStore(str(tmp_path / "timers.db"))
    tid = store.schedule("reminder", {"n": 1}, interval_s=60.0)
    now = time.time()
    assert store.poll_and_submit(inbox, now=now + 61.0) == 1
    assert store.poll_and_submit(inbox, now=now + 62.0) == 0
    assert store.poll_and_submit(inbox, now=now + 122.0) == 1
    timer = store.get(tid)
    assert timer.status == "active"
    assert timer.fire_count == 2
    assert timer.due_at > now + 122.0
    dedup_keys = set()
    for event in inbox.claim_batch(limit=10):
        dedup_keys.add(event.dedup_key)
    assert len(dedup_keys) == 2


def test_recurring_timer_skips_missed_slots_after_downtime(tmp_path):
    inbox = EventInbox(str(tmp_path / "inbox.db"))
    store = TimerStore(str(tmp_path / "timers.db"))
    tid = store.schedule("reminder", {}, interval_s=10.0)
    now = time.time()
    store.poll_and_submit(inbox, now=now + 300.0)
    timer = store.get(tid)
    assert timer.fire_count == 1
    assert timer.due_at >= now + 300.0


def test_cancelled_timer_never_fires(tmp_path):
    inbox = EventInbox(str(tmp_path / "inbox.db"))
    store = TimerStore(str(tmp_path / "timers.db"))
    tid = store.schedule("x", {}, delay_s=1.0)
    assert store.cancel(tid) is True
    assert store.cancel(tid) is False
    assert store.cancel("timer_missing") is False
    assert store.poll_and_submit(inbox, now=time.time() + 99.0) == 0
    assert store.get(tid).status == "cancelled"


def test_timers_survive_restart(tmp_path):
    path = str(tmp_path / "timers.db")
    store = TimerStore(path)
    tid = store.schedule("followup", {"a": 1}, delay_s=5.0)
    store.close()
    reopened = TimerStore(path)
    inbox = EventInbox(str(tmp_path / "inbox.db"))
    assert reopened.poll_and_submit(inbox, now=time.time() + 6.0) == 1
    assert reopened.get(tid).status == "fired"


def test_schedule_validation(tmp_path):
    store = TimerStore(str(tmp_path / "timers.db"))
    now = time.time()
    import pytest

    with pytest.raises(ValueError):
        store.schedule("x", {})
    with pytest.raises(ValueError):
        store.schedule("x", {}, delay_s=1.0, interval_s=2.0)
    with pytest.raises(ValueError):
        store.schedule("x", {}, delay_s=1.0, due_at=now + 5.0)
    with pytest.raises(ValueError):
        store.schedule("x", {}, delay_s=-1.0)
    with pytest.raises(ValueError):
        store.schedule("x", {}, interval_s=0.0)
    with pytest.raises(ValueError):
        store.schedule("x", {}, due_at=now - 5.0)


def test_poll_and_submit_reports_inbox_failures_as_timer_errors(tmp_path):
    # A submit that raises must not silently consume the timer: the store
    # logs and leaves it due so the next poll retries.
    class _BrokenInbox:
        def submit(self, source, payload, dedup_key=None):
            raise RuntimeError("disk full")

    store = TimerStore(str(tmp_path / "timers.db"))
    tid = store.schedule("followup", {}, delay_s=1.0)
    assert store.poll_and_submit(_BrokenInbox(), now=time.time() + 9.0) == 0
    assert store.get(tid).status == "active"
