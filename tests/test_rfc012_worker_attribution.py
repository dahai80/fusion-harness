import json
import logging
import os

import pytest

from fusion_harness.usage_query import UsageLedger

logger = logging.getLogger(__name__)


def test_agent_name_becomes_source():
    ledger = UsageLedger()
    event = {
        "request_id": "r1",
        "provider": "fusion-mlx",
        "model": "glm-5",
        "metered_tokens": 11,
        "completion_tokens": 3,
        "cached_tokens": 0,
        "raw_tokens": 11,
        "trace_context": {"work_item_id": "WI-1", "dispatch_id": "a1", "agent_name": "worker-x"},
        "tenant_id": "team-t",
    }
    ledger.record_post_llm(event)
    rows = ledger.query(session_id="WI-1")["rows"]
    assert len(rows) == 1
    assert rows[0]["source"] == "agent:worker-x"
    assert rows[0]["tokens_in"] == 8
    assert rows[0]["tokens_out"] == 3
    # tenant_id is stored and filterable via query(tenant_id=...), not returned in rows
    assert ledger.query(session_id="WI-1", tenant_id="team-t")["rows"][0]["source"] == "agent:worker-x"
    assert ledger.query(session_id="WI-1", tenant_id="wrong")["rows"] == []


def test_no_agent_name_keeps_provider_source():
    ledger = UsageLedger()
    event = {
        "request_id": "r2",
        "provider": "fusion-mlx",
        "model": "glm-5",
        "metered_tokens": 11,
        "completion_tokens": 3,
        "cached_tokens": 0,
        "raw_tokens": 11,
        "trace_context": {"work_item_id": "WI-2"},
    }
    ledger.record_post_llm(event)
    rows = ledger.query(session_id="WI-2")["rows"]
    assert rows[0]["source"] == "fusion-mlx"


def test_service_dispatch_post_llm():
    from fusion_harness.service import HarnessService
    svc = HarnessService(socket_path="/tmp/unused-rfc012-test.sock")
    req = json.dumps({
        "jsonrpc": "2.0",
        "id": 1,
        "method": "post_llm",
        "params": {
            "request_id": "r3",
            "provider": "fusion-mlx",
            "model": "glm-5",
            "metered_tokens": 11,
            "completion_tokens": 3,
            "cached_tokens": 0,
            "raw_tokens": 11,
            "trace_context": {"work_item_id": "WI-3", "agent_name": "worker-y"},
            "tenant_id": "team-t",
        },
    }).encode()
    resp = svc.dispatch_line(req)
    assert resp.get("result", {}).get("ok") is True
    assert resp["result"]["event_id"] == "r3"
    # gateway Spool.send decodes ok/event_id at the TOP LEVEL of the ack
    # (rpcResponse in fusion-gateway internal/harness/gate.go) — the
    # JSON-RPC envelope and the legacy fields must both be present.
    assert resp.get("jsonrpc") == "2.0"
    assert resp.get("id") == 1
    assert resp.get("ok") is True
    assert resp.get("event_id") == "r3"
    hello = svc.dispatch_line(json.dumps({
        "jsonrpc": "2.0", "id": 2, "method": "hello", "params": {},
    }).encode())
    assert hello.get("ok") is True
    assert hello.get("protocol")
    assert hello.get("version")
    rows = svc.ledger.query(session_id="WI-3")["rows"]
    assert len(rows) == 1
    assert rows[0]["source"] == "agent:worker-y"
    resp2 = svc.dispatch_line(req)
    assert resp2["result"].get("deduped") is True
    rows = svc.ledger.query(session_id="WI-3")["rows"]
    assert len(rows) == 1


def test_ingest_dispatch_usage_query_returns_jsonrpc_envelope():
    from fusion_harness.uds_ingest import UdsIngestServer
    ledger = UsageLedger()
    ledger.record_post_llm({
        "request_id": "r4",
        "provider": "fusion-mlx",
        "model": "glm-5",
        "metered_tokens": 11,
        "completion_tokens": 3,
        "trace_context": {"work_item_id": "WI-4", "agent_name": "worker-z"},
    })
    srv = UdsIngestServer(socket_path="/tmp/unused-rfc012-ingest.sock", ledger=ledger)
    resp = srv._dispatch_line(json.dumps({
        "jsonrpc": "2.0",
        "id": 7,
        "method": "usage.query",
        "params": {"session_id": "WI-4"},
    }).encode())
    assert resp.get("jsonrpc") == "2.0"
    assert resp.get("id") == 7
    rows = resp["result"]["rows"]
    assert len(rows) == 1
    assert rows[0]["source"] == "agent:worker-z"


def test_second_daemon_on_live_socket_refuses():
    import socket as _socket
    from fusion_harness.service import HarnessService
    sock_path = "/tmp/rfc012-live-test.sock"
    try:
        os.unlink(sock_path)
    except FileNotFoundError:
        pass
    first = HarnessService(socket_path=sock_path)
    first.start()
    try:
        second = HarnessService(socket_path=sock_path)
        try:
            second.start()
            assert False, "second start must refuse on a live socket"
        except RuntimeError as e:
            assert "already in use" in str(e)
        c = _socket.socket(_socket.AF_UNIX, _socket.SOCK_STREAM)
        c.connect(sock_path)
        c.sendall(b'{"jsonrpc":"2.0","id":1,"method":"hello"}\n')
        data = c.recv(4096)
        assert b"fusion-harness" in data
        c.close()
    finally:
        first.stop()
        try:
            os.unlink(sock_path)
        except FileNotFoundError:
            pass


