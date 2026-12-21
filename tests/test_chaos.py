"""Issue #328 tests: chaos suite primitives at CI scale — bounded
admission (429 + Retry-After), retry-to-FAILED_SAFE backoff, failure
injection recording, invariant checks (FSM / tenant leak / 429 fires),
scaled soak run with terminal convergence."""

import json
import os
import tempfile
import time


from fusion_harness.chaos import (
    InvariantChecker,
    ABORTED,
    DELIVERED,
    DELIVERED_DEGRADED,
    FAILED_SAFE,
    BoundedAdmissionGate,
    ChaosConfig,
    ChaosError,
    ChaosOrchestrator,
    FaultAction,
    ScriptedFaultInjector,
    SoakReport,
    submit_with_backoff,
    write_report,
)


def test_bounded_admission_429_fires():
    gate = BoundedAdmissionGate(max_queue_depth=2)
    assert gate.admit("j1").admitted
    assert gate.admit("j2").admitted
    decision = gate.admit("j3")
    assert not decision.admitted
    assert decision.retry_after_sec > 0
    assert "429" in decision.reason
    gate.release()
    assert gate.admit("j4").admitted
    stats = gate.stats()
    assert stats["rejected_429"] == 1
    checker = InvariantChecker()
    assert checker.check_admission_fired(stats) == []
    empty = InvariantChecker().check_admission_fired({"rejected_429": 0})
    assert empty and empty[0].check == "admission_429"


def test_retry_exhaustion_failed_safe():
    def always_down(job_id, payload):
        raise ConnectionError("gateway unreachable")

    start = time.monotonic()
    outcome = submit_with_backoff(always_down, {"job_id": "j1"}, max_retries=3, base_sec=0.01)
    elapsed = time.monotonic() - start
    assert outcome["state"] == FAILED_SAFE
    assert outcome["attempts"] == 4
    assert "gateway unreachable" in outcome["reason"]
    # 0.01 + 0.02 + 0.04 = 0.07s of backoff, bounded, no silent hang.
    assert elapsed >= 0.07 and elapsed < 2.0


def test_retrying_exhaustion_failed_safe():
    def always_retrying(job_id, payload):
        return {"state": "RETRYING", "retry_after": 0.01}

    outcome = submit_with_backoff(always_retrying, {"job_id": "j1"}, max_retries=2, base_sec=0.01)
    assert outcome["state"] == FAILED_SAFE
    assert outcome["attempts"] == 3
    assert "max retry exhaustion" in outcome["reason"]


def test_backoff_retrying_recovers():
    attempts = [0]

    def flaky(job_id, payload):
        attempts[0] += 1
        if attempts[0] < 3:
            return {"state": "RETRYING", "retry_after": 0.01}
        return {"state": DELIVERED}

    outcome = submit_with_backoff(flaky, {"job_id": "j1"}, max_retries=5, base_sec=0.01)
    assert outcome["state"] == DELIVERED and outcome["attempts"] == 3


def test_soak_scaled_passes_with_mix():
    def submit(job_id, payload):
        # Hold the admission slot long enough that the bounded queue
        # saturates deterministically even on fast CI machines (instant
        # submit would leave the admit->release window too narrow).
        time.sleep(0.01)
        route = payload["route"]
        if route == "DELIVERED":
            return {"state": DELIVERED}
        if route == "DEGRADED":
            return {"state": DELIVERED_DEGRADED}
        return {"state": ABORTED}

    artifacts = []
    for tenant in ("tenant-a", "tenant-b"):
        artifacts.append(
            {
                "tenant_id": tenant,
                "artifact_id": "%s-1" % tenant,
                "content": "X-Tenant-Id: %s deck" % tenant,
                "log": "",
            }
        )
    config = ChaosConfig(
        concurrency=20,
        max_queue_depth=5,
        duration_sec=1.5,
        max_retries=3,
        retry_base_sec=0.01,
        seed=7,
    )
    report = ChaosOrchestrator(
        config, submit, state_reader=lambda: artifacts, rss_reader=lambda pid: 0
    ).run()
    assert report.passed, report.violations
    assert report.submitted > 20, "sustained load for the window"
    assert report.rejected_429 > 0, "bounded queue actually fired 429"
    assert set(report.outcomes) <= {DELIVERED, DELIVERED_DEGRADED, ABORTED, FAILED_SAFE}
    assert report.mix_within_target()


