from __future__ import annotations

import json
import logging
import sqlite3
import threading
import time
import uuid
from dataclasses import dataclass

logger = logging.getLogger(__name__)

# Durable event inbox (always-on agent primitive #1, Anthropic guide
# 2026-11-13): every event source writes to one durable list; a single worker
# claims batches and starts runs. The inbox is the source of truth — a worker
# crash loses nothing because claimed-but-unfinished events are reclaimed to
# pending after a staleness window. Complements LifecycleBus (per-session,
# in-memory) and TeamRuntime mailboxes (per-member, team-scoped): this module
# is the cross-run, cross-source trigger surface.
#
# Dedup contract: a non-null dedup_key matches an existing ACTIVE event
# (pending or claimed) and returns its id instead of inserting; after the
# event reaches a terminal state (done/failed) the key is free again.

_SCHEMA = """
CREATE TABLE IF NOT EXISTS inbox_events (
    event_id TEXT PRIMARY KEY,
    source TEXT NOT NULL,
    payload TEXT NOT NULL,
    dedup_key TEXT,
    status TEXT NOT NULL,
    created_at REAL NOT NULL,
    claimed_at REAL,
    attempts INTEGER NOT NULL DEFAULT 0,
    last_error TEXT NOT NULL DEFAULT ''
)
"""
_ACTIVE_STATUSES = ("pending", "claimed")


@dataclass
class InboxEvent:
    event_id: str
    source: str
    payload: dict
    dedup_key: str | None
    status: str
    created_at: float
    claimed_at: float | None
    attempts: int
    last_error: str


class EventInbox:
    def __init__(self, path: str):
        self._path = path
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(path, check_same_thread=False)
        self._conn.execute(_SCHEMA)
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_inbox_dedup ON inbox_events (dedup_key, status)"
        )
        self._conn.commit()
        logger.info("event inbox opened path=%s", path)

    def submit(self, source: str, payload: dict, dedup_key: str | None = None) -> str:
        now = time.time()
        with self._lock:
            if dedup_key is not None:
                row = self._conn.execute(
                    "SELECT event_id FROM inbox_events WHERE dedup_key = ? AND status IN (?, ?)",
                    (dedup_key, *_ACTIVE_STATUSES),
                ).fetchone()
                if row is not None:
                    logger.debug("event inbox dedup hit key=%s existing=%s", dedup_key, row[0])
                    return row[0]
            event_id = "evt_" + uuid.uuid4().hex[:12]
            self._conn.execute(
                "INSERT INTO inbox_events (event_id, source, payload, dedup_key, status, created_at)"
                " VALUES (?, ?, ?, ?, 'pending', ?)",
                (event_id, source, json.dumps(payload), dedup_key, now),
            )
            self._conn.commit()
        logger.info("event inbox submit id=%s source=%s dedup=%s", event_id, source, dedup_key)
        return event_id

    def claim_batch(self, limit: int = 10, worker: str = "") -> list[InboxEvent]:
        now = time.time()
        with self._lock:
            rows = self._conn.execute(
                "SELECT event_id, source, payload, dedup_key, status, created_at, claimed_at,"
                " attempts, last_error FROM inbox_events WHERE status = 'pending'"
                " ORDER BY created_at, event_id LIMIT ?",
                (limit,),
            ).fetchall()
            claimed: list[InboxEvent] = []
            for r in rows:
                self._conn.execute(
                    "UPDATE inbox_events SET status = 'claimed', claimed_at = ?, attempts = attempts + 1"
                    " WHERE event_id = ?",
                    (now, r[0]),
                )
                claimed.append(
                    InboxEvent(
                        event_id=r[0],
                        source=r[1],
                        payload=json.loads(r[2]),
                        dedup_key=r[3],
                        status="claimed",
                        created_at=r[5],
                        claimed_at=now,
                        attempts=r[7] + 1,
                        last_error=r[8],
                    )
                )
            self._conn.commit()
        if claimed:
            logger.info("event inbox claimed n=%d worker=%s", len(claimed), worker or "anonymous")
        return claimed

    def reclaim_stale(self, older_than_s: float = 60.0) -> int:
        # Crash recovery: claimed events whose claimed_at is older than the
        # window go back to pending so a fresh worker can re-pick them.
        cutoff = time.time() - older_than_s
        with self._lock:
            cur = self._conn.execute(
                "UPDATE inbox_events SET status = 'pending', claimed_at = NULL"
                " WHERE status = 'claimed' AND claimed_at IS NOT NULL AND claimed_at < ?",
                (cutoff,),
            )
            self._conn.commit()
            n = cur.rowcount
        if n:
            logger.warning(
                "event inbox reclaimed stale claims n=%d older_than_s=%.1f", n, older_than_s
            )
        return n

    def complete(self, event_id: str) -> None:
        self._set_terminal(event_id, "done", "")

    def fail(self, event_id: str, error: str = "") -> None:
        self._set_terminal(event_id, "failed", error)

    def _set_terminal(self, event_id: str, status: str, error: str) -> None:
        with self._lock:
            cur = self._conn.execute(
                "UPDATE inbox_events SET status = ?, last_error = ? WHERE event_id = ?",
                (status, error, event_id),
            )
            self._conn.commit()
            if cur.rowcount == 0:
                raise KeyError(f"unknown inbox event: {event_id}")
        logger.info("event inbox %s id=%s error=%r", status, event_id, error)

    def pending_count(self) -> int:
        with self._lock:
            row = self._conn.execute(
                "SELECT COUNT(*) FROM inbox_events WHERE status = 'pending'"
            ).fetchone()
        return row[0]

    def get(self, event_id: str) -> InboxEvent | None:
        with self._lock:
            r = self._conn.execute(
                "SELECT event_id, source, payload, dedup_key, status, created_at, claimed_at,"
                " attempts, last_error FROM inbox_events WHERE event_id = ?",
                (event_id,),
            ).fetchone()
        if r is None:
            return None
        return InboxEvent(
            event_id=r[0],
            source=r[1],
            payload=json.loads(r[2]),
            dedup_key=r[3],
            status=r[4],
            created_at=r[5],
            claimed_at=r[6],
            attempts=r[7],
            last_error=r[8],
        )

    def close(self) -> None:
        with self._lock:
            self._conn.close()
