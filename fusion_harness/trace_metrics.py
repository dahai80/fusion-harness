# RFC-012 stage 0 reference implementation: TraceRecord.metrics@1.1.
# Contract: docs/contracts/rfc012-trace-metrics-v1.1.md
# One settlement per (tenant, work_item_id, attempt_id, turn_id, request_id);
# replay is idempotent; failed/new requests are billed; uncorrelatable usage
# stays unattributed; cancel/timeout keeps a known lower bound (incomplete,
# never 0); legacy traces read missing fields as null with coverage.
# Pure stdlib — gateway/ops/eval re-implement the same math over the shared
# fixture and must reach identical totals.

from __future__ import annotations

import json
import logging
import sys
from typing import Any

logger = logging.getLogger(__name__)

SCHEMA_VERSION = "1.1"

# Settlement status values. "incomplete" marks a cancel/timeout/crash lower
# bound — downstream must never read it as 0 or as complete usage.
STATUS_COMPLETE = "complete"
STATUS_INCOMPLETE = "incomplete"

# Identity tuple fields; usage fields read by settle_usage.
IDENTITY_FIELDS = ("tenant", "work_item_id", "attempt_id", "turn_id", "request_id")


def _num(value: Any) -> int | None:
    if value is None:
        return None
    try:
        n = int(value)
    except (TypeError, ValueError):
        return None
    return n if n >= 0 else None


def settle_usage(record: dict[str, Any]) -> dict[str, Any]:
    # Compute U/R/O/E/L per design.md. Missing numeric fields stay None
    # (legacy trace) — coverage tracking handles them downstream; nothing is
    # imputed to 0. A record with no usage at all is unattributable evidence,
    # not free.
    prompt_total = _num(record.get("prompt_total"))
    prompt_cached = _num(record.get("prompt_cached"))
    completion_total = _num(record.get("completion_total"))
    completion_reasoning = _num(record.get("completion_reasoning"))
    tool_tokens = _num(record.get("tool_tokens"))
    tool_output_tokens = _num(record.get("tool_output_tokens"))

    out: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "prompt_total": prompt_total,
        "prompt_cached": None,
        "uncached_input": None,
        "reasoning": None,
        "visible_output": None,
        "effective_compute": None,
        "ledger_volume": None,
        "tool_tokens": tool_tokens,
        "tool_output_tokens": tool_output_tokens,
        "tool_input_added": False,
        "status": record.get("status") or STATUS_COMPLETE,
    }

    if prompt_total is not None:
        if prompt_cached is not None:
            if prompt_cached > prompt_total:
                raise ValueError(
                    f"trace_metrics: prompt_cached {prompt_cached} > prompt_total {prompt_total}"
                )
            out["prompt_cached"] = prompt_cached
            out["uncached_input"] = prompt_total - prompt_cached
        else:
            # Cache split unknown: treat the whole prompt as uncached is a
            # guess — keep null and let coverage report the gap.
            out["uncached_input"] = None

    if completion_total is not None:
        if completion_reasoning is not None:
            if completion_reasoning > completion_total:
                raise ValueError(
                    "trace_metrics: completion_reasoning "
                    f"{completion_reasoning} > completion_total {completion_total}"
                )
            out["reasoning"] = completion_reasoning
            out["visible_output"] = completion_total - completion_reasoning
        else:
            # Reasoning bundled but unsplit: O and R unknown individually.
            out["visible_output"] = None
            out["reasoning"] = None

    if None not in (out["uncached_input"], out["reasoning"], out["visible_output"]):
        out["effective_compute"] = out["uncached_input"] + out["reasoning"] + out["visible_output"]
        out["ledger_volume"] = (prompt_total or 0) + out["reasoning"] + out["visible_output"]
    elif out["status"] == STATUS_INCOMPLETE:
        # Known lower bound only: settle what is individually known, never
        # fill the unknown parts with 0 — the E field stays a partial sum
        # flagged by status.
        partial = sum(
            v
            for v in (out["uncached_input"], out["reasoning"], out["visible_output"])
            if v is not None
        )
        out["effective_compute"] = partial if partial > 0 else None
    return out


