"""Chaos engineering suite (issue #328): bounded admission, failure
injection, retry-to-FAILED_SAFE, invariant checking, scalable soak.

Office architecture v1.4-final ch.11 P1-GA / ch.12 chaos SLA: the
harness owns the deterministic suite primitives (Litmus/Gremlin library
pattern) — consumers wire the real endpoints and run the 72h production
soak against the real topology (site/gateway/mlx/cowork/office); CI runs
the same suite scaled down to seconds with fake fault injectors.

Pure stdlib (threading/socket/os/signal/sqlite3/json/time/random).
"""

import json
import logging
import os
import random
import signal
import socket
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

# Terminal job states (office architecture ch.12 soak mix targets).
DELIVERED = "DELIVERED"
DELIVERED_DEGRADED = "DELIVERED_DEGRADED"
ABORTED = "ABORTED"
FAILED_SAFE = "FAILED_SAFE"
TERMINAL_STATES = (DELIVERED, DELIVERED_DEGRADED, ABORTED, FAILED_SAFE)

# 72h production soak mix (ch.12): 80/15/5 with tolerance.
SOAK_MIX_TARGET = {"DELIVERED": 0.80, "DELIVERED_DEGRADED": 0.15, "ABORTED": 0.05}
SOAK_MIX_TOLERANCE = 0.10

DEFAULT_MAX_QUEUE_DEPTH = 50
DEFAULT_CONCURRENCY = 100
DEFAULT_SOAK_DURATION_SEC = 72 * 3600
DEFAULT_MAX_RETRIES = 5
DEFAULT_RETRY_BASE_SEC = 0.05
DEFAULT_RSS_CAP_MB = 512


class ChaosError(Exception):
    pass


@dataclass
class ChaosConfig:
    concurrency: int = DEFAULT_CONCURRENCY
    max_queue_depth: int = DEFAULT_MAX_QUEUE_DEPTH
    duration_sec: float = DEFAULT_SOAK_DURATION_SEC
    max_retries: int = DEFAULT_MAX_RETRIES
    retry_base_sec: float = DEFAULT_RETRY_BASE_SEC
    rss_cap_mb: int = DEFAULT_RSS_CAP_MB
    seed: int = 20261216
    tenants: Tuple[str, ...] = ("tenant-a", "tenant-b")
    enforce_admission_429: bool = True
    enforce_soak_mix: bool = False


# ---------------------------------------------------------------------------
# Bounded admission gate
# ---------------------------------------------------------------------------


@dataclass
class AdmissionDecision:
    admitted: bool
    retry_after_sec: float = 0.0
    reason: str = ""


class BoundedAdmissionGate:
    """max_queue_depth admission; full queue returns 429 + Retry-After."""

    def __init__(self, max_queue_depth: int = DEFAULT_MAX_QUEUE_DEPTH) -> None:
        if max_queue_depth < 1:
            raise ChaosError("max_queue_depth must be >= 1")
        self.max_queue_depth = max_queue_depth
        self._lock = threading.Lock()
        self._in_flight = 0
        self.admitted = 0
        self.rejected_429 = 0

    def admit(self, job_id: str) -> AdmissionDecision:
        with self._lock:
            if self._in_flight < self.max_queue_depth:
                self._in_flight += 1
                self.admitted += 1
                logger.debug("admission admitted job=%s in_flight=%d", job_id, self._in_flight)
                return AdmissionDecision(admitted=True)
            self.rejected_429 += 1
            # Retry-After grows with saturation so a full queue sheds load
            # instead of hot-looping the gateway.
            retry_after = 0.5 + 0.5 * (self.rejected_429 % 4)
            logger.info("admission 429 job=%s queue_full=%d", job_id, self.max_queue_depth)
            return AdmissionDecision(
                admitted=False, retry_after_sec=retry_after, reason="429 queue full"
            )

    def release(self) -> None:
        with self._lock:
            self._in_flight = max(0, self._in_flight - 1)

    def stats(self) -> Dict[str, int]:
        with self._lock:
            return {
                "admitted": self.admitted,
                "rejected_429": self.rejected_429,
                "in_flight": self._in_flight,
            }


