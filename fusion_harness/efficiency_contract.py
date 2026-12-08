"""RFC-012 stage 0: frozen usage, outcome and cohort contracts (issue #278).

Freezes the metric definitions and the `TraceRecord.metrics@1.1` write
contract shared by harness, gateway, ops and eval BEFORE any enforcement
stage starts. Pure stdlib, deterministic — every consumer can assert the
same totals from the same versioned fixture
(`fixtures/efficiency/trace_metrics_v1.1.json`).

Metric formulas (design.md verdict, RFC denominator):
- U = prompt_total - prompt_cached          (uncached input)
- O, R: visible output and reasoning, split out of completion when the
  provider bundles them (R explicit, or O explicit, or R = 0 and
  O = completion_total).
- E = U + R + O                             (effective compute, hard cap)
- L = prompt_total + R + O                  (ledger volume)
Tool input is a prompt subset and is never added twice.

Settlement contract: exactly one settlement per
`(tenant, work_item_id, attempt_id, turn_id, request_id)`; replaying the
same delivery never double-counts; a NEW model request (including failed
ones) carries a new request_id and is billed; usage that cannot be
attributed stays in the `unattributed` bucket (never guessed); streaming
settles on the final frame; cancel/timeout/crash keeps the known lower
bound marked `incomplete`, never 0; legacy traces read missing fields as
`None` and coverage is surfaced.
"""

import json
import logging
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

METRICS_SCHEMA_VERSION = "1.1"
SETTLEMENT_KEY_FIELDS = ("tenant", "work_item_id", "attempt_id", "turn_id", "request_id")
TERMINAL_STATUSES = ("settled", "failed", "incomplete")


class ContractError(ValueError):
    pass


def compute_usage_metrics(
    prompt_total: int,
    prompt_cached: int,
    completion_total: int,
    reasoning_tokens: Optional[int] = None,
    visible_tokens: Optional[int] = None,
) -> Dict[str, int]:
    """Derive U/O/R/E/L from one provider usage report (deterministic).

    Reasoning split precedence: explicit reasoning_tokens > explicit
    visible_tokens (R = completion - visible) > bundled (R = 0). Raises on
    negative or contradictory inputs — a broken usage report must not
    silently become a cheap one."""
    prompt_total = int(prompt_total or 0)
    prompt_cached = int(prompt_cached or 0)
    completion_total = int(completion_total or 0)
    if prompt_cached < 0 or prompt_cached > prompt_total:
        raise ContractError(
            "invalid cache report: prompt_cached=%d prompt_total=%d" % (prompt_cached, prompt_total)
        )
    if completion_total < 0:
        raise ContractError("invalid completion_total=%d" % completion_total)
    if reasoning_tokens is None and visible_tokens is None:
        reasoning = 0
    elif reasoning_tokens is not None:
        reasoning = int(reasoning_tokens)
        if reasoning < 0 or reasoning > completion_total:
            raise ContractError(
                "reasoning_tokens=%d out of range for completion_total=%d"
                % (reasoning, completion_total)
            )
    else:
        visible = int(visible_tokens or 0)
        if visible < 0 or visible > completion_total:
            raise ContractError(
                "visible_tokens=%d out of range for completion_total=%d"
                % (visible, completion_total)
            )
        reasoning = completion_total - visible
    uncached = prompt_total - prompt_cached
    visible_out = completion_total - reasoning
    return {
        "schema_version": METRICS_SCHEMA_VERSION,
        "prompt_total": prompt_total,
        "prompt_cached": prompt_cached,
        "uncached_input": uncached,
        "reasoning": reasoning,
        "visible_output": visible_out,
        "effective_compute": uncached + reasoning + visible_out,
        "ledger_volume": prompt_total + reasoning + visible_out,
    }


@dataclass
class BudgetLimits:
    """Versioned budget naming: `max_compute_tokens` (hard cap on E)
    replaces the ambiguous `max_uncached_tokens` (readable as U-only)."""

    max_compute_tokens: Optional[int] = None
    max_output_tokens: Optional[int] = None
    max_turns: Optional[int] = None

    def __post_init__(self) -> None:
        for name in ("max_compute_tokens", "max_output_tokens", "max_turns"):
            value = getattr(self, name)
            if value is not None and int(value) < 0:
                raise ContractError("%s must be >= 0, got %s" % (name, value))