class SettlementLedger:
    # Idempotent accumulation keyed by the settlement identity. add() returns
    # True when the record was newly settled, False for a replayed duplicate.
    def __init__(self) -> None:
        self._seen: set[tuple[Any, ...]] = set()
        self._rows: list[dict[str, Any]] = []

    @staticmethod
    def identity(record: dict[str, Any]) -> tuple[Any, ...]:
        return tuple(record.get(f) for f in IDENTITY_FIELDS)

    def add(self, record: dict[str, Any], settled: dict[str, Any] | None = None) -> bool:
        key = self.identity(record)
        if key in self._seen:
            logger.debug("trace_metrics: duplicate delivery ignored %s", key)
            return False
        self._seen.add(key)
        row = {
            "identity": dict(zip(IDENTITY_FIELDS, key)),
            "metrics": settled or settle_usage(record),
        }
        self._rows.append(row)
        return True

    def __len__(self) -> int:
        return len(self._rows)

    UNATTRIBUTED = "unattributed"

    def totals(self, tenant: str | None = None) -> dict[str, Any]:
        # tenant=None -> grand total over every settlement.
        # tenant=<name> -> only that tenant's fully-attributed rows.
        # tenant=UNATTRIBUTED -> rows missing tenant or work_item_id; they are
        # never mixed into a named tenant's totals.
        if tenant == self.UNATTRIBUTED:
            rows = [
                r
                for r in self._rows
                if not r["identity"]["tenant"] or not r["identity"]["work_item_id"]
            ]
        elif tenant is not None:
            rows = [
                r
                for r in self._rows
                if r["identity"]["tenant"] == tenant and r["identity"]["work_item_id"]
            ]
        else:
            rows = list(self._rows)
        agg = {
            "settlements": len(rows),
            "prompt_total": 0,
            "prompt_cached": 0,
            "reasoning": 0,
            "visible_output": 0,
            "uncached_input": 0,
            "effective_compute": 0,
            "ledger_volume": 0,
            "incomplete_count": 0,
            "coverage_full": 0,
        }
        for r in rows:
            m = r["metrics"]
            for f in (
                "prompt_total",
                "prompt_cached",
                "reasoning",
                "visible_output",
                "uncached_input",
                "effective_compute",
                "ledger_volume",
            ):
                if m.get(f) is not None:
                    agg[f] += m[f]
            if m.get("status") == STATUS_INCOMPLETE:
                agg["incomplete_count"] += 1
            # Coverage: a settlement is "full" when every 1.1 field was present.
            if (
                None
                not in (
                    m["prompt_total"],
                    m["prompt_cached"],
                    m["reasoning"],
                    m["visible_output"],
                    m["tool_tokens"],
                )
                and m.get("status") == STATUS_COMPLETE
            ):
                agg["coverage_full"] += 1
        total = agg["settlements"]
        agg["coverage"] = round(agg["coverage_full"] / total, 4) if total else None
        return agg


