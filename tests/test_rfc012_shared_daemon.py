"""RFC-012 issue #416: shared harness UDS daemon production contract.

Real-socket integration: the Gateway event shape goes in over the wire,
replays are deduped durably, and the Console usage.query shape reads the
same ledger — including across a daemon restart.
"""

import json
import os
import tempfile

import pytest

from fusion_harness.service import start_unix_server
from fusion_harness.usage_query import UsageLedger

GATEWAY_EVENT = {
    "request_id": "gw-req-1",
    "provider": "fusion-mlx",
    "model": "glm-5",
    "metered_tokens": 11,
    "completion_tokens": 3,
    "cached_tokens": 0,
    "raw_tokens": 11,
    "trace_context": {"work_item_id": "WI-CONTRACT", "agent_name": "worker-y"},
    "tenant_id": "team-t",
}


def _rpc(method, params=None, msg_id=1):
    req = {"jsonrpc": "2.0", "id": msg_id, "method": method}
    if params is not None:
        req["params"] = params
    return json.dumps(req).encode() + b"\n"


def _roundtrip(sock_path, line):
    import socket

    c = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    c.settimeout(5)
    c.connect(sock_path)
    try:
        c.sendall(line)
        buf = b""
        while b"\n" not in buf:
            chunk = c.recv(65536)
            if not chunk:
                break
            buf += chunk
        return json.loads(buf.split(b"\n", 1)[0].decode())
    finally:
        c.close()


@pytest.fixture
def daemon(tmp_path):
    # macOS caps UNIX socket paths at 104 chars — pytest tmp_path alone can
    # exceed that, so the socket lives in a short /tmp dir while the durable
    # ledger stays in tmp_path.
    short_dir = tempfile.mkdtemp(prefix="fh-uds-")
    ledger_path = str(tmp_path / "usage.sqlite3")
    sock_path = os.path.join(short_dir, "s.sock")
    ledger = UsageLedger(ledger_path)
    server = start_unix_server(socket_path=sock_path, ledger=ledger)
    server._test_sock_path = sock_path
    server._test_ledger_path = ledger_path
    server._test_short_dir = short_dir
    yield server
    server.stop()
    for stale in (sock_path, sock_path + ".tmp"):
        try:
            os.unlink(stale)
        except FileNotFoundError:
            pass
    os.rmdir(short_dir)


def test_gateway_post_llm_replay_then_console_query_over_real_socket(daemon):
    sock_path = daemon._test_sock_path
    hello = _roundtrip(sock_path, _rpc("hello"))
    assert hello["result"]["ok"] is True

    resp = _roundtrip(sock_path, _rpc("post_llm", GATEWAY_EVENT))
    assert resp["result"]["ok"] is True and resp["result"]["deduped"] is False

    replay = _roundtrip(sock_path, _rpc("post_llm", GATEWAY_EVENT, msg_id=2))
    assert replay["result"]["deduped"] is True

    query = _roundtrip(sock_path, _rpc("usage.query", {"session_id": "WI-CONTRACT"}, msg_id=3))
    rows = query["result"]["rows"]
    assert len(rows) == 1, "replay must not create a second durable row"
    assert rows[0]["session_id"] == "WI-CONTRACT"
    assert rows[0]["source"] == "agent:worker-y"
    assert query["result"]["total"]["tokens_in"] == 8

    again = _roundtrip(sock_path, _rpc("post_llm", GATEWAY_EVENT, msg_id=4))
    assert again["result"]["deduped"] is True
    final = _roundtrip(sock_path, _rpc("usage.query", {"session_id": "WI-CONTRACT"}, msg_id=5))
    assert len(final["result"]["rows"]) == 1


def test_daemon_restart_dedupes_against_durable_ledger(daemon, tmp_path):
    sock_path = daemon._test_sock_path
    ledger_path = daemon._test_ledger_path
    first = _roundtrip(sock_path, _rpc("post_llm", GATEWAY_EVENT))
    assert first["result"]["ok"] is True
    daemon.stop()

    restarted = start_unix_server(socket_path=sock_path, ledger=UsageLedger(ledger_path))
    try:
        replay = _roundtrip(sock_path, _rpc("post_llm", GATEWAY_EVENT, msg_id=9))
        assert replay["result"]["deduped"] is True, "restart must not double-bill a replayed event"
        query = _roundtrip(sock_path, _rpc("usage.query", {"session_id": "WI-CONTRACT"}))
        assert len(query["result"]["rows"]) == 1
        assert query["result"]["total"]["tokens_in"] == 8
    finally:
        restarted.stop()


def test_gateway_full_contract_hello_pre_llm_post_llm(daemon):
    sock_path = daemon._test_sock_path
    hello = _roundtrip(sock_path, _rpc("hello"))
    assert hello["result"]["ok"] is True
    pre = _roundtrip(
        sock_path,
        _rpc("pre_llm", {"budget_tokens": 1000, "raw_tokens": 100, "cache_miss_ratio": 0.0}, 2),
    )
    assert pre["result"]["ok"] is True
    assert pre["result"]["verdict"] in ("pass", "warn", "deny")
    post = _roundtrip(sock_path, _rpc("post_llm", GATEWAY_EVENT, 3))
    assert post["result"]["ok"] is True