def test_probe_timeout_refuses_startup_and_preserves_socket():
    import socket as _socket
    from unittest.mock import patch
    from fusion_harness.service import HarnessService
    sock_path = "/tmp/rfc012-probe-timeout.sock"
    try:
        os.unlink(sock_path)
    except FileNotFoundError:
        pass
    daemon = HarnessService(socket_path=sock_path)
    daemon.start()
    try:
        slow = HarnessService(socket_path=sock_path)
        real_socket = _socket.socket
        real_connect = _socket.socket.connect

        def slow_connect(self, address):
            if address == sock_path:
                raise _socket.timeout("probe timed out")
            return real_connect(self, address)

        with patch.object(_socket.socket, "connect", slow_connect):
            try:
                slow.start()
                assert False, "probe timeout must refuse startup"
            except RuntimeError as e:
                assert "unresponsive" in str(e) or "already in use" in str(e)
        c = real_socket(_socket.AF_UNIX, _socket.SOCK_STREAM)
        c.settimeout(2)
        c.connect(sock_path)
        c.sendall(b'{"jsonrpc":"2.0","id":1,"method":"hello"}\n')
        data = c.recv(4096)
        assert b"fusion-harness" in data
        c.close()
    finally:
        daemon.stop()
        try:
            os.unlink(sock_path)
        except FileNotFoundError:
            pass


def _rpc(sock_path, payload, timeout=5.0):
    import socket as _socket
    c = _socket.socket(_socket.AF_UNIX, _socket.SOCK_STREAM)
    c.settimeout(timeout)
    c.connect(sock_path)
    c.sendall(json.dumps(payload).encode() + b"\n")
    buf = b""
    while b"\n" not in buf:
        chunk = c.recv(65536)
        if not chunk:
            break
        buf += chunk
    c.close()
    return json.loads(buf.split(b"\n", 1)[0])


def _wait_socket(sock_path, timeout=10.0):
    import socket as _socket
    import time
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            probe = _socket.socket(_socket.AF_UNIX, _socket.SOCK_STREAM)
            probe.settimeout(0.5)
            probe.connect(sock_path)
            probe.close()
            return
        except OSError:
            time.sleep(0.1)
    raise AssertionError("daemon socket never became ready: %s" % sock_path)


def test_daemon_module_lifecycle_and_persistence():
    import signal
    import subprocess
    import sys
    import time
    sock_path = "/tmp/rfc012-daemon-lifecycle.sock"
    db_path = "/tmp/rfc012-daemon-lifecycle.db"
    for p in (sock_path, db_path):
        try:
            os.unlink(p)
        except FileNotFoundError:
            pass
    env = dict(os.environ)
    cmd = [sys.executable, "-m", "fusion_harness.service",
           "--socket", sock_path, "--db", db_path]
    proc = subprocess.Popen(cmd, env=env,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        _wait_socket(sock_path)
        resp = _rpc(sock_path, {
            "jsonrpc": "2.0", "id": 1, "method": "post_llm",
            "params": {
                "request_id": "life-1", "provider": "fusion-mlx",
                "model": "glm-5", "metered_tokens": 7,
                "trace_context": {"work_item_id": "WI-LIFE", "agent_name": "worker-life"},
            },
        })
        assert resp.get("ok") is True, resp
        assert resp.get("event_id") == "life-1"
    finally:
        proc.send_signal(signal.SIGTERM)
        proc.wait(timeout=10)
    assert not os.path.exists(sock_path), "daemon must unlink its socket on exit"
    # restart on the same db: usage survives
    proc2 = subprocess.Popen(cmd, env=env,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        _wait_socket(sock_path)
        resp = _rpc(sock_path, {
            "jsonrpc": "2.0", "id": 2, "method": "usage.query",
            "params": {"session_id": "WI-LIFE"},
        })
        rows = resp["result"]["rows"]
        assert len(rows) == 1, rows
        assert rows[0]["source"] == "agent:worker-life"
        # pre_llm without wired policy answers a pass verdict
        resp = _rpc(sock_path, {
            "jsonrpc": "2.0", "id": 3, "method": "pre_llm",
            "params": {"request_id": "life-2", "budget_tokens": 100},
        })
        assert resp.get("ok") is True, resp
        assert resp.get("verdict") == "pass"
        # pre_llm with a wired policy answers the policy verdict
    finally:
        proc2.send_signal(signal.SIGTERM)
        proc2.wait(timeout=10)


def test_service_pre_llm_dispatch():
    from fusion_harness.service import HarnessService

    class StubPolicy:
        def pre_llm_verdict(self, budget, raw, miss):
            return "deny"

    with_policy = HarnessService(socket_path="/tmp/unused-rfc012-pre.sock",
                                 policy=StubPolicy())
    resp = with_policy.dispatch_line(json.dumps({
        "jsonrpc": "2.0", "id": 5, "method": "pre_llm",
        "params": {"request_id": "p1", "budget_tokens": 10,
                   "raw_tokens": 5, "cache_miss_ratio": 0.1},
    }).encode())
    assert resp.get("ok") is True
    assert resp.get("verdict") == "deny"

    without = HarnessService(socket_path="/tmp/unused-rfc012-pre2.sock")
    resp = without.dispatch_line(json.dumps({
        "jsonrpc": "2.0", "id": 6, "method": "pre_llm", "params": {},
    }).encode())
    assert resp.get("ok") is True
    assert resp.get("verdict") == "pass"
