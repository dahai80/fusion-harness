"""Issue #459: start.sh service wrapper probes the daemon's JSON-RPC hello,
not just TCP-style connect; a health subcommand exposes the same probe."""

import json
import os
import shutil
import socket
import subprocess
import tempfile
import time
from pathlib import Path

import pytest

from fusion_harness.service import HarnessService

pytestmark = pytest.mark.skipif(
    shutil.which("bash") is None, reason="bash required for start.sh wrapper"
)

ROOT = Path(__file__).resolve().parent.parent
START_SH = ROOT / "start.sh"


@pytest.fixture()
def env_dir(tmp_path):
    # macOS AF_UNIX path limit is 104 chars — pytest tmp_path can exceed it,
    # so the socket lives in a short /tmp dir; ledger/log stay in tmp_path.
    sock_dir = tempfile.mkdtemp(prefix="fh-wrap-")
    env = dict(os.environ)
    env["FUSION_HARNESS_DIR"] = str(tmp_path)
    env["FUSION_HARNESS_SOCKET"] = str(Path(sock_dir) / "h.sock")
    env["FUSION_HARNESS_LEDGER"] = str(tmp_path / "usage.db")
    env["FUSION_HARNESS_PYTHON"] = os.environ.get("FUSION_HARNESS_PYTHON", os.sys.executable)
    env["PYTHONPATH"] = str(ROOT) + os.pathsep + env.get("PYTHONPATH", "")
    return env


def _run(env, *args, timeout=20):
    return subprocess.run(
        ["bash", str(START_SH), *args],
        env=env,
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def test_health_subcommand_reports_hello_capabilities(env_dir):
    svc = HarnessService(socket_path=env_dir["FUSION_HARNESS_SOCKET"])
    svc.start()
    try:
        out = _run(env_dir, "health")
        assert out.returncode == 0, out.stderr + out.stdout
        payload = json.loads(out.stdout.strip().splitlines()[-1])
        assert payload["protocol"]
        assert "post_llm" in payload["capabilities"]
    finally:
        svc.stop()


def test_status_rejects_connect_only_socket(env_dir):
    # A socket that accepts connections but never dispatches JSON-RPC is
    # NOT healthy — status must fail even though connect() succeeds.
    path = env_dir["FUSION_HARNESS_SOCKET"]
    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    srv.bind(path)
    srv.listen(1)
    try:
        out = _run(env_dir, "status")
        assert out.returncode != 0
        assert "stopped" in out.stdout
    finally:
        srv.close()
        os.unlink(path)


def test_status_accepts_live_daemon(env_dir):
    svc = HarnessService(socket_path=env_dir["FUSION_HARNESS_SOCKET"])
    svc.start()
    try:
        deadline = time.time() + 5
        out = _run(env_dir, "status")
        while out.returncode != 0 and time.time() < deadline:
            time.sleep(0.2)
            out = _run(env_dir, "status")
        assert out.returncode == 0, out.stderr + out.stdout
        assert "running" in out.stdout
    finally:
        svc.stop()


def test_health_fails_when_no_daemon(env_dir):
    out = _run(env_dir, "health")
    assert out.returncode != 0
