"""Issue #310 tests: HarnessSession gate probe — cmd execution, timeout,
duration budget, error-tail truncation, JSONL persistence, custom gates."""

import subprocess

import pytest

from fusion_harness.probe import DEFAULT_CMD_TIMEOUT_SEC, ProbeError, GateResult, HarnessSession


def _session(tmp_path):
    return HarnessSession(
        "order-1",
        worktree_path=str(tmp_path),
        log_path=str(tmp_path / "harness" / "order-1.jsonl"),
    )


def test_normal_pass_with_jsonl_persistence(tmp_path):
    session = _session(tmp_path)
    result = session.run_cmd_gate("TESTING", "unit", ["true"])
    assert result.passed and result.exit_code == 0 and not result.timed_out
    assert result.duration_ok and result.duration_ms >= 0
    assert result.recorded_at, "UTC ISO timestamp auto-filled"
    records = session.load_log()
    assert len(records) == 1
    assert records[0]["gate_name"] == "unit" and records[0]["passed"] is True
    assert session.all_passed


def test_nonzero_exit_captures_stderr(tmp_path):
    session = _session(tmp_path)
    result = session.run_cmd_gate(
        "TESTING", "pytest", ["python3", "-c", "import sys; print('boom-line'); sys.exit(3)"]
    )
    assert not result.passed and result.exit_code == 3
    assert "boom-line" in (result.failure_summary or ""), "stderr tail captured"
    assert "exit_code=3" in (result.failure_summary or "")


def test_subprocess_timeout_maps_to_124(tmp_path, monkeypatch):
    session = _session(tmp_path)

    def fake_run(cmd, **kwargs):
        raise subprocess.TimeoutExpired(cmd, kwargs.get("timeout", DEFAULT_CMD_TIMEOUT_SEC))

    monkeypatch.setattr(subprocess, "run", fake_run)
    result = session.run_cmd_gate("DEPLOYING", "smoke", ["sleep", "999"], timeout_sec=5)
    assert result.timed_out and result.exit_code == 124 and not result.passed
    assert "timed out" in (result.failure_summary or "")


def test_duration_budget_exceeded_fails_even_on_exit_zero(tmp_path):
    session = _session(tmp_path)
    result = session.run_cmd_gate(
        "TESTING",
        "slow-ok",
        ["python3", "-c", "import time; time.sleep(0.05)"],
        timeout_sec=30,
        max_duration_ms=1,
    )
    assert result.exit_code == 0, "command itself succeeded"
    assert result.duration_ms > 1, "test precondition: command must exceed the 1ms budget"
    assert not result.duration_ok and not result.passed, "budget breach fails the gate"
    assert "duration budget exceeded" in (result.failure_summary or "")


def test_long_error_log_keeps_tail(tmp_path):
    session = HarnessSession(
        "order-1",
        log_path=str(tmp_path / "harness" / "order-1.jsonl"),
        max_error_chars=200,
    )
    result = session.run_cmd_gate(
        "TESTING",
        "noisy",
        [
            "python3",
            "-c",
            "import sys; print('x' * 5000); print('THE-ACTUAL-ERROR', file=sys.stderr); sys.exit(1)",
        ],
    )
    assert not result.passed
    assert "THE-ACTUAL-ERROR" in (result.failure_summary or ""), "tail kept"
    assert "x" * 100 not in (result.failure_summary or ""), "head noise truncated"
    assert len(result.failure_summary) <= 200 + 200, "summary bounded by max_error_chars"


def test_custom_gate_recording(tmp_path):
    session = _session(tmp_path)
    ok = session.record_custom_gate(
        "TESTING", "http_smoke", passed=True, duration_ms=120, metrics={"status": 200}
    )
    bad = session.record_custom_gate(
        "CODING", "schema_check", passed=False, failure_summary="missing required field: order_id"
    )
    assert ok.passed and ok.exit_code == 0 and ok.metrics["status"] == 200
    assert not bad.passed and "order_id" in bad.failure_summary
    assert not session.all_passed, "one failed custom gate flips the verdict"
    records = session.load_log()
    assert [r["gate_name"] for r in records] == ["http_smoke", "schema_check"], "append-only ledger"


def test_all_passed_empty_and_log_roundtrip(tmp_path):
    session = _session(tmp_path)
    assert session.all_passed is False, "no gates recorded -> not passed"
    session.run_cmd_gate("CODING", "lint", ["true"])
    session.run_cmd_gate("TESTING", "test", ["true"])
    loaded = HarnessSession(
        "order-1", log_path=str(tmp_path / "harness" / "order-1.jsonl")
    ).load_log()
    assert len(loaded) == 2 and all(r["passed"] for r in loaded)


def test_input_validation():
    with pytest.raises(ProbeError):
        HarnessSession("")
    with pytest.raises(ProbeError):
        GateResult(
            order_id="o", stage="NOPE", gate_name="g", passed=True, exit_code=0, duration_ms=0
        )
    session = HarnessSession("o", log_path="/tmp/probe-test.jsonl")
    with pytest.raises(ProbeError):
        session.run_cmd_gate("CODING", "empty", [])


def test_timeout_captures_both_stream_tails(tmp_path):
    session = _session(tmp_path)
    result = session.run_cmd_gate(
        "TESTING",
        "slow",
        [
            "python3",
            "-c",
            "import sys; print('stdout-before-timeout'); sys.stderr.write('stderr-before-timeout\\n'); sys.stdout.flush(); import time; time.sleep(30)",
        ],
        timeout_sec=1,
    )
    assert not result.passed and result.timed_out and result.exit_code == 124
    assert "stdout-before-timeout" in (result.failure_summary or "")
    assert "stderr-before-timeout" in (result.failure_summary or "")
