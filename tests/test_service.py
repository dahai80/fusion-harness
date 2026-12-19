"""Shared harness UDS service coverage: issue #394 (console v1.6 wire)."""

import json
import os
import socket
import tempfile
import uuid

import pytest

from fusion_harness.service import (
    PROTOCOL_VERSION,
    HarnessService,
    default_socket_path,
    start_unix_server,
)
from fusion_harness.usage_query import UsageLedger


def _rpc(sock_path, method, params=None, msg_id=1):
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
        client.settimeout(5.0)
        client.connect(sock_path)
        req = {"jsonrpc": "2.0", "id": msg_id, "method": method, "params": params or {}}
        client.sendall(json.dumps(req).encode() + b"\n")
        data = b""
        while b"\n" not in data:
            chunk = client.recv(65536)
            if not chunk:
                break
            data += chunk
    return json.loads(data.split(b"\n", 1)[0].decode())


def _short_sock():
    # AF_UNIX path limit (~104 bytes) — pytest tmp_path is too long.
    return os.path.join(tempfile.gettempdir(), "fh-%s.sock" % uuid.uuid4().hex[:8])


@pytest.fixture
def server():
    srv = start_unix_server(socket_path=_short_sock())
    yield srv
    srv.stop()


def test_default_socket_path_env(monkeypatch):
    monkeypatch.setenv("FUSION_HARNESS_SOCKET", "/tmp/custom.sock")
    assert default_socket_path() == "/tmp/custom.sock"
    monkeypatch.delenv("FUSION_HARNESS_SOCKET")
    monkeypatch.setenv("FUSION_HOME", "/tmp/fh")
    assert default_socket_path() == "/tmp/fh/run/harness.sock"


def test_hello(server):
    resp = _rpc(server.socket_path, "hello")
    assert resp["result"]["ok"] is True
    assert resp["result"]["version"] == PROTOCOL_VERSION
    assert "usage.query" in resp["result"]["capabilities"]


def test_tool_admit_l0_read_file_allowed(server):
    # #394: L0 read_file must return allowed:true (console decodes Allowed).
    resp = _rpc(server.socket_path, "tool_admit", {"tool": "read_file", "args": {"path": "a.py"}})
    result = resp["result"]
    assert result["allowed"] is True
    assert result["verdict"] == "allow"
    assert result["needs_approval"] is False
    assert result["blocked_by"] == ""


def test_tool_admit_deny_list_denies(server):
    resp = _rpc(
        server.socket_path,
        "tool_admit",
        {"tool": "bash", "args": {"command": "rm -rf / --no-preserve-root"}},
    )
    result = resp["result"]
    assert result["allowed"] is False
    assert result["verdict"] == "deny"
    assert result["blocked_by"] == "deny_list"
    assert "deny" in result["reason"]


def test_tool_admit_l2_pending_approval_stable_id(server):
    resp = _rpc(server.socket_path, "tool_admit", {"tool": "shell_exec", "args": {"command": "ls"}})
    result = resp["result"]
    assert result["allowed"] is False
    assert result["needs_approval"] is True
    assert result["blocked_by"] == "approval"
    approval_id = result["approval_id"]
    assert approval_id
    gates = _rpc(server.socket_path, "gates.query")
    gate_ids = [g["gate_id"] for g in gates["result"]["gates"]]
    assert approval_id in gate_ids
    resolved = _rpc(
        server.socket_path,
        "approval.resolve",
        {"approval_id": approval_id, "approve": True, "expected_version": 0},
    )
    assert resolved["result"]["status"] == "approved"


def test_tool_admit_legacy_params_accepted(server):
    resp = _rpc(
        server.socket_path,
        "tool_admit",
        {"tool_name": "read_file", "tool_input": {"path": "x"}, "agent_id": "a1"},
    )
    assert resp["result"]["allowed"] is True


def test_usage_query_rows_carry_ts_and_session_id(server):
    # #394: console UsageRow decodes ts + session_id.
    server.ledger.record_post_llm(
        {
            "request_id": "r1",
            "metered_tokens": 15,
            "completion_tokens": 5,
            "trace_context": {"work_item_id": "sess-1"},
        }
    )
    resp = _rpc(server.socket_path, "usage.query")
    rows = resp["result"]["rows"]
    assert len(rows) == 1
    assert rows[0]["ts"] > 0
    assert rows[0]["timestamp"] == rows[0]["ts"]
    assert rows[0]["session_id"] == "sess-1"


def test_usage_query_session_filter(server):
    server.ledger.record_post_llm(
        {"request_id": "r1", "metered_tokens": 10, "trace_context": {"work_item_id": "s1"}}
    )
    server.ledger.record_post_llm(
        {"request_id": "r2", "metered_tokens": 10, "trace_context": {"work_item_id": "s2"}}
    )
    resp = _rpc(server.socket_path, "usage.query", {"session_id": "s1"})
    rows = resp["result"]["rows"]
    assert len(rows) == 1
    assert rows[0]["session_id"] == "s1"


def test_unknown_method_string_error_code(server):
    resp = _rpc(server.socket_path, "nope.method")
    assert resp["error"]["code"] == "method_not_found"
    assert isinstance(resp["error"]["code"], str)


def test_malformed_json_parse_error(server):
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
        client.settimeout(5.0)
        client.connect(server.socket_path)
        client.sendall(b"{not json}\n")
        data = client.recv(65536)
    resp = json.loads(data.split(b"\n", 1)[0].decode())
    assert resp["error"]["code"] == "parse_error"


def test_gates_query_session_filter(server):
    _rpc(
        server.socket_path,
        "tool_admit",
        {"tool": "shell_exec", "args": {}, "session_id": "sess-A"},
    )
    _rpc(
        server.socket_path,
        "tool_admit",
        {"tool": "shell_exec", "args": {}, "session_id": "sess-B"},
    )
    resp = _rpc(server.socket_path, "gates.query", {"session_id": "sess-A"})
    gates = resp["result"]["gates"]
    assert len(gates) == 1
    assert gates[0]["session_id"] == "sess-A"


def test_gates_provider_contributes():
    srv = HarnessService(
        socket_path=_short_sock(),
        ledger=UsageLedger(),
        gates_provider=lambda: [{"gate_id": "g1", "kind": "human", "status": "pending"}],
    )
    srv.start()
    try:
        resp = _rpc(srv.socket_path, "gates.query")
        kinds = {g["kind"] for g in resp["result"]["gates"]}
        assert "human" in kinds
    finally:
        srv.stop()
