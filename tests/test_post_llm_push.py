"""Issue #317 tests: post_llm event push — payload contract, subscriber
TTL, never-raises dispatch, spool + ordered replay."""

import json
import socket
import tempfile
import threading
import time

import pytest

from fusion_harness.post_llm_push import (
    PostLlmDispatcher,
    PostLlmPushError,
    build_post_llm_event,
)
from fusion_harness.telemetry_spool import TelemetrySpool


def _event(**kw):
    defaults = dict(
        request_id="r1",
        provider="mlx",
        model="qwen3.5-4b-4bit",
        metered_tokens=1000,
        raw_tokens=1100,
        cached_tokens=100,
        generation_duration_ms=1500,
    )
    defaults.update(kw)
    return build_post_llm_event(**defaults)


class UdsListener(threading.Thread):
    """Tiny UDS JSON-RPC listener capturing notifications."""

    def __init__(self, path):
        super().__init__(daemon=True)
        self.path = path
        self.received = []
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.bind(path)
        self.sock.listen(2)
        self._stop = False
        self.start()

    def run(self):
        self.sock.settimeout(0.5)
        while not self._stop:
            try:
                conn, _ = self.sock.accept()
                data = b""
                while not data.endswith(b"\n"):
                    chunk = conn.recv(4096)
                    if not chunk:
                        break
                    data += chunk
                conn.close()
                if data:
                    self.received.append(json.loads(data.decode("utf-8")))
            except socket.timeout:
                continue

    def stop(self):
        self._stop = True
        self.sock.close()


def _wait_received(listener, count, timeout_sec=5.0):
    """Poll until the listener thread has captured `count` notifications.
    Delivery is a synchronous send, but capture happens on the listener
    thread, so an immediate assertion after dispatch races the accept/recv
    loop (observed as a flaky 0 == 1 on listener_a.received)."""
    deadline = time.time() + timeout_sec
    while len(listener.received) < count:
        if time.time() > deadline:
            return False
        time.sleep(0.05)
    return True


def test_event_payload_contract():
    event = _event(
        abort=True,
        error="budget_exceeded",
        trace_context={
            "work_item_id": "W1",
            "dispatch_id": "d9",
            "brain_mode": "think",
            "agent_name": "a1",
        },
    )
    payload = event.to_payload()
    assert payload["request_id"] == "r1" and payload["provider"] == "mlx"
    assert payload["metered_tokens"] == 1000 and payload["cached_tokens"] == 100
    assert payload["generation_duration_ms"] == 1500
    assert payload["abort"] is True and payload["error"] == "budget_exceeded"
    assert payload["trace_context"]["work_item_id"] == "W1"


def test_event_validation():
    with pytest.raises(PostLlmPushError):
        build_post_llm_event("", "mlx", "m", 0, 0, 0, 0)
    with pytest.raises(PostLlmPushError):
        _event(metered_tokens=-1)


def test_dispatch_pushes_to_live_subscriber():
    tmp = tempfile.mkdtemp()
    listener = UdsListener(tmp + "/s.sock")
    dispatcher = PostLlmDispatcher()
    dispatcher.subscribe(tmp + "/s.sock")
    result = dispatcher.dispatch(_event())
    assert result["pushed"] == [tmp + "/s.sock"] and result["spooled"] is False
    deadline = 5
    while not listener.received and deadline > 0:
        import time

        time.sleep(0.1)
        deadline -= 1
    listener.stop()
    assert listener.received, "subscriber got the notification"
    notification = listener.received[0]
    assert notification["method"] == "post_llm"
    assert notification["params"]["request_id"] == "r1"
    assert notification["jsonrpc"] == "2.0"


def test_dead_subscriber_spools_never_raises():
    tmp = tempfile.mkdtemp()
    spool = TelemetrySpool(tmp + "/spool.db")
    dispatcher = PostLlmDispatcher(spool=spool, push_timeout_sec=0.1)
    dispatcher.subscribe(tmp + "/nonexistent.sock")
    result = dispatcher.dispatch(_event())
    assert result["pushed"] == [] and result["spooled"] is True, (
        "dead subscriber -> spooled, no raise"
    )
    assert spool.size() == 1
    spool.close()


def test_subscriber_ttl_expiry():
    dispatcher = PostLlmDispatcher(subscriber_ttl_sec=100.0)
    dispatcher.subscribe("/tmp/a.sock", now=1000.0)
    dispatcher.subscribe("/tmp/b.sock", now=1000.0)
    dispatcher.touch("/tmp/b.sock", now=1050.0)
    expired = dispatcher.prune_expired(now=1101.0)
    assert expired == ["/tmp/a.sock"], "idle subscriber pruned, heartbeat keeps the other"
    assert dispatcher.subscriber_count() == 1


def test_replay_in_order_after_subscriber_returns():
    tmp = tempfile.mkdtemp()
    spool = TelemetrySpool(tmp + "/spool.db")
    dispatcher = PostLlmDispatcher(spool=spool, push_timeout_sec=0.1)
    dispatcher.subscribe(tmp + "/dead.sock")
    dispatcher.dispatch(_event(request_id="r1"))
    dispatcher.dispatch(_event(request_id="r2"))
    assert spool.size() == 2
    # Subscriber comes back on a NEW endpoint; drop the dead one.
    dispatcher.unsubscribe(tmp + "/dead.sock")
    listener = UdsListener(tmp + "/live.sock")
    dispatcher.subscribe(tmp + "/live.sock")
    replayed = dispatcher.replay()
    import time

    deadline = 20
    while len(listener.received) < 2 and deadline > 0:
        time.sleep(0.1)
        deadline -= 1
    listener.stop()
    assert replayed == 2 and spool.size() == 0
    ids = [n["params"]["request_id"] for n in listener.received]
    assert ids == ["r1", "r2"], "ordered replay preserves event sequence"