# ---------------------------------------------------------------------------
# Fault actions + injector
# ---------------------------------------------------------------------------


@dataclass
class FaultAction:
    kind: str  # kill9 | partition | sigstop | disk_full
    target: str = ""
    at_sec: float = 0.0
    duration_sec: float = 0.0
    detail: str = ""


class ScriptedFaultInjector:
    """Executes FaultActions on a wall-clock schedule; injectable execute
    fn (tests record, prod sends real signals / drops sockets)."""

    def __init__(
        self, actions: List[FaultAction], execute_fn: Optional[Callable[[FaultAction], None]] = None
    ) -> None:
        self.actions = sorted(actions, key=lambda a: a.at_sec)
        self.execute_fn = execute_fn
        self.executed: List[Dict[str, Any]] = []
        self._lock = threading.Lock()

    def run_schedule(self, started_at: float) -> None:
        for action in self.actions:
            delay = action.at_sec - (time.monotonic() - started_at)
            if delay > 0:
                time.sleep(delay)
            self.fire(action)

    def fire(self, action: FaultAction) -> None:
        record = {
            "kind": action.kind,
            "target": action.target,
            "at_sec": round(action.at_sec, 3),
            "ok": True,
            "detail": action.detail,
        }
        try:
            if self.execute_fn is not None:
                self.execute_fn(action)
            else:
                self._execute(action)
        except Exception as exc:  # noqa: BLE001 - fault failure is data, not a run abort
            record["ok"] = False
            record["error"] = str(exc)
            logger.warning(
                "fault execution failed kind=%s target=%s: %s", action.kind, action.target, exc
            )
        with self._lock:
            self.executed.append(record)
        logger.info(
            "fault executed kind=%s target=%s ok=%s", action.kind, action.target, record["ok"]
        )

    def _execute(self, action: FaultAction) -> None:
        raise ChaosError("no execute_fn wired; fault kind=%s not executed" % action.kind)


class ProcessFaultInjector:
    """Real process fault execution for PIDs this suite owns: SIGKILL,
    SIGSTOP/SIGCONT, socket close (partition), disk-full hook."""

    def __init__(
        self, pids: Dict[str, int], sockets: Optional[Dict[str, socket.socket]] = None
    ) -> None:
        self.pids = dict(pids)
        self.sockets = dict(sockets or {})
        self.disk_full_cb: Optional[Callable[[], None]] = None

    def execute(self, action: FaultAction) -> None:
        if action.kind == "kill9":
            pid = self.pids[action.target]
            os.kill(pid, signal.SIGKILL)
            logger.warning("kill -9 delivered target=%s pid=%d", action.target, pid)
        elif action.kind == "sigstop":
            pid = self.pids[action.target]
            os.kill(pid, signal.SIGSTOP)
            if action.duration_sec > 0:
                threading.Timer(action.duration_sec, self._sigcont, args=(action.target,)).start()
        elif action.kind == "partition":
            sock = self.sockets.get(action.target)
            if sock is not None:
                sock.close()
            logger.warning(
                "network partition applied target=%s detail=%s", action.target, action.detail
            )
        elif action.kind == "disk_full":
            if self.disk_full_cb is None:
                raise ChaosError("disk_full fault wired without disk_full_cb")
            self.disk_full_cb()
        else:
            raise ChaosError("unknown fault kind %r" % action.kind)

    def _sigcont(self, target: str) -> None:
        pid = self.pids.get(target)
        if pid is not None:
            try:
                os.kill(pid, signal.SIGCONT)
                logger.info("sigcont delivered target=%s pid=%d", target, pid)
            except ProcessLookupError:
                pass


# ---------------------------------------------------------------------------
# Retry worker
# ---------------------------------------------------------------------------


