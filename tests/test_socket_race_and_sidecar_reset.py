"""Issues #462/#463: stale-socket takeover race in start(); sidecar reset()
must keep the wire event channel wired to the new bus."""

import os
import socket
import tempfile


from fusion_harness.service import HarnessService
from fusion_harness.sidecar import Harnessd, SidecarState
from fusion_harness.uds_ingest import UdsIngestServer


def test_service_start_survives_vanished_stale_socket(monkeypatch, tmp_path):
    path = str(tempfile.mkdtemp(prefix="fh-race-") + "/race.sock")
    monkeypatch.setattr("fusion_harness.service.socket_path_length_guard", None, raising=False)

    calls = {"exists": 0}

    real_exists = os.path.exists

    def fake_exists(p):
        if p == path and calls["exists"] == 0:
            calls["exists"] += 1
            return True
        return real_exists(p)

    monkeypatch.setattr("fusion_harness.service.os.path.exists", fake_exists)

    real_unlink = os.unlink

    def fake_unlink(p, *a, **kw):
        if p == path and not real_exists(p):
            # Path vanished between the exists() check and connect()/unlink —
            # issue #462: start() must tolerate this, not crash.
            raise FileNotFoundError(path)
        return real_unlink(p, *a, **kw)

    monkeypatch.setattr("fusion_harness.service.os.unlink", fake_unlink)

    # Make connect() raise FileNotFoundError (stale-socket condition).
    real_connect = socket.socket.connect

    def fake_connect(self, address):
        if address == path:
            raise FileNotFoundError(path)
        return real_connect(self, address)

    monkeypatch.setattr(socket.socket, "connect", fake_connect)

    svc = HarnessService(socket_path=path)
    svc.start()
    try:
        assert real_exists(path)
    finally:
        svc.stop()


def test_uds_ingest_start_survives_vanished_stale_socket(monkeypatch, tmp_path):
    path = str(tempfile.mkdtemp(prefix="fh-race-") + "/race.sock")
    calls = {"exists": 0}

    real_exists = os.path.exists

    def fake_exists(p):
        if p == path and calls["exists"] == 0:
            calls["exists"] += 1
            return True
        return real_exists(p)

    monkeypatch.setattr("fusion_harness.uds_ingest.os.path.exists", fake_exists)

    real_unlink = os.unlink

    def fake_unlink(p, *a, **kw):
        if p == path and not real_exists(p):
            raise FileNotFoundError(path)
        return real_unlink(p, *a, **kw)

    monkeypatch.setattr("fusion_harness.uds_ingest.os.unlink", fake_unlink)

    real_connect = socket.socket.connect

    def fake_connect(self, address):
        if address == path:
            raise FileNotFoundError(path)
        return real_connect(self, address)

    monkeypatch.setattr(socket.socket, "connect", fake_connect)

    svc = UdsIngestServer(socket_path=path)
    svc.start()
    try:
        assert real_exists(path)
    finally:
        svc.stop()


def test_sidecar_reset_keeps_wire_event_channel():
    captured = []
    harness = Harnessd(state=SidecarState())
    harness.on_event = lambda ev: captured.append(ev)
    # serve() wires the subscription against the INITIAL bus.
    harness.state.bus.subscribe(lambda ev: captured.append(ev))

    harness.handle_sync(
        {"jsonrpc": "2.0", "id": 1, "method": "hello", "params": {"protocol_version": 1}}
    )
    pre = harness.handle_sync(
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tool_admit",
            "params": {"tool_name": "shell_exec", "args": {"command": "rm -rf /"}},
        }
    )
    pre_count = len(captured)
    assert pre_count > 0, "pre-reset admission must emit lifecycle events"

    resp = harness.handle_sync({"jsonrpc": "2.0", "id": 3, "method": "reset", "params": {}})
    assert resp["result"]["ok"] is True

    post = harness.handle_sync(
        {
            "jsonrpc": "2.0",
            "id": 4,
            "method": "tool_admit",
            "params": {"tool_name": "shell_exec", "args": {"command": "rm -rf /"}},
        }
    )
    assert post["result"]["needs_approval"] == pre["result"]["needs_approval"], (
        "admission must still be processed after reset"
    )
    assert len(captured) > pre_count, (
        "issue #463: wire event channel must survive reset — events keep flowing"
    )
