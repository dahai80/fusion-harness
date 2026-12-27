from __future__ import annotations

import json
import logging
import sqlite3
import threading
import time
import uuid
from dataclasses import dataclass

logger = logging.getLogger(__name__)

# Durable timers (always-on agent primitive, completes the gap table next
# to the event inbox #55): agent-scheduled follow-ups and recurring
# schedules that survive restart, fired into the EventInbox so the standard
# worker claim path picks them up like any other trigger. Wall-clock based
# (time.time) so timers survive host sleep the same way inbox staleness
# windows do. Recurring timers are reminders, not streams: after downtime a
# missed-slot timer fires once and jumps to the next future slot — no burst
# replay of missed intervals.
#
# Submit semantics: poll_and_submit submits first, then marks fired. A
# crash between the two can double-fire; the inbox dedup key
# (timer:<id>[:<fire_count>]) collapses that window to a no-op while the
# first event is still active, which is the same at-most-one-active-pending
# posture the inbox itself uses.

_SCHEMA = """
CREATE TABLE IF NOT EXISTS timers (
    timer_id TEXT PRIMARY KEY,
    source TEXT NOT NULL,
    payload TEXT NOT NULL,
    kind TEXT NOT NULL,
    interval_s REAL,
    due_at REAL NOT NULL,
    status TEXT NOT NULL,
    fire_count INTEGER NOT NULL DEFAULT 0,
    created_at REAL NOT NULL,
    last_fired_at REAL
)
"""


@dataclass
class Timer:
    timer_id: str
    source: str
    payload: dict
    kind: str
    interval_s: float | None
    due_at: float
    status: str
    fire_count: int
    created_at: float
    last_fired_at: float | None