def submit_with_backoff(
    submit_fn: Callable[[str, Dict[str, Any]], Any],
    job: Dict[str, Any],
    max_retries: int = DEFAULT_MAX_RETRIES,
    base_sec: float = DEFAULT_RETRY_BASE_SEC,
) -> Dict[str, Any]:
    """Exponential backoff submission; exhaustion -> FAILED_SAFE record.

    submit_fn(job_id, payload) either returns a terminal-state dict
    ({state: DELIVERED|DELIVERED_DEGRADED|ABORTED}) or raises. 429-style
    rejection (dict with state=RETRYING, retry_after) retries without
    counting as failure. Never raises: exhaustion is a FAILED_SAFE record,
    never a silent hang."""
    job_id = str(job.get("job_id", ""))
    attempt = 0
    while True:
        attempt += 1
        try:
            result = submit_fn(job_id, job)
            state = str(result.get("state", "")) if isinstance(result, dict) else ""
            if state == "RETRYING":
                if attempt > max_retries:
                    logger.error(
                        "job %s retry budget exhausted (attempt %d) -> FAILED_SAFE", job_id, attempt
                    )
                    return {
                        "job_id": job_id,
                        "state": FAILED_SAFE,
                        "attempts": attempt,
                        "reason": "max retry exhaustion",
                    }
                delay = base_sec * (2 ** (attempt - 1))
                time.sleep(delay)
                continue
            if state in (DELIVERED, DELIVERED_DEGRADED, ABORTED, FAILED_SAFE):
                return {"job_id": job_id, "state": state, "attempts": attempt}
            return {
                "job_id": job_id,
                "state": FAILED_SAFE,
                "attempts": attempt,
                "reason": "malformed submit result: %r" % (result,),
            }
        except Exception as exc:  # noqa: BLE001 - transport faults are retryable chaos input
            if attempt > max_retries:
                logger.error(
                    "job %s submit failed after %d attempts: %s -> FAILED_SAFE",
                    job_id,
                    attempt,
                    exc,
                )
                return {
                    "job_id": job_id,
                    "state": FAILED_SAFE,
                    "attempts": attempt,
                    "reason": "submit error: %s" % exc,
                }
            delay = base_sec * (2 ** (attempt - 1))
            time.sleep(delay)


# ---------------------------------------------------------------------------
# Invariant checks
# ---------------------------------------------------------------------------


@dataclass
class InvariantViolation:
    check: str
    detail: str