def test_soak_with_kill_fault_records_without_violation():
    executed = []

    def execute(action):
        executed.append(action.kind)

    injector = ScriptedFaultInjector(
        [FaultAction(kind="kill9", target="cowork", at_sec=0.2)], execute_fn=execute
    )

    def submit(job_id, payload):
        return {"state": DELIVERED}

    config = ChaosConfig(
        concurrency=8,
        max_queue_depth=4,
        duration_sec=1.0,
        seed=3,
        enforce_admission_429=False,
    )
    report = ChaosOrchestrator(
        config, submit, fault_injector=injector, rss_reader=lambda pid: 0
    ).run()
    assert report.passed, report.violations
    assert "kill9" in executed
    assert report.faults_executed[0]["kind"] == "kill9"
    assert report.faults_executed[0]["ok"] is True


def test_fault_injector_records_failure():
    def execute(action):
        raise ChaosError("no such process")

    injector = ScriptedFaultInjector(
        [FaultAction(kind="kill9", target="gateway")], execute_fn=execute
    )
    injector.fire(injector.actions[0])
    assert injector.executed[0]["ok"] is False
    assert "no such process" in injector.executed[0]["error"]


def test_fsm_violations_detected():
    checker = InvariantChecker()
    ok = checker.check_fsm(
        [
            {"from": "<START>", "to": "QUEUED"},
            {"from": "QUEUED", "to": "RUNNING"},
            {"from": "RUNNING", "to": DELIVERED},
        ]
    )
    assert ok == []
    bad = checker.check_fsm(
        [
            {"from": "<START>", "to": "QUEUED"},
            {"from": "DELIVERED", "to": "RUNNING"},
            {"from": "QUEUED", "to": "DELIVERED"},
        ]
    )
    checks = [v.detail for v in bad]
    assert any("unknown source state 'DELIVERED'" in d for d in checks), checks
    assert any("QUEUED' -> 'DELIVERED'" in d for d in checks), checks


def test_tenant_leak_detected_and_clean_case_passes():
    checker = InvariantChecker()
    clean = [
        {"tenant_id": "t1", "content": "X-Tenant-Id: t1 deck", "log": ""},
        {"tenant_id": "t2", "content": "X-Tenant-Id: t2 deck", "log": ""},
    ]
    assert checker.check_tenant_leak(clean) == []
    leaky = [
        {"tenant_id": "t1", "content": "X-Tenant-Id: t1 deck", "log": ""},
        {"tenant_id": "t2", "content": "ok", "log": "forwarded X-Tenant-Id: t1 to storage"},
    ]
    violations = checker.check_tenant_leak(leaky)
    assert violations and violations[0].check == "tenant_leak"
    assert "t1" in violations[0].detail and "t2" in violations[0].detail


def test_orphan_check_dead_pid_clean():
    checker = InvariantChecker()
    assert checker.check_orphans([999999999]) == []


def test_report_jsonl_persist(tmp_path=None):
    path = tempfile.mkdtemp() + "/chaos.jsonl"

    def submit(job_id, payload):
        return {"state": DELIVERED}

    config = ChaosConfig(
        concurrency=4, max_queue_depth=10, duration_sec=0.3, seed=1, enforce_admission_429=False
    )
    report = ChaosOrchestrator(config, submit, rss_reader=lambda pid: 0).run()
    write_report(report, path)
    loaded = json.loads(open(path, encoding="utf-8").read().strip())
    assert loaded["passed"] is True
    assert loaded["submitted"] == report.submitted
    assert loaded["violations"] == []


def test_soak_mix_target_flags_drift():
    drifted = SoakReport(outcomes={"DELIVERED": 5, DELIVERED_DEGRADED: 3, ABORTED: 2})
    assert drifted.mix_within_target() is False
    on_target = SoakReport(outcomes={DELIVERED: 80, DELIVERED_DEGRADED: 15, ABORTED: 5})
    assert on_target.mix_within_target() is True
    small = SoakReport(outcomes={DELIVERED: 3})
    assert small.mix_within_target() is True, "below minimum sample: advisory only"


def test_fault_coverage_ok_and_failed_records_both_count():
    scheduled = [
        FaultAction(kind="kill9", target="gateway", at_sec=0.1),
        FaultAction(kind="sigstop", target="worker", at_sec=0.3, duration_sec=0.1),
    ]
    executed = [
        {"kind": "kill9", "target": "gateway", "at_sec": 0.1, "ok": True, "detail": ""},
        {"kind": "sigstop", "target": "worker", "at_sec": 0.3, "ok": False, "error": "boom"},
    ]
    assert InvariantChecker().check_fault_coverage(scheduled, executed) == []


