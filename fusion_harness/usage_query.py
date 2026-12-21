"""usage.query read-only RPC for the cost dashboard (issue #335).

fusion-console v1.6 §5.4: the console SQLite cost ledger is retired —
the Cost dashboard queries harness usage.query directly (single
authoritative usage ledger), keyed by session_id / trace_id. Data is
populated by post_llm events (#317). Read-only, UDS-only, tenant-scoped.

Pure stdlib: in-memory ledger with optional SQLite persistence (same
stdlib sqlite3 pattern as the telemetry spool).
"""

import logging
import sqlite3
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional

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
_REQUEST_ID_INDEX = "CREATE UNIQUE INDEX IF NOT EXISTS idx_usage_request_id ON usage_rows(request_id) WHERE request_id != ''"


class UsageQueryError(Exception):
    pass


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


class UsageLedger:
    """Single authoritative usage ledger. Write via record_post_llm();
    read via query() — read-only for RPC consumers."""

    def __init__(self, path: str = "") -> None:
        self.path = path
        self._memory: List[UsageRow] = []
        self._seen: set = set()
        self._lock = threading.Lock()
        self.conn: Optional[sqlite3.Connection] = None
        if path:
            Path(path).expanduser().parent.mkdir(parents=True, exist_ok=True)
            self.conn = sqlite3.connect(str(Path(path).expanduser()), check_same_thread=False)
            self.conn.execute(_SCHEMA)
            self.conn.execute(_REQUEST_ID_INDEX)
            self.conn.commit()
            cur = self.conn.execute("SELECT request_id FROM usage_rows WHERE request_id != ''")
            for (rid,) in cur.fetchall():
                self._seen.add(rid)

    def record_post_llm(self, event: Any, cost_usd: float = 0.0, tenant_id: str = "") -> bool:
        payload = event.to_payload() if hasattr(event, "to_payload") else dict(event)
        trace = payload.get("trace_context", {}) or {}
        request_id = str(payload.get("request_id", "") or payload.get("event_id", ""))
        agent_name = str(trace.get("agent_name", "") or "")
        source = ("agent:" + agent_name) if agent_name else str(payload.get("provider", "") or "")
        if not tenant_id:
            tenant_id = str(payload.get("tenant_id", "") or "")
        with self._lock:
            if request_id and request_id in self._seen:
                logger.info("duplicate request_id %s skipped", request_id)
                return False
            # Issue #383: the event contract reports metered_tokens as the
            # UNCACHED billable figure (cached already excluded), so
            # subtracting cached_tokens again double-counted the discount
            # and went negative on cache-heavy calls. With the explicit
            # split, tokens_in = metered - completion; without it, clamp
            # the legacy derivation at zero.
            metered = int(payload.get("metered_tokens", 0) or 0)
            completion = int(payload.get("completion_tokens", 0) or 0)
            if payload.get("completion_tokens") is not None:
                tokens_in = max(0, metered - completion)
            else:
                tokens_in = max(0, metered - int(payload.get("cached_tokens", 0) or 0))
            row = UsageRow(
                timestamp=time.time(),
                model=payload.get("model", ""),
                tokens_in=tokens_in,
                tokens_out=completion,
                cost_usd=cost_usd,
                source=source,
                trace_id=trace.get("dispatch_id", "") or request_id,
                session_id=trace.get("work_item_id", ""),
                tenant_id=tenant_id,
                raw_tokens=int(payload.get("raw_tokens", 0)),
                cached_tokens=int(payload.get("cached_tokens", 0)),
            )
            # Issue #383: with SQLite attached, _rows() reads only the DB —
            # appending to _memory too grows it unbounded for the process
            # lifetime and is never read.
            if self.conn is None:
                self._memory.append(row)
            if request_id:
                self._seen.add(request_id)
            if self.conn is not None:
                with self.conn:
                    self.conn.execute(
                        "INSERT INTO usage_rows (timestamp, model, tokens_in, tokens_out, cost_usd, source, trace_id, session_id, tenant_id, raw_tokens, cached_tokens, request_id) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                        (
                            row.timestamp,
                            row.model,
                            row.tokens_in,
                            row.tokens_out,
                            row.cost_usd,
                            row.source,
                            row.trace_id,
                            row.session_id,
                            row.tenant_id,
                            row.raw_tokens,
                            row.cached_tokens,
                            request_id,
                        ),
                    )
        return True

    def _rows(self) -> List[UsageRow]:
        if self.conn is None:
            return list(self._memory)
        with self._lock:
            cur = self.conn.execute(
                "SELECT timestamp, model, tokens_in, tokens_out, cost_usd, source, trace_id, session_id, tenant_id, raw_tokens, cached_tokens FROM usage_rows ORDER BY timestamp"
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
    ) -> Dict[str, Any]:
        """usage.query RPC. Tenant-scoped: when tenant_id is given, only
        that tenant's rows are returned (cross-tenant isolation)."""
        if granularity and granularity not in ("hour", "day"):
            raise UsageQueryError("granularity must be hour|day")
        rows = self._rows()
        if tenant_id:
            rows = [r for r in rows if r.tenant_id == tenant_id]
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