class InvariantChecker:
    """Pluggable invariant checks; every violation is recorded, never
    raised mid-run (run completes, report fails)."""

    def __init__(
        self,
        rss_cap_mb: int = DEFAULT_RSS_CAP_MB,
        rss_reader: Optional[Callable[[int], int]] = None,
    ) -> None:
        self.rss_cap_mb = rss_cap_mb
        self.rss_reader = rss_reader

    def check_rss(self, pid: int) -> Optional[InvariantViolation]:
        """Zero-OOM invariant: per-process RSS capped. Reads /proc-free via
        injected reader (macOS/Linux differ); default resource.getrusage
        on self."""
        if self.rss_reader is None:
            import resource
            import sys

            raw = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
            # macOS reports ru_maxrss in BYTES, Linux in KB — normalize to MB.
            rss_kb = raw / 1024.0 if sys.platform == "darwin" else float(raw)
        else:
            rss_kb = float(self.rss_reader(pid))
        rss_mb = rss_kb / 1024.0
        if rss_mb > self.rss_cap_mb:
            return InvariantViolation(
                check="rss_cap",
                detail="pid=%d rss=%.1fMB cap=%dMB" % (pid, rss_mb, self.rss_cap_mb),
            )
        return None

    def check_fault_coverage(
        self,
        scheduled: List[FaultAction],
        executed: List[Dict[str, Any]],
    ) -> List[InvariantViolation]:
        """Chaos-dose delivery (issue #354): every scheduled fault must
        appear in the executed record (ok or recorded failure both count —
        a recorded failure is evidence; silence is not). Uncovered faults
        mean the soak proved nothing about that fault class while claiming
        a green SLA."""
        out: List[InvariantViolation] = []
        executed_keys = {
            (str(rec.get("kind", "")), str(rec.get("target", "")), float(rec.get("at_sec", 0.0)))
            for rec in executed
        }
        for action in scheduled:
            key = (action.kind, action.target, float(action.at_sec))
            if key not in executed_keys:
                out.append(
                    InvariantViolation(
                        check="fault_coverage",
                        detail="scheduled fault not executed: kind=%s target=%s at_sec=%.3f"
                        % (action.kind, action.target, action.at_sec),
                    )
                )
        return out

    def check_soak_mix(self, outcomes: Dict[str, int]) -> List[InvariantViolation]:
        """Ch.12 80/15/5 mix as a gated invariant (issue #354): a run that
        is 100% DELIVERED with no fault pressure passes nothing."""
        total = sum(outcomes.get(s, 0) for s in SOAK_MIX_TARGET)
        if total < 10:
            return []
        out: List[InvariantViolation] = []
        for state, target in SOAK_MIX_TARGET.items():
            share = outcomes.get(state, 0) / total
            if abs(share - target) > SOAK_MIX_TOLERANCE:
                out.append(
                    InvariantViolation(
                        check="soak_mix",
                        detail="state=%s share=%.2f target=%.2f tolerance=%.2f"
                        % (state, share, target, SOAK_MIX_TOLERANCE),
                    )
                )
        return out

    def check_fsm(self, transitions: List[Dict[str, Any]]) -> List[InvariantViolation]:
        """Zero state corruption: every recorded edge is in FSM_EDGES."""
        out: List[InvariantViolation] = []
        for t in transitions:
            frm = str(t.get("from", ""))
            to = str(t.get("to", ""))
            if frm == "<START>":
                if to not in FSM_EDGES:
                    out.append(
                        InvariantViolation(check="fsm", detail="invalid initial state %r" % to)
                    )
                continue
            allowed = FSM_EDGES.get(frm)
            if allowed is None:
                out.append(InvariantViolation(check="fsm", detail="unknown source state %r" % frm))
            elif to not in allowed:
                out.append(
                    InvariantViolation(
                        check="fsm", detail="illegal transition %r -> %r" % (frm, to)
                    )
                )
        return out

    def check_orphans(self, expected_pids: List[int]) -> List[InvariantViolation]:
        """No orphaned soffice-style processes: every expected pid either
        exited (killed, expected) or is a direct child — none re-parented
        to init while still running."""
        out: List[InvariantViolation] = []
        for pid in expected_pids:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                continue
            except PermissionError:
                out.append(
                    InvariantViolation(check="orphans", detail="pid=%d alive but not owned" % pid)
                )
                continue
            ppid = self._ppid_of(pid)
            if ppid == 1:
                out.append(
                    InvariantViolation(check="orphans", detail="pid=%d orphaned to init" % pid)
                )
        return out

    @staticmethod
    def _ppid_of(pid: int) -> int:
        try:
            with open("/proc/%d/status" % pid, "r", encoding="utf-8") as fh:
                for line in fh:
                    if line.startswith("PPid:"):
                        return int(line.split()[1])
        except OSError:
            pass
        return -1

    def check_tenant_leak(self, artifacts: List[Dict[str, Any]]) -> List[InvariantViolation]:
        """Zero tenant cross-leak: each artifact's tenant id must not appear
        in another tenant's artifact content/log fields."""
        out: List[InvariantViolation] = []
        by_tenant: Dict[str, List[str]] = {}
        for art in artifacts:
            tenant = str(art.get("tenant_id", ""))
            blob = (
                json.dumps(art.get("content", ""), ensure_ascii=False)
                + "|"
                + str(art.get("log", ""))
            )
            by_tenant.setdefault(tenant, []).append(blob)
        for tenant, blobs in by_tenant.items():
            if not tenant:
                continue
            marker = "X-Tenant-Id: %s" % tenant
            for other, other_blobs in by_tenant.items():
                if other == tenant:
                    continue
                for blob in other_blobs:
                    if marker in blob:
                        out.append(
                            InvariantViolation(
                                check="tenant_leak",
                                detail="tenant %s marker found in %s artifacts" % (tenant, other),
                            )
                        )
        return out

    def check_admission_fired(self, stats: Dict[str, int]) -> List[InvariantViolation]:
        """429 limit actually fired when the queue filled (and only then)."""
        out: List[InvariantViolation] = []
        rejected = int(stats.get("rejected_429", 0))
        if rejected <= 0:
            out.append(
                InvariantViolation(
                    check="admission_429", detail="queue-full condition never produced a 429"
                )
            )
        return out


