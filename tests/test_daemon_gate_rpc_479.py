"""Issue #479: UDS daemon exposes the #474 CAS gate authority and the
stop-evidence recorder over JSON-RPC — Go consumers (console, factory-ai)
integrate over RPC only."""

import json
import socket
import tempfile

import pytest

from fusion_harness import LifecycleBus
from fusion_harness.service import HarnessService


@pytest.fixture()
def rpc(tmp_path):
    sock_dir = tempfile.mkdtemp(prefix="fh-gate-rpc-")
    socket_path = sock_dir + "/h.sock"
    bus = LifecycleBus(jsonl_dir=str(tmp_path / "journal"))
    svc = HarnessService(socket_path=socket_path, lifecycle_bus=bus)
    svc.start()

    class Client:
        def __init__(self):
            self.conn = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            self.conn.settimeout(5)
            self.conn.connect(socket_path)
            self.buf = b""

        def call(self, method, params, msg_id=1):
            req = {"jsonrpc": "2.0", "id": msg_id, "method": method, "params": params}
            self.conn.sendall(json.dumps(req).encode("utf-8") + b"\n")
            while b"\n" not in self.buf:
                self.buf += self.conn.recv(65536)
            line, self.buf = self.buf.split(b"\n", 1)
            return json.loads(line)

        def close(self):
            self.conn.close()

    yield svc, Client
    svc.stop()


def test_hello_lists_new_capabilities(rpc):
    _svc, client = rpc
    c = client()
    resp = c.call("hello", {"protocol_version": 1})
    caps = resp["result"]["capabilities"]
    for method in ("gates.create", "gates.decide", "stop_evidence.report"):
        assert method in caps
    assert "gates.query" in caps
    c.close()


def test_gates_create_query_decide_over_socket(rpc):
    _svc, client = rpc
    c = client()
    created = c.call("gates.create", {"gate_type": "human_approval", "ref": "run-1"})
    gate_id = created["result"]["gate_id"]
    cas_token = created["result"]["cas_token"]
    assert gate_id and cas_token

    pending = c.call("gates.query", {"gate_id": gate_id})
    assert pending["result"]["state"] == "pending"

    decided = c.call(
        "gates.decide",
        {"gate_id": gate_id, "decision": "approved", "actor": "alice", "cas_token": cas_token},
    )
    assert decided["result"]["state"] == "approved"
    assert decided["result"]["decided_by"] == "alice"

    after = c.call("gates.query", {"gate_id": gate_id})
    assert after["result"]["state"] == "approved"
    c.close()


def test_gates_double_decide_loser_gets_string_error(rpc):
    _svc, client = rpc
    c = client()
    created = c.call("gates.create", {"gate_type": "human_approval", "ref": "run-2"})
    params = {
        "gate_id": created["result"]["gate_id"],
        "decision": "approved",
        "actor": "alice",
        "cas_token": created["result"]["cas_token"],
    }
    assert c.call("gates.decide", params, msg_id=1)["result"]["state"] == "approved"
    loser = c.call("gates.decide", params, msg_id=2)
    assert "error" in loser
    assert loser["error"]["code"] == "gate_error"
    c.close()


def test_gates_query_without_gate_id_keeps_legacy_shape(rpc):
    _svc, client = rpc
    c = client()
    resp = c.call("gates.query", {})
    assert "gates" in resp["result"]
    assert isinstance(resp["result"]["gates"], list)
    c.close()


def test_stop_evidence_report_journaled_over_socket(rpc, tmp_path):
    svc, client = rpc
    c = client()
    resp = c.call(
        "stop_evidence.report",
        {
            "reason": "cancel_or_timeout",
            "requested_at": 1700000000.0,
            "receipt": "process_group_kill",
            "terminal": "exited_error",
            "final_cost": 0,
        },
    )
    assert resp["result"]["ok"] is True
    assert resp["result"]["emitted"] is True

    natural = c.call(
        "stop_evidence.report",
        {
            "reason": "natural",
            "requested_at": 1700000001.0,
            "receipt": "rcpt",
            "terminal": "done",
            "final_cost": 0,
        },
    )
    assert natural["result"]["ok"] is True
    assert natural["result"]["emitted"] is False

    c.close()
    svc.stop()
    journal = tmp_path / "journal" / "global.jsonl"
    records = [json.loads(ln) for ln in journal.read_text().splitlines() if ln.strip()]
    stops = [r for r in records if r.get("event") == "stop_evidence"]
    assert len(stops) == 1
    assert stops[0]["payload"]["terminal"] == "exited_error"
    assert stops[0]["payload"]["request"]["reason"] == "cancel_or_timeout"