class GuardedTraceMetrics:
    """Issue #435: publish TraceRecord.metrics.tool_output_tokens from the
    GUARDED copy entering context (GuardedToolOutput.kept_tokens — RFC-012
    context-share measures what the model actually reads, not the raw
    return), alongside prompt_total, per trace/attempt.

    Duplicate deliveries (same attempt + request_id) count once; multi-turn
    traces aggregate. bloat_ratio = sum(tool_output_tokens)/sum(prompt_total)
    — a zero or missing denominator is None (unknown), never 0 and never a
    pass."""

    def __init__(self, trace_id: str = "") -> None:
        self.trace_id = trace_id
        self._seen: set[tuple[Any, Any]] = set()
        self._tool_output_tokens = 0
        self._tool_original_tokens = 0
        self._tool_calls = 0
        self._prompt_total: int | None = None

    def record_tool_output(
        self,
        attempt_id: str,
        request_id: str,
        kept_tokens: int,
        original_tokens: int,
    ) -> bool:
        key = (attempt_id, request_id)
        if key in self._seen:
            logger.debug("guarded-trace: duplicate delivery ignored %s", key)
            return False
        self._seen.add(key)
        self._tool_output_tokens += max(0, int(kept_tokens))
        self._tool_original_tokens += max(0, int(original_tokens))
        self._tool_calls += 1
        return True

    def record_guarded_output(self, attempt_id: str, request_id: str, guarded: Any) -> bool:
        return self.record_tool_output(
            attempt_id,
            request_id,
            kept_tokens=getattr(guarded, "kept_tokens", 0),
            original_tokens=getattr(guarded, "original_tokens", 0),
        )

    def record_prompt_total(self, prompt_total: int) -> None:
        self._prompt_total = int(prompt_total)

    def bloat_ratio(self) -> float | None:
        if self._prompt_total is None or self._prompt_total <= 0:
            return None
        return round(self._tool_output_tokens / self._prompt_total, 6)

    def export(self) -> dict[str, Any]:
        out = {
            "schema_version": SCHEMA_VERSION,
            "trace_id": self._trace_id_safe(),
            "tool_output_tokens": self._tool_output_tokens,
            "tool_original_tokens": self._tool_original_tokens,
            "tool_calls": self._tool_calls,
            "prompt_total": self._prompt_total,
            "tool_bloat_ratio": self.bloat_ratio(),
        }
        logger.info(
            "guarded-trace export trace=%s tool_output=%d prompt_total=%s ratio=%s",
            out["trace_id"],
            out["tool_output_tokens"],
            out["prompt_total"],
            out["tool_bloat_ratio"],
        )
        return out

    def _trace_id_safe(self) -> str:
        return self.trace_id or "unattributed"


def _assert_close(name: str, got: Any, want: Any, errors: list[str], ctx: str) -> None:
    if got != want:
        errors.append(f"{ctx}: {name} got {got!r} want {want!r}")


def validate_fixture(path: str) -> list[str]:
    # Recompute every expected number from raw usage. Independent consumers
    # (gateway/ops/eval) port this function; the fixture is the shared truth.
    with open(path, encoding="utf-8") as f:
        doc = json.load(f)
    errors: list[str] = []
    if doc.get("schema_version") != SCHEMA_VERSION or doc.get("contract") != "TraceRecord.metrics":
        errors.append(f"fixture: bad header {doc.get('contract')}@{doc.get('schema_version')}")
    ledgers: dict[str, SettlementLedger] = {}
    for case in doc.get("cases", []):
        ctx = f"case {case.get('name')}"
        # scope ties cases into one shared ledger (tenant-isolation cases);
        # default keeps every case independent.
        scope = case.get("scope") or case.get("name")
        ledger = ledgers.setdefault(scope, SettlementLedger())
        for rec in case.get("records", []):
            try:
                settled = settle_usage(rec)
            except ValueError as exc:
                errors.append(f"{ctx}: {exc}")
                continue
            ledger.add(rec, settled)
            exp = rec.get("expect_metrics")
            if exp:
                for field, want in exp.items():
                    _assert_close(field, settled.get(field), want, errors, ctx)
        exp_totals = case.get("expect_totals")
        if exp_totals is not None:
            if "totals_for_tenant" in case:
                tenant = case.get("totals_for_tenant")
                if tenant is None:
                    tenant = SettlementLedger.UNATTRIBUTED
            else:
                tenant = None
            got = ledgers[scope].totals(tenant)
            for field, want in exp_totals.items():
                _assert_close(field, got.get(field), want, errors, ctx)
    return errors


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        print("usage: python3 -m fusion_harness.trace_metrics <fixture.json>", file=sys.stderr)
        return 2
    errors = validate_fixture(argv[1])
    if errors:
        for e in errors:
            print(f"FAIL {e}", file=sys.stderr)
        print(f"fixture validation: {len(errors)} error(s)", file=sys.stderr)
        return 1
    print(f"fixture validation OK: {argv[1]}")
    return 0


if __name__ == "__main__":
    logging.basicConfig(level=logging.WARNING)
    sys.exit(main(sys.argv))


__all__ = [
    "SCHEMA_VERSION",
    "STATUS_COMPLETE",
    "STATUS_INCOMPLETE",
    "IDENTITY_FIELDS",
    "settle_usage",
    "GuardedTraceMetrics",
    "SettlementLedger",
    "validate_fixture",
    "main",
]