# FSM transition table (ch.12: valid office dispatch FSM edges).
FSM_EDGES: Dict[str, Tuple[str, ...]] = {
    "QUEUED": ("RUNNING", "ABORTED"),
    "RUNNING": ("DELIVERED", "DELIVERED_DEGRADED", "ABORTED", "FAILED_SAFE"),
    "RETRYING": ("RUNNING", "FAILED_SAFE", "ABORTED"),
}


# ---------------------------------------------------------------------------
# Orchestrator + report
# ---------------------------------------------------------------------------


@dataclass
class SoakReport:
    started_at: float = 0.0
    duration_sec: float = 0.0
    submitted: int = 0
    admitted: int = 0
    rejected_429: int = 0
    outcomes: Dict[str, int] = field(default_factory=dict)
    faults_executed: List[Dict[str, Any]] = field(default_factory=list)
    violations: List[InvariantViolation] = field(default_factory=list)
    passed: bool = False

    def to_payload(self) -> Dict[str, Any]:
        return {
            "started_at": self.started_at,
            "duration_sec": self.duration_sec,
            "submitted": self.submitted,
            "admitted": self.admitted,
            "rejected_429": self.rejected_429,
            "outcomes": dict(self.outcomes),
            "faults_executed": list(self.faults_executed),
            "violations": [{"check": v.check, "detail": v.detail} for v in self.violations],
            "passed": self.passed,
        }

    def mix_within_target(self) -> bool:
        """Ch.12 soak mix: DELIVERED/DEGRADED/ABORTED within tolerance of
        the 80/15/5 target (only when enough outcomes exist to matter)."""
        total = sum(self.outcomes.get(s, 0) for s in SOAK_MIX_TARGET)
        if total < 10:
            return True
        for state, target in SOAK_MIX_TARGET.items():
            share = self.outcomes.get(state, 0) / total
            if abs(share - target) > SOAK_MIX_TOLERANCE:
                return False
        return True