def test_no_spool_configured_does_not_raise():
    dispatcher = PostLlmDispatcher(spool=None, push_timeout_sec=0.1)
    dispatcher.subscribe("/tmp/nope.sock")
    result = dispatcher.dispatch(_event())
    assert result["spooled"] is False, "no spool -> event dropped, no crash"


def test_replay_with_no_subscribers_leaves_spool_untouched():
    # Issue #400 item 2: replay with zero subscribers must not acknowledge
    # undelivered events — they stay on disk for the returning subscriber.
    tmp = tempfile.mkdtemp()
    spool = TelemetrySpool(tmp + "/spool.db")
    dispatcher = PostLlmDispatcher(spool=spool, push_timeout_sec=0.1)
    dispatcher.subscribe(tmp + "/dead.sock")
    dispatcher.dispatch(_event(request_id="r1"))
    dispatcher.unsubscribe(tmp + "/dead.sock")
    assert spool.size() == 1
    assert dispatcher.replay() == 0
    assert spool.size() == 1, "undelivered event must remain spooled"
    listener = UdsListener(tmp + "/live.sock")
    dispatcher.subscribe(tmp + "/live.sock")
    replayed = dispatcher.replay()
    deadline = 20
    while not listener.received and deadline > 0:
        time.sleep(0.1)
        deadline -= 1
    listener.stop()
    assert replayed == 1 and spool.size() == 0
    assert listener.received[0]["params"]["request_id"] == "r1"


def test_partial_fanout_replay_skips_already_delivered():
    # Issue #400 item 3: replay must not resend the event body to an
    # endpoint that already received it during initial dispatch.
    tmp = tempfile.mkdtemp()
    spool = TelemetrySpool(tmp + "/spool.db")
    listener_a = UdsListener(tmp + "/a.sock")
    dispatcher = PostLlmDispatcher(spool=spool, push_timeout_sec=0.1)
    dispatcher.subscribe(tmp + "/a.sock")
    dispatcher.subscribe(tmp + "/b.sock")
    dispatcher.dispatch(_event(request_id="r1"))
    assert spool.size() == 1
    assert _wait_received(listener_a, 1)
    a_after_dispatch = len(listener_a.received)
    assert a_after_dispatch == 1
    listener_b = UdsListener(tmp + "/b.sock")
    replayed = dispatcher.replay()
    deadline = 50
    while not listener_b.received and deadline > 0:
        time.sleep(0.1)
        deadline -= 1
    listener_a.stop()
    listener_b.stop()
    assert replayed == 1 and spool.size() == 0
    assert len(listener_a.received) == a_after_dispatch, "no duplicate to live endpoint"
    assert len(listener_b.received) == 1
    assert listener_b.received[0]["params"]["request_id"] == "r1"


def test_partial_fanout_persists_delivery_progress_across_failed_replays():
    # Issue #400 item 3: a replay that still fails one endpoint records the
    # successes so later replays keep skipping the delivered endpoint.
    tmp = tempfile.mkdtemp()
    spool = TelemetrySpool(tmp + "/spool.db")
    listener_a = UdsListener(tmp + "/a.sock")
    dispatcher = PostLlmDispatcher(spool=spool, push_timeout_sec=0.1)
    dispatcher.subscribe(tmp + "/a.sock")
    dispatcher.subscribe(tmp + "/b.sock")
    dispatcher.dispatch(_event(request_id="r1"))
    assert _wait_received(listener_a, 1)
    a_after_dispatch = len(listener_a.received)
    assert a_after_dispatch == 1
    assert dispatcher.replay() == 0
    assert spool.size() == 1, "still-undelivered endpoint keeps the event spooled"
    assert len(listener_a.received) == a_after_dispatch, "no duplicate on failed replay"
    row = spool.conn.execute("SELECT body_bytes FROM telemetry_spool").fetchone()
    stored = json.loads(bytes(row[0]))
    assert stored["delivered"] == sorted([tmp + "/a.sock"]), "progress recorded"
    # Release the nack backoff to simulate the next retry window.
    spool.conn.execute("UPDATE telemetry_spool SET next_retry_at = 0")
    spool.conn.commit()
    listener_b = UdsListener(tmp + "/b.sock")
    assert dispatcher.replay() == 1
    deadline = 50
    while not listener_b.received and deadline > 0:
        time.sleep(0.1)
        deadline -= 1
    listener_a.stop()
    listener_b.stop()
    assert spool.size() == 0
    assert len(listener_a.received) == a_after_dispatch
    assert len(listener_b.received) == 1


def test_distinct_dispatches_never_share_one_spool_row():
    # Issue #400 item 1 (spool side): two dispatches with the same
    # request_id must both survive — the spool key is unique per dispatch.
    tmp = tempfile.mkdtemp()
    spool = TelemetrySpool(tmp + "/spool.db")
    dispatcher = PostLlmDispatcher(spool=spool, push_timeout_sec=0.1)
    dispatcher.subscribe(tmp + "/dead.sock")
    dispatcher.dispatch(_event(request_id="same-id", metered_tokens=12))
    dispatcher.dispatch(_event(request_id="same-id", metered_tokens=24))
    assert spool.size() == 2, "second dispatch must not overwrite the first"
    metered = sorted(json.loads(bytes(b))["event"]["metered_tokens"] for _, b in spool.due())
    assert metered == [12, 24]
    spool.close()
