"""usage.query read-only RPC for the cost dashboard (issue #335).

fusion-console v1.6 §5.4: the console SQLite cost ledger is retired —
the Cost dashboard queries harness usage.query directly (single
authoritative usage ledger), keyed by session_id / trace_id. Data is
populated by post_llm events (#317). Read-only, UDS-only, tenant-scoped.

Pure stdlib: in-memory ledger with optional SQLite persistence (same
stdlib sqlite3 pattern as the telemetry spool).
"""

import hashlib
import json
import logging
import math
import sqlite3
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional

from fusion_harness.post_llm_push import (
    USAGE_SETTLEMENT_SCHEMA,
    _declares_settlement,
    _read_settlement_identity,
)

logger = logging.getLogger(__name__)

DEFAULT_LEDGER_PATH = "~/.fusion-harness/usage.db"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS usage_rows (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    timestamp REAL NOT NULL,
    model TEXT NOT NULL,
    tokens_in INTEGER NOT NULL,
    tokens_out INTEGER NOT NULL,
    cost_usd REAL NOT NULL DEFAULT 0,
    source TEXT NOT NULL DEFAULT "",
    trace_id TEXT NOT NULL DEFAULT "",
    session_id TEXT NOT NULL DEFAULT "",
    tenant_id TEXT NOT NULL DEFAULT "",
    raw_tokens INTEGER NOT NULL DEFAULT 0,
    cached_tokens INTEGER NOT NULL DEFAULT 0,
    request_id TEXT NOT NULL DEFAULT ""
)
"""
_VERSIONED_REQUEST_ID_INDEX = """
CREATE UNIQUE INDEX IF NOT EXISTS idx_usage_versioned_tenant_request_id
ON usage_rows(tenant_id, request_id) WHERE request_id != '' AND identity_json != ''
"""
_LEGACY_REQUEST_ID_INDEX = """
CREATE UNIQUE INDEX IF NOT EXISTS idx_usage_unversioned_tenant_request_id
ON usage_rows(tenant_id, request_id) WHERE request_id != '' AND identity_json = ''
"""
_USAGE_COLUMNS = (
    "model, tokens_in, tokens_out, cost_usd, source, trace_id, session_id, tenant_id, "
    "raw_tokens, cached_tokens, identity_json"
)
_REPLAY_FIELDS = (
    "provider",
    "metered_tokens",
    "prompt_total",
    "generation_duration_ms",
    "abort",
    "error",
)
_LEGACY_TRACE_FIELDS = ("work_item_id", "dispatch_id", "brain_mode", "agent_name")


class UsageQueryError(ValueError):
    pass


def _unattributed_post_llm(payload: Dict[str, Any]) -> Dict[str, Any]:
    if _declares_settlement(payload):
        logger.warning("post_llm rejected: declared settlement on unauthenticated ingress")
        raise UsageQueryError("authoritative tenant required for declared settlement")
    return {k: v for k, v in payload.items() if k != "organization_id"}


@dataclass
class UsageRow:
    timestamp: float
    model: str
    tokens_in: int
    tokens_out: int
    cost_usd: float = 0.0
    source: str = ""
    trace_id: str = ""
    session_id: str = ""
    tenant_id: str = ""
    raw_tokens: int = 0
    cached_tokens: int = 0
    identity_json: str = ""
    legacy_tenant_label: str = ""


def _validate_versioned_usage(payload: Dict[str, Any]) -> None:
    for field in (
        "metered_tokens",
        "raw_tokens",
        "cached_tokens",
        "generation_duration_ms",
        "prompt_total",
        "completion_tokens",
    ):
        value = payload.get(field, 0)
        if type(value) is not int or value < 0:
            logger.warning("versioned usage rejected: invalid %s", field)
            raise UsageQueryError(f"{field} must be a nonnegative integer")
    for field in ("provider", "model"):
        value = payload.get(field)
        if not isinstance(value, str) or not value.strip():
            logger.warning("versioned usage rejected: invalid %s", field)
            raise UsageQueryError(f"{field} must be a nonempty string")
    if not isinstance(payload.get("abort", False), bool):
        logger.warning("versioned usage rejected: invalid abort")
        raise UsageQueryError("abort must be a boolean")
    if not isinstance(payload.get("error", ""), str):
        logger.warning("versioned usage rejected: invalid error")
        raise UsageQueryError("error must be a string")
    trace = payload.get("trace_context", {})
    if not isinstance(trace, dict) or any(
        not isinstance(trace.get(field, ""), str) for field in _LEGACY_TRACE_FIELDS
    ):
        logger.warning("versioned usage rejected: invalid trace_context")
        raise UsageQueryError("trace_context must contain string trace fields")


def _settlement_data(payload: Dict[str, Any], cost_usd: float, tenant_id: Optional[str]):
    identity = _read_settlement_identity(payload)
    if identity is not None:
        if not isinstance(tenant_id, str) or not tenant_id.strip():
            raise UsageQueryError("authoritative tenant required for declared settlement")
        if any(
            value != tenant_id
            for value in (identity.get("tenant_id", tenant_id), payload.get("tenant_id", tenant_id))
        ):
            raise UsageQueryError("settlement tenant mismatch")
        identity["tenant_id"] = tenant_id
        _validate_versioned_usage(payload)
        try:
            cost_usd = float(cost_usd) if type(cost_usd) in (int, float) else math.nan
        except OverflowError:
            cost_usd = math.inf
        if not math.isfinite(cost_usd) or cost_usd < 0:
            logger.warning("versioned usage rejected: invalid cost_usd")
            raise UsageQueryError("cost_usd must be a finite nonnegative number")
    elif tenant_id is None:
        tenant_id = ""
    trace = payload.get("trace_context", {}) or {}
    if not isinstance(trace, dict):
        raise UsageQueryError("trace_context must be an object")
    request_id = str(payload.get("request_id", "") or payload.get("event_id", ""))
    agent_name = str(trace.get("agent_name", "") or "")
    metered = int(payload.get("metered_tokens", 0) or 0)
    completion = int(payload.get("completion_tokens", 0) or 0)
    cached = int(payload.get("cached_tokens", 0))
    # #383: metered is already discounted, so subtract completion, not cached,
    # when the producer explicitly reports the split.
    tokens_in = max(
        0, metered - (completion if payload.get("completion_tokens") is not None else cached)
    )
    values = (
        payload.get("model", ""),
        tokens_in,
        completion,
        cost_usd,
        "agent:" + agent_name if agent_name else str(payload.get("provider", "") or ""),
        identity.get("trace_id", "")
        if identity is not None
        else trace.get("dispatch_id", "") or request_id,
        identity.get("session_id", "") if identity is not None else trace.get("work_item_id", ""),
        tenant_id,
        int(payload.get("raw_tokens", 0)),
        cached,
        json.dumps(identity, sort_keys=True) if identity is not None else "",
    )
    replay_fields = [payload.get(key) for key in _REPLAY_FIELDS]
    replay_fields.extend(trace.get(key) for key in _LEGACY_TRACE_FIELDS)
    fingerprint = hashlib.sha256(
        json.dumps(
            [values, replay_fields], sort_keys=True, separators=(",", ":"), allow_nan=False
        ).encode()
    ).hexdigest()
    return request_id, values, fingerprint


class UsageLedger:
    """Single authoritative usage ledger. Write via record_post_llm();
    read via query() — read-only for RPC consumers."""

    def __init__(self, path: str = "") -> None:
        self.path = path
        self._memory: List[UsageRow] = []
        self._seen: Dict[tuple, str] = {}
        self._lock = threading.Lock()
        self.conn: Optional[sqlite3.Connection] = None
        if path:
            Path(path).expanduser().parent.mkdir(parents=True, exist_ok=True)
            self.conn = sqlite3.connect(str(Path(path).expanduser()), check_same_thread=False)
            with self.conn:
                self.conn.execute("BEGIN IMMEDIATE")
                self.conn.execute(_SCHEMA)
                columns = {row[1] for row in self.conn.execute("PRAGMA table_info(usage_rows)")}
                for name in ("identity_json", "settlement_fingerprint", "legacy_tenant_label"):
                    if name not in columns:
                        self.conn.execute(
                            f"ALTER TABLE usage_rows ADD {name} TEXT NOT NULL DEFAULT ''"
                        )
                # Old ledgers cannot distinguish trusted scope from producer labels.
                migrated = self.conn.execute(
                    "UPDATE usage_rows SET legacy_tenant_label = tenant_id, tenant_id = '' "
                    "WHERE identity_json = '' AND settlement_fingerprint = '' AND tenant_id != ''"
                ).rowcount
                if migrated:
                    logger.info(
                        "usage ledger migration retained %d unverified tenant label(s)", migrated
                    )
                self.conn.execute(_VERSIONED_REQUEST_ID_INDEX)
                self.conn.execute(_LEGACY_REQUEST_ID_INDEX)
                self.conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_usage_legacy_request_id ON usage_rows(request_id) "
                    "WHERE request_id != '' AND settlement_fingerprint = '' AND identity_json = ''"
                )
                self.conn.execute("DROP INDEX IF EXISTS idx_usage_request_id")
                self.conn.execute("DROP INDEX IF EXISTS idx_usage_tenant_request_id")

    @staticmethod
    def _replay(matches: bool) -> bool:
        if not matches:
            logger.warning("usage settlement rejected: conflicting settlement replay")
            raise UsageQueryError("conflicting settlement replay")
        logger.debug("usage settlement replay skipped")
        return True

    def _check_replay(self, request_id: str, values: tuple, fingerprint: str) -> bool:
        if not request_id:
            return False
        versioned = bool(values[-1])
        scope = (values[7], request_id)
        if self.conn is None:
            saved_fingerprint = self._seen.get((versioned, *scope))
            return saved_fingerprint is not None and self._replay(saved_fingerprint == fingerprint)
        if not versioned:
            legacy = self.conn.execute(
                f"SELECT {_USAGE_COLUMNS} FROM usage_rows WHERE request_id = ? "
                "AND request_id != '' AND settlement_fingerprint = '' AND identity_json = ''",
                (request_id,),
            ).fetchone()
            if legacy is not None:
                # Pre-versioning, request IDs were globally unique. Compare the
                # retained projection without treating a tenant claim as scope.
                return self._replay(legacy[:7] == values[:7] and legacy[8:] == values[8:])
        namespace = "identity_json != ''" if versioned else "identity_json = ''"
        saved = self.conn.execute(
            f"SELECT {_USAGE_COLUMNS}, settlement_fingerprint FROM usage_rows "
            f"WHERE tenant_id = ? AND request_id = ? AND request_id != '' AND {namespace}",
            scope,
        ).fetchone()
        if saved is None:
            return False
        return self._replay(saved[-1] == fingerprint if saved[-1] else saved[:-1] == values)

    def _check_buffered_replay(self, request_id: str, values: tuple, fingerprint: str) -> bool:
        with self._lock:
            return self._check_replay(request_id, values, fingerprint)

    def record_post_llm(
        self, event: Any, cost_usd: float = 0.0, tenant_id: Optional[str] = None
    ) -> bool:
        payload = event.to_payload() if hasattr(event, "to_payload") else dict(event)
        request_id, values, fingerprint = _settlement_data(payload, cost_usd, tenant_id)
        key = (bool(values[-1]), values[7], request_id)
        # Legacy readers can filter a producer's label, but it has no authority
        # and is excluded from both the settlement scope and fingerprint.
        label = str(payload.get("tenant_id", "") or "") if not tenant_id else ""
        row_data = (time.time(), *values, label)
        with self._lock:
            if self.conn is None:
                if self._check_replay(request_id, values, fingerprint):
                    return False
                self._memory.append(UsageRow(*row_data))
                if request_id:
                    self._seen[key] = fingerprint
                return True
            with self.conn:
                self.conn.execute("BEGIN IMMEDIATE")
                if self._check_replay(request_id, values, fingerprint):
                    return False
                self.conn.execute(
                    f"INSERT INTO usage_rows (timestamp, {_USAGE_COLUMNS}, legacy_tenant_label, "
                    "request_id, settlement_fingerprint) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (*row_data, request_id, fingerprint),
                )
                return True

    def _rows(self) -> List[UsageRow]:
        if self.conn is None:
            return list(self._memory)
        with self._lock:
            cur = self.conn.execute(
                f"SELECT timestamp, {_USAGE_COLUMNS}, legacy_tenant_label "
                "FROM usage_rows ORDER BY timestamp"
            )
            return [UsageRow(*r) for r in cur.fetchall()]

    def query(
        self,
        session_id: str = "",
        trace_id: str = "",
        user: str = "",
        since: float = 0.0,
        until: float = 0.0,
        granularity: str = "",
        tenant_id: str = "",
        *,
        include_settlements: bool = True,
    ) -> Dict[str, Any]:
        """usage.query RPC. Tenant-scoped: when tenant_id is given, only
        that tenant's rows are returned (cross-tenant isolation)."""
        if granularity and granularity not in ("hour", "day"):
            raise UsageQueryError("granularity must be hour|day")
        rows = self._rows()
        if not include_settlements:
            rows = [r for r in rows if not r.identity_json]
        if tenant_id:
            rows = [
                r
                for r in rows
                if r.tenant_id == tenant_id
                or (not include_settlements and r.legacy_tenant_label == tenant_id)
            ]
        if session_id:
            rows = [r for r in rows if r.session_id == session_id]
        if trace_id:
            rows = [r for r in rows if r.trace_id == trace_id]
        if user:
            rows = [r for r in rows if r.source == user]
        if since:
            rows = [r for r in rows if r.timestamp >= since]
        if until:
            rows = [r for r in rows if r.timestamp <= until]
        if granularity:
            rows = self._aggregate(rows, granularity)
        total = {
            "tokens_in": sum(r.tokens_in for r in rows),
            "tokens_out": sum(r.tokens_out for r in rows),
            "cost_usd": round(sum(r.cost_usd for r in rows), 6),
        }
        return {
            "rows": [
                {
                    "timestamp": r.timestamp,
                    # Console v1.6 wire keys (#394): ts + session_id.
                    "ts": r.timestamp,
                    "session_id": r.session_id,
                    "model": r.model,
                    "tokens_in": r.tokens_in,
                    "tokens_out": r.tokens_out,
                    "cost_usd": r.cost_usd,
                    "source": r.source,
                    "trace_id": r.trace_id,
                    **(
                        {
                            "schema": USAGE_SETTLEMENT_SCHEMA,
                            "task_identity": json.loads(r.identity_json),
                        }
                        if r.identity_json
                        else {}
                    ),
                }
                for r in rows
            ],
            "total": total,
        }

    def _aggregate(self, rows: List[UsageRow], granularity: str) -> List[UsageRow]:
        buckets: Dict[int, UsageRow] = {}
        step = 3600 if granularity == "hour" else 86400
        for r in rows:
            bucket = int(r.timestamp // step) * step
            if bucket not in buckets:
                buckets[bucket] = UsageRow(
                    timestamp=float(bucket),
                    model=r.model,
                    tokens_in=0,
                    tokens_out=0,
                    cost_usd=0.0,
                    source=r.source,
                    trace_id=r.trace_id,
                )
            agg = buckets[bucket]
            agg.tokens_in += r.tokens_in
            agg.tokens_out += r.tokens_out
            agg.cost_usd = round(agg.cost_usd + r.cost_usd, 6)
        return [buckets[k] for k in sorted(buckets)]

    def close(self) -> None:
        if self.conn is not None:
            self.conn.close()
