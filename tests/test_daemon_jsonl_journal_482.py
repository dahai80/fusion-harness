"""Issue #482: the daemon entrypoint must wire a LifecycleBus jsonl sink —
stop_evidence.report over a live daemon previously validated + logged only
(emitted: false everywhere in real deployments)."""

import json
import socket
import tempfile
import threading
import time

from fusion_harness import LifecycleBus
from fusion_harness.daemon import build_server
from fusion_harness.service import start_unix_server


def _rpc_call(socket_path, method, params, msg_id=1):
    req = {"jsonrpc": "2.0", "id": msg_id, "method": method, "params": params}
    c = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    c.settimeout(5)
    c.connect(socket_path)
    c.sendall(json.dumps(req).encode("utf-8") + b"\n")
    buf = b""
    while b"\n" not in buf:
        buf += c.recv(65536)
    c.close()
    return json.loads(buf.split(b"\n", 1)[0])


def test_start_unix_server_passes_lifecycle_bus_through(tmp_path):
    sock_dir = tempfile.mkdtemp(prefix="fh-482-passthru-")
    socket_path = sock_dir + "/h.sock"
    bus = LifecycleBus(jsonl_dir=str(tmp_path / "journal"))
    server = start_unix_server(socket_path=socket_path, lifecycle_bus=bus)
    try:
        resp = _rpc_call(
            socket_path,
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
    finally:
        server.stop()
    journal = tmp_path / "journal" / "global.jsonl"
    records = [json.loads(ln) for ln in journal.read_text().splitlines() if ln.strip()]
    stops = [r for r in records if r.get("event") == "stop_evidence"]
    assert len(stops) == 1
    assert stops[0]["payload"]["receipt"] == "process_group_kill"


def _serve_and_report(socket_path, argv, params, msg_id=2):
    """Run build_server exactly as the daemon does (in a thread — the
    signal-handling loop stays in main(), CLI-only), return the RPC reply,
    then stop the server cleanly."""
    holder = {}

    def run():
        holder["server"] = build_server(argv)

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    thread.join(timeout=10)
    assert not thread.is_alive()
    server = holder["server"]
    try:
        deadline = time.time() + 10
        resp = None
        while time.time() < deadline:
            try:
                resp = _rpc_call(socket_path, "hello", {"protocol_version": 1})
                break
            except (ConnectionRefusedError, FileNotFoundError, socket.timeout):
                time.sleep(0.05)
        assert resp is not None and resp.get("ok") is True
        reply = _rpc_call(socket_path, "stop_evidence.report", params, msg_id=msg_id)
    finally:
        server.stop()
    return reply


def test_daemon_main_wires_jsonl_dir_flag(tmp_path):
    sock_dir = tempfile.mkdtemp(prefix="fh-482-main-")
    socket_path = sock_dir + "/h.sock"
    jsonl_dir = tmp_path / "journal"
    reply = _serve_and_report(
        socket_path,
        ["--socket", socket_path, "--jsonl-dir", str(jsonl_dir), "--ledger", ""],
        {
            "reason": "budget_cap",
            "requested_at": 1700000001.0,
            "receipt": "budget_kill",
            "terminal": "killed",
            "final_cost": 9.99,
        },
    )
    assert reply["result"]["ok"] is True
    assert reply["result"]["emitted"] is True

    journal = jsonl_dir / "global.jsonl"
    records = [json.loads(ln) for ln in journal.read_text().splitlines() if ln.strip()]
    stops = [r for r in records if r.get("event") == "stop_evidence"]
    assert len(stops) == 1
    assert stops[0]["payload"]["terminal"] == "killed"
    assert stops[0]["payload"]["request"]["reason"] == "budget_cap"


def test_daemon_main_without_jsonl_dir_serves_but_does_not_journal(tmp_path):
    sock_dir = tempfile.mkdtemp(prefix="fh-482-plain-")
    socket_path = sock_dir + "/h.sock"
    reply = _serve_and_report(
        socket_path,
        ["--socket", socket_path, "--ledger", ""],
        {
            "reason": "cancel_or_timeout",
            "requested_at": 1700000002.0,
            "receipt": "rcpt",
            "terminal": "cancelled",
            "final_cost": 0,
        },
    )
    # Validated + served, but no journal sink wired: emitted False.
    assert reply["result"]["ok"] is True
    assert reply["result"]["emitted"] is False


def test_daemon_main_env_var_fallback(tmp_path, monkeypatch):
    sock_dir = tempfile.mkdtemp(prefix="fh-482-env-")
    socket_path = sock_dir + "/h.sock"
    jsonl_dir = tmp_path / "journal-env"
    monkeypatch.setenv("FUSION_HARNESS_JSONL_DIR", str(jsonl_dir))
    reply = _serve_and_report(
        socket_path,
        ["--socket", socket_path, "--ledger", ""],
        {
            "reason": "cancel_or_timeout",
            "requested_at": 1700000003.0,
            "receipt": "env_rcpt",
            "terminal": "done",
            "final_cost": 0,
        },
    )
    assert reply["result"]["emitted"] is True

    journal = jsonl_dir / "global.jsonl"
    records = [json.loads(ln) for ln in journal.read_text().splitlines() if ln.strip()]
    stops = [r for r in records if r.get("event") == "stop_evidence"]
    assert len(stops) == 1
    assert stops[0]["payload"]["receipt"] == "env_rcpt"
