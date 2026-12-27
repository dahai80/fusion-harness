from fusion_harness.inbox import EventInbox


def _fill(inbox, n, source="webhook"):
    return [inbox.submit(source, {"i": i}) for i in range(n)]


def test_submit_and_claim_roundtrip(tmp_path):
    inbox = EventInbox(str(tmp_path / "inbox.db"))
    ids = _fill(inbox, 3)
    batch = inbox.claim_batch(worker="w1")
    assert [e.event_id for e in batch] == ids
    assert all(e.status == "claimed" for e in batch)
    assert batch[0].payload == {"i": 0}
    assert batch[0].source == "webhook"
    assert batch[0].attempts == 1
    assert inbox.pending_count() == 0


def test_dedup_key_prevents_duplicate_active_event(tmp_path):
    inbox = EventInbox(str(tmp_path / "inbox.db"))
    first = inbox.submit("webhook", {"a": 1}, dedup_key="evt-42")
    again = inbox.submit("webhook", {"a": 1}, dedup_key="evt-42")
    assert first == again
    assert inbox.pending_count() == 1
    inbox.complete(first)
    third = inbox.submit("webhook", {"a": 1}, dedup_key="evt-42")
    assert third != first
    assert inbox.pending_count() == 1


def test_claim_respects_limit(tmp_path):
    inbox = EventInbox(str(tmp_path / "inbox.db"))
    _fill(inbox, 5)
    batch = inbox.claim_batch(limit=2, worker="w1")
    assert len(batch) == 2
    assert inbox.pending_count() == 3


def test_reclaim_stale_returns_expired_claims_to_pending(tmp_path):
    inbox = EventInbox(str(tmp_path / "inbox.db"))
    _fill(inbox, 2)
    inbox.claim_batch(worker="w1")
    assert inbox.pending_count() == 0
    reclaimed = inbox.reclaim_stale(older_than_s=0.0)
    assert reclaimed == 2
    assert inbox.pending_count() == 2
    again = inbox.claim_batch(worker="w2")
    assert all(e.attempts == 2 for e in again)


def test_complete_and_fail_are_terminal(tmp_path):
    inbox = EventInbox(str(tmp_path / "inbox.db"))
    ids = _fill(inbox, 2)
    inbox.claim_batch(worker="w1")
    inbox.complete(ids[0])
    inbox.fail(ids[1], error="boom")
    assert inbox.claim_batch(worker="w1") == []
    assert inbox.get(ids[0]).status == "done"
    failed = inbox.get(ids[1])
    assert failed.status == "failed"
    assert failed.last_error == "boom"


def test_persistence_across_instances(tmp_path):
    path = str(tmp_path / "inbox.db")
    inbox = EventInbox(path)
    ids = _fill(inbox, 2)
    reopened = EventInbox(path)
    batch = reopened.claim_batch(worker="w1")
    assert [e.event_id for e in batch] == ids
    reopened.complete(ids[0])
    assert reopened.get(ids[0]).status == "done"


def test_dedup_key_none_allows_duplicates(tmp_path):
    inbox = EventInbox(str(tmp_path / "inbox.db"))
    a = inbox.submit("s", {"x": 1})
    b = inbox.submit("s", {"x": 1})
    assert a != b
    assert inbox.pending_count() == 2