def test_fault_coverage_detects_unscheduled_miss():
    scheduled = [
        FaultAction(kind="kill9", target="gateway", at_sec=0.1),
        FaultAction(kind="sigstop", target="worker", at_sec=0.3, duration_sec=0.1),
    ]
    executed = [{"kind": "kill9", "target": "gateway", "at_sec": 0.1, "ok": True, "detail": ""}]
    violations = InvariantChecker().check_fault_coverage(scheduled, executed)
    assert len(violations) == 1
    assert violations[0].check == "fault_coverage"
    assert "sigstop" in violations[0].detail and "worker" in violations[0].detail


def test_soak_mix_check_flags_drift_and_passes_on_target():
    checker = InvariantChecker()
    drifted = {DELIVERED: 30, DELIVERED_DEGRADED: 0, ABORTED: 0}
    violations = checker.check_soak_mix(drifted)
    assert len(violations) == 2
    assert all(v.check == "soak_mix" for v in violations)
    on_target = {DELIVERED: 80, DELIVERED_DEGRADED: 15, ABORTED: 5}
    assert checker.check_soak_mix(on_target) == []
    assert checker.check_soak_mix({DELIVERED: 3}) == [], "below 10 samples: advisory only"


def test_orchestrator_enforce_soak_mix_gates_pass():
    def submit(job_id, payload):
        return {"state": DELIVERED}

    enforced = ChaosConfig(
        concurrency=4,
        max_queue_depth=10,
        duration_sec=0.4,
        seed=11,
        enforce_admission_429=False,
        enforce_soak_mix=True,
    )
    report = ChaosOrchestrator(enforced, submit).run()
    assert not report.passed
    assert any(v.check == "soak_mix" for v in report.violations), report.violations

    default = ChaosConfig(
        concurrency=4,
        max_queue_depth=10,
        duration_sec=0.4,
        seed=11,
        enforce_admission_429=False,
    )
    relaxed = ChaosOrchestrator(default, submit, rss_reader=lambda pid: 0).run()
    assert relaxed.passed, relaxed.violations


def test_rss_invariant_invoked_with_self_pid_during_run():
    seen_pids = []

    def submit(job_id, payload):
        return {"state": DELIVERED, "job_id": job_id}

    config = ChaosConfig(
        duration_sec=0.3, concurrency=2, retry_base_sec=0.01, seed=3, enforce_admission_429=False
    )
    checker = InvariantChecker(rss_cap_mb=999999, rss_reader=lambda pid: seen_pids.append(pid) or 0)
    report = ChaosOrchestrator(config, submit, checker=checker).run()
    assert report.passed, report.violations
    assert os.getpid() in seen_pids, "RSS invariant must be checked against the orchestrator PID"


def test_rss_violation_fails_soak_report():
    def submit(job_id, payload):
        return {"state": DELIVERED, "job_id": job_id}

    config = ChaosConfig(
        duration_sec=0.3, concurrency=2, retry_base_sec=0.01, seed=3, enforce_admission_429=False
    )
    checker = InvariantChecker(rss_cap_mb=1, rss_reader=lambda pid: 99999999)
    report = ChaosOrchestrator(config, submit, checker=checker).run()
    assert not report.passed
    assert any(v.check == "rss_cap" for v in report.violations)


def test_default_rss_reader_units_platform_correct(monkeypatch):
    import resource
    import sys

    class _FakeUsage:
        ru_maxrss = 200 * 1024 * 1024

    monkeypatch.setattr(resource, "getrusage", lambda who: _FakeUsage())
    if sys.platform == "darwin":
        monkeypatch.setattr(
            resource, "getrusage", lambda who: type("U", (), {"ru_maxrss": 100 * 1024 * 1024})()
        )
        under = InvariantChecker(rss_cap_mb=150).check_rss(os.getpid())
        assert under is None, "100MB usage must pass a 150MB cap on macOS (ru_maxrss is bytes)"
        monkeypatch.setattr(
            resource, "getrusage", lambda who: type("U", (), {"ru_maxrss": 200 * 1024 * 1024})()
        )
        over = InvariantChecker(rss_cap_mb=150).check_rss(os.getpid())
        assert over is not None, "200MB usage must exceed a 150MB cap on macOS"
    else:
        monkeypatch.setattr(
            resource, "getrusage", lambda who: type("U", (), {"ru_maxrss": 100 * 1024})()
        )
        under = InvariantChecker(rss_cap_mb=150).check_rss(os.getpid())
        assert under is None, "100MB usage must pass a 150MB cap on Linux (ru_maxrss is KB)"
        monkeypatch.setattr(
            resource, "getrusage", lambda who: type("U", (), {"ru_maxrss": 200 * 1024})()
        )
        over = InvariantChecker(rss_cap_mb=150).check_rss(os.getpid())
        assert over is not None, "200MB usage must exceed a 150MB cap on Linux"
