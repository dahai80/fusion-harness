"""Issue #338 tests: UDS ingest server — hello handshake, post_llm ack,
dedup on replay, batch flush to usage.db."""

import json
import socket
import tempfile
import time


from fusion_harness.uds_ingest import UdsIngestServer
from fusion_harness.usage_query import UsageLedger


def _event(request_id, metered=1000, cached=100):
    return {
        "request_id": request_id,
        "provider": "mlx",
        "model": "qwen3.5-4b-4bit",
        "metered_tokens": metered,
        "raw_tokens": metered + 50,
        "cached_tokens": cached,
        "generation_duration_ms": 200,
        "trace_context": {"work_item_id": "W1", "dispatch_id": "d1"},
    }


class UdsClient:
    def __init__(self, path):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(5.0)
        self.sock.connect(path)

    def call(self, method, params=None, msg_id=1):
        msg = {"jsonrpc": "2.0", "method": method, "params": params or {}, "id": msg_id}
        self.sock.sendall(json.dumps(msg).encode("utf-8") + b"\n")
        data = b""
        while not data.endswith(b"\n"):
            data += self.sock.recv(4096)
        return json.loads(data.decode("utf-8"))

    def close(self):
        self.sock.close()


def test_hello_handshake():
    path = tempfile.mkdtemp() + "/ingest.sock"
    server = UdsIngestServer(path)
    server.start()
    time.sleep(0.2)
    client = UdsClient(path)
    resp = client.call("hello", {"protocol": "fusion-telemetry"})
    assert resp["ok"] and resp["version"] == "1.0"
    assert "post_llm" in resp["capabilities"]
    client.close()
    server.stop()


def test_post_llm_ack_and_dedup():
    path = tempfile.mkdtemp() + "/ingest.sock"
    ledger = UsageLedger()
    server = UdsIngestServer(path, ledger=ledger)
    server.start()
    time.sleep(0.2)
    client = UdsClient(path)
    r1 = client.call("post_llm", _event("req-1"), msg_id=1)
    assert r1["ok"] and r1["event_id"] == "req-1" and r1["deduped"] is False
    r2 = client.call("post_llm", _event("req-1"), msg_id=2)
    assert r2["deduped"] is True, "duplicate event_id deduplicated on replay"
    assert server.stats.received == 2 and server.stats.deduped == 1
    client.close()
    server.stop()


def test_batch_flush_to_usage_db():
    path = tempfile.mkdtemp() + "/ingest.sock"
    db_path = tempfile.mkdtemp() + "/usage.db"
    ledger = UsageLedger(db_path)
    server = UdsIngestServer(path, ledger=ledger, batch_size=3)
    server.start()
    time.sleep(0.2)
    client = UdsClient(path)
    for i in range(3):
        client.call("post_llm", _event("req-%d" % i), msg_id=i)
    time.sleep(0.3)
    out = ledger.query()
    assert len(out["rows"]) == 3, "batch of 3 flushed to usage.db"
    assert server.stats.flushed == 3
    client.close()
    server.stop()
    ledger.close()


def test_interval_flush():
    path = tempfile.mkdtemp() + "/ingest.sock"
    ledger = UsageLedger()
    server = UdsIngestServer(path, ledger=ledger, batch_size=100, flush_interval_sec=0.3)
    server.start()
    time.sleep(0.2)
    client = UdsClient(path)
    client.call("post_llm", _event("req-x"))
    time.sleep(0.6)
    assert len(ledger.query()["rows"]) == 1, "interval flush wrote the event"
    client.close()
    server.stop()


def test_missing_request_id_rejected():
    path = tempfile.mkdtemp() + "/ingest.sock"
    server = UdsIngestServer(path)
    result = server.ingest_post_llm({"model": "m"})
    assert result["ok"] is False and "missing" in result["error"]


def test_pre_llm_policy_wired():
    from fusion_harness.gate_rpc import HarnessPolicy

    path = tempfile.mkdtemp() + "/ingest.sock"
    policy = HarnessPolicy.from_dict({"pre_llm": {"max_budget_tokens": 500}})
    server = UdsIngestServer(path, policy=policy)
    server.start()
    time.sleep(0.2)
    client = UdsClient(path)
    ok = client.call("pre_llm", {"budget_tokens": 100, "raw_tokens": 0, "cache_miss_ratio": 0})
    assert ok["ok"] and ok["verdict"] == "pass"
    blocked = client.call(
        "pre_llm", {"budget_tokens": 9999, "raw_tokens": 0, "cache_miss_ratio": 0}, msg_id=2
    )
    assert blocked["verdict"] == "block", "policy max_budget_tokens enforced via #318"
    client.close()
    server.stop()


def test_dedup_durable_across_restart():
    db_path = tempfile.mkdtemp() + "/usage.db"
    ledger = UsageLedger(db_path)
    ledger.record_post_llm(_event("req-durable"))
    assert len(ledger.query()["rows"]) == 1
    ledger.close()

    reopened = UsageLedger(db_path)
    inserted = reopened.record_post_llm(_event("req-durable"))
    assert inserted is False, "durable dedup: replayed request_id not re-inserted"
    assert len(reopened.query()["rows"]) == 1
    reopened.close()


def test_flush_failure_requeues_not_lost_issue_373():
    class FlakyLedger:
        def __init__(self):
            self.calls = 0
            self.written = []

        def record_post_llm(self, payload):
            self.calls += 1
            if self.calls == 1:
                raise RuntimeError("transient ledger failure")
            self.written.append(payload.get("request_id"))

    server = UdsIngestServer(tempfile.mkdtemp() + "/ingest.sock", ledger=FlakyLedger())
    r1 = server.ingest_post_llm(_event("req-flaky"))
    assert r1["ok"] and r1["deduped"] is False
    assert server.flush() == 0, "failed write counted as written"

    # Replay while the event is still requeued: must NOT be acked as deduped
    # (the ledger never got it — acking ok/deduped would hide the loss).
    r2 = server.ingest_post_llm(_event("req-flaky"))
    assert r2["deduped"] is False, "failed event un-seen after write failure"
    assert server.stats.deduped == 0

    # Next flush retries the requeued payload (plus the replay's copy —
    # at-least-once; the ledger's INSERT OR IGNORE absorbs the double-write).
    assert server.flush() == 2
    assert server.ledger.written == ["req-flaky", "req-flaky"]
    # Now a replay is a real dedup.
    r3 = server.ingest_post_llm(_event("req-flaky"))
    assert r3["deduped"] is True


def test_two_distinct_events_same_turn_both_reach_ledger():
    # Issue #400 item 1 (ingest side): two distinct per-call settlement ids
    # must both be buffered and flushed — dedup only fires on true replays.
    import tempfile

    db_path = tempfile.mkdtemp() + "/usage.db"
    ledger = UsageLedger(db_path)
    server = UdsIngestServer(
        socket_path=tempfile.mkdtemp() + "/x.sock", ledger=ledger, batch_size=8
    )

    def _call(rid, metered):
        ev = _event(rid, metered=metered)
        ev["completion_tokens"] = 0
        return server.ingest_post_llm(ev)

    r1 = _call("turn-1-1-aaaa", 12)
    r2 = _call("turn-1-2-bbbb", 24)
    assert r1["deduped"] is False and r2["deduped"] is False
    assert server.stats.deduped == 0
    assert server.flush() == 2, "both events flushed to the ledger"
    assert ledger.query()["rows"], "flush wrote both rows"
    tokens_in = sorted(row["tokens_in"] for row in ledger.query()["rows"])
    assert tokens_in == [12, 24]
    ledger.close()