class ChaosOrchestrator:
    """Runs the load shape + fault schedule against injectable submit/fault
    seams; checks invariants continuously; produces SoakReport.

    submit_fn(job_id, payload) -> {"state": ...} | raises; admission is
    applied before submit (gate.release after terminal state)."""

    def __init__(
        self,
        config: ChaosConfig,
        submit_fn: Callable[[str, Dict[str, Any]], Any],
        fault_injector: Optional[ScriptedFaultInjector] = None,
        checker: Optional[InvariantChecker] = None,
        state_reader: Optional[Callable[[], List[Dict[str, Any]]]] = None,
        rss_reader: Optional[Callable[[int], int]] = None,
    ) -> None:
        self.config = config
        self.submit_fn = submit_fn
        self.fault_injector = fault_injector
        self.checker = checker or InvariantChecker(
            rss_cap_mb=config.rss_cap_mb, rss_reader=rss_reader
        )
        self.state_reader = state_reader
        self.gate = BoundedAdmissionGate(config.max_queue_depth)
        self.transitions: List[Dict[str, Any]] = []
        self.fault_thread: Optional[threading.Thread] = None

    def run(self) -> SoakReport:
        started = time.monotonic()
        report = SoakReport(started_at=time.time(), duration_sec=self.config.duration_sec)
        rng = random.Random(self.config.seed)
        stop_at = started + self.config.duration_sec
        if self.fault_injector is not None:
            self.fault_thread = threading.Thread(
                target=self.fault_injector.run_schedule, args=(started,), daemon=True
            )
            self.fault_thread.start()
        results: List[Dict[str, Any]] = []
        results_lock = threading.Lock()
        seq = [0]
        seq_lock = threading.Lock()

        def worker() -> None:
            while time.monotonic() < stop_at:
                with seq_lock:
                    seq[0] += 1
                    n = seq[0]
                job_id = "chaos-%d" % n
                tenant = self.config.tenants[n % len(self.config.tenants)]
                payload = {
                    "job_id": job_id,
                    "tenant_id": tenant,
                    "X-Tenant-Id": tenant,
                    "route": "DELIVERED"
                    if rng.random() < 0.8
                    else ("DEGRADED" if rng.random() < 0.75 else "ABORT"),
                }
                decision = self.gate.admit(job_id)
                if not decision.admitted:
                    time.sleep(decision.retry_after_sec)
                    continue
                self.transitions.append({"from": "<START>", "to": "QUEUED", "job_id": job_id})
                self.transitions.append({"from": "QUEUED", "to": "RUNNING", "job_id": job_id})
                try:
                    outcome = submit_with_backoff(
                        self.submit_fn,
                        payload,
                        max_retries=self.config.max_retries,
                        base_sec=self.config.retry_base_sec,
                    )
                finally:
                    self.gate.release()
                with results_lock:
                    results.append(outcome)
                    report.outcomes[outcome["state"]] = report.outcomes.get(outcome["state"], 0) + 1
                self.transitions.append(
                    {"from": "RUNNING", "to": outcome["state"], "job_id": job_id}
                )

        threads = [
            threading.Thread(target=worker, daemon=True) for _ in range(self.config.concurrency)
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        if self.fault_thread is not None:
            self.fault_thread.join(timeout=5.0)
        report.duration_sec = round(time.monotonic() - started, 3)

        stats = self.gate.stats()
        # Issue #434: the zero-OOM invariant was checked nowhere during a
        # soak — the checker existed but run() never called check_rss.
        rss_violation = self.checker.check_rss(os.getpid())
        if rss_violation is not None:
            report.violations.append(rss_violation)
        report.submitted = seq[0]
        report.admitted = stats["admitted"]
        report.rejected_429 = stats["rejected_429"]
        if self.fault_injector is not None:
            report.faults_executed = list(self.fault_injector.executed)
            # Issue #354: dose-delivery reconciliation — a scheduled fault
            # that never fired (at_sec beyond duration, sleeping injector,
            # empty schedule) is a violation, not a silent green pass.
            report.violations.extend(
                self.checker.check_fault_coverage(
                    self.fault_injector.actions, report.faults_executed
                )
            )
        report.violations.extend(self.checker.check_fsm(self.transitions))
        if self.config.enforce_admission_429:
            report.violations.extend(self.checker.check_admission_fired(stats))
        if self.state_reader is not None:
            report.violations.extend(self.checker.check_tenant_leak(self.state_reader()))
        if self.config.enforce_soak_mix:
            report.violations.extend(self.checker.check_soak_mix(report.outcomes))
        report.passed = not report.violations
        if not report.mix_within_target():
            logger.warning("soak mix off target: %s", report.outcomes)
        logger.info(
            "soak done submitted=%d admitted=%d 429=%d outcomes=%s violations=%d passed=%s",
            report.submitted,
            report.admitted,
            report.rejected_429,
            report.outcomes,
            len(report.violations),
            report.passed,
        )
        return report


def write_report(report: SoakReport, report_path: str) -> None:
    path = Path(report_path).expanduser()
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(report.to_payload(), ensure_ascii=False) + "\n")


def run_soak(
    config: ChaosConfig,
    submit_fn: Callable[[str, Dict[str, Any]], Any],
    fault_injector: Any = None,
    state_reader: Optional[Callable[[], List[Dict[str, Any]]]] = None,
    rss_reader: Optional[Callable[[int], int]] = None,
    report_path: str = "",
) -> SoakReport:
    """One entry point. Scaled configs (seconds) for CI; 72h default for
    the production soak. Report persists to JSONL when report_path given."""
    orchestrator = ChaosOrchestrator(
        config,
        submit_fn,
        fault_injector=fault_injector
        if isinstance(fault_injector, ScriptedFaultInjector)
        else None,
        checker=InvariantChecker(rss_cap_mb=config.rss_cap_mb, rss_reader=rss_reader),
        state_reader=state_reader,
        rss_reader=rss_reader,
    )
    report = orchestrator.run()
    if report_path:
        write_report(report, report_path)
    return report