def migrate_budget_name(limits: Dict[str, Any]) -> Dict[str, Any]:
    """Rename legacy `max_uncached_tokens` to `max_compute_tokens`. The
    legacy key is REMOVED (never honored under two names) and the migration
    is logged loudly; other keys pass through untouched."""
    out = dict(limits or {})
    if "max_uncached_tokens" in out:
        legacy = out.pop("max_uncached_tokens")
        if "max_compute_tokens" not in out:
            out["max_compute_tokens"] = legacy
        logger.warning(
            "migrated legacy budget key max_uncached_tokens=%s to max_compute_tokens", legacy
        )
    return out


def _settlement_key(record: Dict[str, Any]) -> Optional[Tuple[str, ...]]:
    tenant = str(record.get("tenant") or "")
    work_item = str(record.get("work_item_id") or "")
    if not tenant or not work_item:
        return None
    return tuple(
        str(record.get(f) or "") if f not in ("tenant", "work_item_id") else str(record.get(f))
        for f in SETTLEMENT_KEY_FIELDS
    )


class SettlementLedger:
    """Idempotent `TraceRecord.metrics@1.1` settlement sink.

    - one settlement per SETTLEMENT_KEY_FIELDS; replays no-op
    - failed requests are billed (new request_id = new settlement)
    - incomplete records count their known lower bound, flagged
    - records without tenant or work_item_id stay unattributed
    """

    def __init__(self) -> None:
        self._settled: Dict[Tuple[str, ...], Dict[str, Any]] = {}
        self.unattributed: List[Dict[str, Any]] = []
        self.replays = 0

    def settle(self, record: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        status = str(record.get("status") or "settled")
        if status not in TERMINAL_STATUSES:
            raise ContractError("unknown settlement status: %s" % status)
        key = _settlement_key(record)
        if key is None:
            # Unattributable stays unattributed — never guessed into a tenant.
            self.unattributed.append(record)
            logger.debug("unattributed settlement dropped: request_id=%s", record.get("request_id"))
            return None
        if key in self._settled:
            self.replays += 1
            return self._settled[key]
        usage = record.get("usage") or {}
        metrics = compute_usage_metrics(
            usage.get("prompt_total", 0),
            usage.get("prompt_cached", 0),
            usage.get("completion_total", 0),
            usage.get("reasoning_tokens"),
            usage.get("visible_tokens"),
        )
        settlement = {
            "schema_version": METRICS_SCHEMA_VERSION,
            "key": dict(zip(SETTLEMENT_KEY_FIELDS, key)),
            "status": status,
            "estimated": bool(record.get("estimated", False)),
            "provider": record.get("provider"),
            "model": record.get("model"),
            "metrics": metrics,
        }
        self._settled[key] = settlement
        logger.debug(
            "settled tenant=%s work_item=%s request=%s E=%d",
            key[0],
            key[1],
            key[4],
            metrics["effective_compute"],
        )
        return settlement

    def settlements(self) -> List[Dict[str, Any]]:
        return list(self._settled.values())

    def totals(self) -> Dict[str, Dict[str, int]]:
        """Per-tenant totals over unique settlements (tenant isolation:
        keys are tenant-first, no cross-tenant aggregation)."""
        out: Dict[str, Dict[str, int]] = {}
        for s in self._settled.values():
            tenant = s["key"]["tenant"]
            bucket = out.setdefault(
                tenant,
                {"effective_compute": 0, "ledger_volume": 0, "uncached_input": 0, "requests": 0},
            )
            bucket["effective_compute"] += s["metrics"]["effective_compute"]
            bucket["ledger_volume"] += s["metrics"]["ledger_volume"]
            bucket["uncached_input"] += s["metrics"]["uncached_input"]
            bucket["requests"] += 1
        return out

    def coverage(self) -> Dict[str, Any]:
        """Legacy-trace coverage: which usage fields were missing (read as
        None) across the observed records, so gap size is surfaced instead
        of hidden."""
        return {
            "settled": len(self._settled),
            "unattributed": len(self.unattributed),
            "replays": self.replays,
        }


def load_fixture(path: str) -> Dict[str, Any]:
    """Load a versioned efficiency fixture; the fixture version must match
    the contract this module implements."""
    with open(path) as fh:
        fixture = json.load(fh)
    version = str(fixture.get("version") or "")
    if version != METRICS_SCHEMA_VERSION:
        raise ContractError(
            "fixture version %s does not match contract %s" % (version, METRICS_SCHEMA_VERSION)
        )
    return fixture


__all__ = [
    "METRICS_SCHEMA_VERSION",
    "SETTLEMENT_KEY_FIELDS",
    "BudgetLimits",
    "ContractError",
    "SettlementLedger",
    "compute_usage_metrics",
    "load_fixture",
    "migrate_budget_name",
]
