"""Bounded offline spool for deck-run telemetry (issue #307).

SQLite WAL table `telemetry_spool(event_id PK, body_bytes, created_at,
attempts, next_retry_at)`. Defaults: max_events 1000, TTL 7d, max_attempts
8. Nack backoff 30s→60s→…→1h cap (honors Retry-After); poison events are
discarded at max_attempts. Body bytes are stored RAW — flush re-signs with
a fresh timestamp/nonce, old HMAC headers are never cached.

Pure stdlib (sqlite3).
"""

import logging
import sqlite3
import time
from typing import Any, List, Optional, Tuple

logger = logging.getLogger(__name__)

DEFAULT_MAX_EVENTS = 1000
DEFAULT_TTL_SEC = 7 * 86400
DEFAULT_MAX_ATTEMPTS = 8
BACKOFF_BASE_SEC = 30
BACKOFF_CAP_SEC = 3600

_SCHEMA = """
CREATE TABLE IF NOT EXISTS telemetry_spool (
    event_id TEXT PRIMARY KEY,
    body_bytes BLOB NOT NULL,
    created_at REAL NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0,
    next_retry_at REAL NOT NULL DEFAULT 0
)
"""


class TelemetrySpool:
    def __init__(
        self,
        path: str,
        max_events: int = DEFAULT_MAX_EVENTS,
        ttl_sec: int = DEFAULT_TTL_SEC,
        max_attempts: int = DEFAULT_MAX_ATTEMPTS,
    ) -> None:
        self.max_events = max_events
        self.ttl_sec = ttl_sec
        self.max_attempts = max_attempts
        self.conn = sqlite3.connect(path)
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA synchronous=NORMAL")
        self.conn.execute(_SCHEMA)
        self.conn.commit()
        self._prune_expired()

    def _prune_expired(self) -> None:
        cutoff = time.time() - self.ttl_sec
        cur = self.conn.execute("DELETE FROM telemetry_spool WHERE created_at < ?", (cutoff,))
        if cur.rowcount:
            logger.info("spool pruned %d expired event(s)", cur.rowcount)
        self.conn.commit()

    def push(self, event_id: str, body: Any) -> None:
        """Enqueue one event; drops the OLDEST event when at capacity."""
        import json as _json

        if isinstance(body, bytes):
            body_bytes = body
        else:
            body_bytes = _json.dumps(body, sort_keys=True, separators=(",", ":")).encode("utf-8")
        now = time.time()
        with self.conn:
            self.conn.execute("DELETE FROM telemetry_spool WHERE event_id = ?", (event_id,))
            count = self.conn.execute("SELECT COUNT(*) FROM telemetry_spool").fetchone()[0]
            if count >= self.max_events:
                oldest = self.conn.execute(
                    "SELECT event_id FROM telemetry_spool ORDER BY created_at LIMIT 1"
                ).fetchone()
                if oldest:
                    self.conn.execute(
                        "DELETE FROM telemetry_spool WHERE event_id = ?", (oldest[0],)
                    )
                    logger.warning("spool at capacity; dropped oldest event %s", oldest[0])
            self.conn.execute(
                "INSERT INTO telemetry_spool (event_id, body_bytes, created_at, attempts, next_retry_at) VALUES (?, ?, ?, 0, 0)",
                (event_id, sqlite3.Binary(body_bytes), now),
            )

    def due(self, now: Optional[float] = None) -> List[Tuple[str, bytes]]:
        now = time.time() if now is None else now
        rows = self.conn.execute(
            "SELECT event_id, body_bytes FROM telemetry_spool WHERE next_retry_at <= ? ORDER BY created_at",
            (now,),
        ).fetchall()
        return [(r[0], bytes(r[1])) for r in rows]

    def ack(self, event_id: str) -> None:
        with self.conn:
            self.conn.execute("DELETE FROM telemetry_spool WHERE event_id = ?", (event_id,))

    def update_body(self, event_id: str, body_bytes: bytes) -> bool:
        """Replace the stored body without resetting attempts/backoff
        (issue #400: replay progress must not erase retry history)."""
        with self.conn:
            cur = self.conn.execute(
                "UPDATE telemetry_spool SET body_bytes = ? WHERE event_id = ?",
                (sqlite3.Binary(body_bytes), event_id),
            )
            if cur.rowcount:
                return True
        logger.warning("spool update_body missed event %s", event_id)
        return False

    def nack(self, event_id: str, retry_after_sec: Optional[float] = None) -> bool:
        """Record a failed attempt; schedules the next retry with exponential
        backoff (30s→60s→…→1h cap) unless Retry-After says otherwise. Returns
        True if the event was discarded as a poison pill."""
        with self.conn:
            row = self.conn.execute(
                "SELECT attempts FROM telemetry_spool WHERE event_id = ?", (event_id,)
            ).fetchone()
            if row is None:
                return False
            delay = (
                min(BACKOFF_CAP_SEC, BACKOFF_BASE_SEC * (2 ** max(0, row[0])))
                if retry_after_sec is None
                else float(retry_after_sec)
            )
            attempts = row[0] + 1
            if attempts >= self.max_attempts:
                self.conn.execute("DELETE FROM telemetry_spool WHERE event_id = ?", (event_id,))
                logger.error(
                    "spool discarded poison event %s after %d attempts", event_id, attempts
                )
                return True
            self.conn.execute(
                "UPDATE telemetry_spool SET attempts = ?, next_retry_at = ? WHERE event_id = ?",
                (attempts, time.time() + delay, event_id),
            )
        return False

    def size(self) -> int:
        return self.conn.execute("SELECT COUNT(*) FROM telemetry_spool").fetchone()[0]

    def close(self) -> None:
        self.conn.close()
