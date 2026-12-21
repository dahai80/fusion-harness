"""Zero-dependency subprocess gate probe (issue #310, core-research-1215).

`HarnessSession` wraps command execution into structured `GateResult`
records: timing, timeout, duration budget, error-tail truncation, and
append-only JSONL persistence. `record_custom_gate` covers gates that are
not shell commands (HTTP smoke tests, schema validation, red-line checks).
`all_passed` is the single verdict the cowork pipeline consumes.

Pure stdlib, no model calls.
"""

import json
import logging
import subprocess
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)

STAGES = ("CODING", "TESTING", "DEPLOYING")
TIMEOUT_EXIT_CODE = 124
DEFAULT_MAX_ERROR_CHARS = 1200
DEFAULT_CMD_TIMEOUT_SEC = 45


class ProbeError(Exception):
    pass


@dataclass
class GateResult:
    order_id: str
    stage: str
    gate_name: str
    passed: bool
    exit_code: int
    duration_ms: int
    metrics: Dict[str, Any] = field(default_factory=dict)
    failure_summary: Optional[str] = None
    recorded_at: str = ""
    timed_out: bool = False
    duration_ok: bool = True

    def __post_init__(self) -> None:
        if self.stage not in STAGES:
            raise ProbeError("unknown stage %r; expected one of %s" % (self.stage, STAGES))
        if not self.recorded_at:
            self.recorded_at = datetime.now(timezone.utc).isoformat()


def _decode_stream(data: object) -> str:
    """TimeoutExpired stream attributes may be str, bytes, or None
    (bytes when the platform buffered before the timeout fired)."""
    if data is None:
        return ""
    if isinstance(data, bytes):
        return data.decode("utf-8", "replace")
    return str(data)


def _truncate_tail(text: str, max_chars: int) -> str:
    """Keep the LAST max_chars — the error tail carries the highest
    signal-to-noise ratio."""
    text = text or ""
    if max_chars <= 0 or len(text) <= max_chars:
        return text
    return text[-max_chars:]


class HarnessSession:
    def __init__(
        self,
        order_id: str,
        worktree_path: str = "",
        log_path: str = "",
        max_error_chars: int = DEFAULT_MAX_ERROR_CHARS,
    ) -> None:
        if not order_id:
            raise ProbeError("order_id is required")
        self.order_id = order_id
        self.worktree_path = worktree_path
        self.max_error_chars = max_error_chars
        self.log_path = (
            Path(log_path)
            if log_path
            else Path.home() / ".fusion" / "harness" / ("%s.jsonl" % order_id)
        )
        self.results: List[GateResult] = []

    def _persist(self, result: GateResult) -> None:
        """Append-only JSONL; one record per line. Persistence failure is
        logged loudly but never corrupts the in-memory verdict."""
        self.results.append(result)
        try:
            self.log_path.parent.mkdir(parents=True, exist_ok=True)
            with open(self.log_path, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(asdict(result), sort_keys=True) + "\n")
        except OSError as exc:
            logger.error("gate record persistence failed for %s: %s", result.gate_name, exc)

    def run_cmd_gate(
        self,
        stage: str,
        gate_name: str,
        cmd: List[str],
        timeout_sec: float = DEFAULT_CMD_TIMEOUT_SEC,
        max_duration_ms: Optional[int] = None,
    ) -> GateResult:
        """Run one command gate: subprocess with timeout (exit_code 124 on
        timeout), duration budget (duration_ok=False fails the gate even on
        exit 0), error-tail truncation, JSONL persistence."""
        if not cmd:
            raise ProbeError("cmd must be a non-empty argument list")
        started = time.monotonic()
        timed_out = False
        try:
            proc = subprocess.run(  # noqa: S603 - caller-owned command list
                cmd,
                cwd=self.worktree_path or None,
                capture_output=True,
                text=True,
                timeout=timeout_sec,
            )
            exit_code = proc.returncode
            stderr_tail = _truncate_tail(proc.stderr or "", self.max_error_chars)
            stdout_tail = _truncate_tail(proc.stdout or "", self.max_error_chars)
        except subprocess.TimeoutExpired as exc:
            timed_out = True
            exit_code = TIMEOUT_EXIT_CODE
            stderr_tail = _truncate_tail(_decode_stream(exc.stderr), self.max_error_chars)
            stdout_tail = _truncate_tail(_decode_stream(exc.stdout), self.max_error_chars)
            logger.warning(
                "cmd gate timed out after %.0fs (stderr=%dB stdout=%dB raw)",
                timeout_sec,
                len(exc.stderr or b"" if isinstance(exc.stderr, bytes) else exc.stderr or ""),
                len(exc.stdout or b"" if isinstance(exc.stdout, bytes) else exc.stdout or ""),
            )
        duration_ms = int((time.monotonic() - started) * 1000)
        duration_ok = True if max_duration_ms is None else duration_ms <= max_duration_ms
        passed = (exit_code == 0) and duration_ok and not timed_out
        failure_summary = None
        if not passed:
            parts = []
            if timed_out:
                parts.append("command timed out after %.0fs" % timeout_sec)
            if not duration_ok:
                parts.append(
                    "duration budget exceeded: %dms > %dms" % (duration_ms, max_duration_ms)
                )
            if exit_code != 0 and not timed_out:
                parts.append("exit_code=%d" % exit_code)
                detail = stderr_tail or stdout_tail
                if detail:
                    parts.append(detail)
            elif timed_out:
                # Timeout keeps BOTH stream tails — partial progress on each
                # stream before the kill is the only failure signal left.
                if stderr_tail:
                    parts.append(stderr_tail)
                if stdout_tail and stdout_tail != stderr_tail:
                    parts.append(stdout_tail)
            failure_summary = _truncate_tail("\n".join(parts), self.max_error_chars)
            logger.warning("cmd gate %s failed: %s", gate_name, (failure_summary or "")[:200])
        else:
            logger.info("cmd gate %s passed in %dms", gate_name, duration_ms)
        result = GateResult(
            order_id=self.order_id,
            stage=stage,
            gate_name=gate_name,
            passed=passed,
            exit_code=exit_code,
            duration_ms=duration_ms,
            metrics={"timed_out": timed_out, "duration_ok": duration_ok},
            failure_summary=failure_summary,
            timed_out=timed_out,
            duration_ok=duration_ok,
        )
        self._persist(result)
        return result

    def record_custom_gate(
        self,
        stage: str,
        gate_name: str,
        passed: bool,
        duration_ms: int = 0,
        metrics: Optional[Dict[str, Any]] = None,
        failure_summary: Optional[str] = None,
    ) -> GateResult:
        """Record a gate that was evaluated outside this process (HTTP smoke
        test, schema validation, red-line check) into the same ledger."""
        result = GateResult(
            order_id=self.order_id,
            stage=stage,
            gate_name=gate_name,
            passed=bool(passed),
            exit_code=0 if passed else 1,
            duration_ms=int(duration_ms),
            metrics=dict(metrics or {}),
            failure_summary=failure_summary,
        )
        if not passed:
            logger.warning("custom gate %s failed: %s", gate_name, (failure_summary or "")[:200])
        self._persist(result)
        return result

    @property
    def all_passed(self) -> bool:
        return bool(self.results) and all(r.passed for r in self.results)

    def load_log(self) -> List[Dict[str, Any]]:
        """Read back the JSONL ledger (verify persistence in tests/audits)."""
        if not self.log_path.exists():
            return []
        out = []
        for line in self.log_path.read_text(encoding="utf-8").splitlines():
            if line.strip():
                out.append(json.loads(line))
        return out