class TimerStore:
    def __init__(self, path: str):
        self._path = path
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(path, check_same_thread=False)
        self._conn.execute(_SCHEMA)
        self._conn.execute("CREATE INDEX IF NOT EXISTS idx_timers_due ON timers (status, due_at)")
        self._conn.commit()
        logger.info("timer store opened path=%s", path)

    def schedule(
        self,
        source: str,
        payload: dict,
        *,
        delay_s: float | None = None,
        due_at: float | None = None,
        interval_s: float | None = None,
    ) -> str:
        # Exactly one trigger spec: delay_s (one-shot relative), due_at
        # (one-shot absolute), or interval_s (recurring). A past due_at is
        # rejected — an immediately-due timer should be an inbox submit,
        # not a timer.
        now = time.time()
        spec = [v for v in (delay_s, due_at, interval_s) if v is not None]
        if len(spec) != 1:
            raise ValueError("schedule requires exactly one of delay_s, due_at, interval_s")
        if delay_s is not None:
            if delay_s < 0:
                raise ValueError(f"delay_s must be >= 0, got {delay_s}")
            effective_due = now + float(delay_s)
            kind = "once"
        elif due_at is not None:
            if due_at <= now:
                raise ValueError(f"due_at must be in the future, got {due_at}")
            effective_due = float(due_at)
            kind = "once"
        else:
            if interval_s <= 0:
                raise ValueError(f"interval_s must be > 0, got {interval_s}")
            effective_due = now + float(interval_s)
            kind = "recur"
        timer_id = "tim_" + uuid.uuid4().hex[:12]
        with self._lock:
            self._conn.execute(
                "INSERT INTO timers (timer_id, source, payload, kind, interval_s,"
                " due_at, status, fire_count, created_at)"
                " VALUES (?, ?, ?, ?, ?, ?, 'active', 0, ?)",
                (
                    timer_id,
                    source,
                    json.dumps(payload),
                    kind,
                    float(interval_s) if interval_s is not None else None,
                    effective_due,
                    now,
                ),
            )
            self._conn.commit()
        logger.info(
            "timer scheduled id=%s source=%s kind=%s due_at=%.3f",
            timer_id,
            source,
            kind,
            effective_due,
        )
        return timer_id

    def poll_and_submit(self, inbox, *, now: float | None = None, limit: int = 100) -> int:
        # Fire every due timer into the inbox; returns the number of events
        # successfully submitted. Submit-first-then-mark: a submit failure
        # leaves the timer due so the next poll retries (logged loudly).
        if now is None:
            now = time.time()
        fired = 0
        while fired < limit:
            timer = self._claim_due(now)
            if timer is None:
                break
            fire_count = timer.fire_count + 1
            dedup_key = (
                f"timer:{timer.timer_id}:{fire_count}"
                if timer.kind == "recur"
                else f"timer:{timer.timer_id}"
            )
            try:
                inbox.submit(
                    "timer",
                    {
                        "timer_id": timer.timer_id,
                        "timer_source": timer.source,
                        "timer_payload": timer.payload,
                        "kind": timer.kind,
                        "fire_count": fire_count,
                        "due_at": timer.due_at,
                    },
                    dedup_key=dedup_key,
                )
            except Exception:
                logger.exception("timer submit failed id=%s — left due for retry", timer.timer_id)
                self._release(timer.timer_id)
                break
            self._mark_fired(timer.timer_id, now, timer.kind, timer.interval_s)
            fired += 1
        if fired:
            logger.info("timers fired n=%d at=%.3f", fired, now)
        return fired

    def _claim_due(self, now: float) -> Timer | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT timer_id, source, payload, kind, interval_s, due_at,"
                " status, fire_count, created_at, last_fired_at FROM timers"
                " WHERE status = 'active' AND due_at <= ?"
                " ORDER BY due_at, timer_id LIMIT 1",
                (now,),
            ).fetchone()
        if row is None:
            return None
        return self._row_to_timer(row)

    def _release(self, timer_id: str) -> None:
        # Submit failed: nothing to undo (the timer never left 'active');
        # kept as an explicit step so future claim-state changes cannot
        # silently strand failed submits.
        return

    def _mark_fired(self, timer_id: str, now: float, kind: str, interval_s: float | None) -> None:
        with self._lock:
            if kind == "recur":
                # Reminders, not streams: next slot is the first interval
                # boundary after now (missed slots during downtime are
                # skipped, never replayed as a burst).
                assert interval_s is not None
                next_due = max(
                    self._conn.execute(
                        "SELECT due_at FROM timers WHERE timer_id = ?", (timer_id,)
                    ).fetchone()[0]
                    + interval_s,
                    now + interval_s,
                )
                self._conn.execute(
                    "UPDATE timers SET fire_count = fire_count + 1, last_fired_at = ?,"
                    " due_at = ? WHERE timer_id = ?",
                    (now, next_due, timer_id),
                )
            else:
                self._conn.execute(
                    "UPDATE timers SET status = 'fired', fire_count = fire_count + 1,"
                    " last_fired_at = ? WHERE timer_id = ?",
                    (now, timer_id),
                )
            self._conn.commit()

    def cancel(self, timer_id: str) -> bool:
        with self._lock:
            cur = self._conn.execute(
                "UPDATE timers SET status = 'cancelled' WHERE timer_id = ? AND status = 'active'",
                (timer_id,),
            )
            self._conn.commit()
            cancelled = cur.rowcount > 0
        if cancelled:
            logger.info("timer cancelled id=%s", timer_id)
        return cancelled

    def get(self, timer_id: str) -> Timer | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT timer_id, source, payload, kind, interval_s, due_at,"
                " status, fire_count, created_at, last_fired_at FROM timers"
                " WHERE timer_id = ?",
                (timer_id,),
            ).fetchone()
        return self._row_to_timer(row) if row else None

    def due_timers(self, *, now: float | None = None) -> list[Timer]:
        if now is None:
            now = time.time()
        with self._lock:
            rows = self._conn.execute(
                "SELECT timer_id, source, payload, kind, interval_s, due_at,"
                " status, fire_count, created_at, last_fired_at FROM timers"
                " WHERE status = 'active' AND due_at <= ?"
                " ORDER BY due_at, timer_id",
                (now,),
            ).fetchall()
        return [self._row_to_timer(r) for r in rows]

    def _row_to_timer(self, r) -> Timer:
        return Timer(
            timer_id=r[0],
            source=r[1],
            payload=json.loads(r[2]),
            kind=r[3],
            interval_s=r[4],
            due_at=r[5],
            status=r[6],
            fire_count=r[7],
            created_at=r[8],
            last_fired_at=r[9],
        )

    def close(self) -> None:
        with self._lock:
            self._conn.close()
