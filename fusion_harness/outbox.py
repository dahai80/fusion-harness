"""Transactional outbox + idempotent command receipts + startup reconcile.

Issue #11: t3code reliability core, Python-native, stdlib-only (sqlite3).
Semantics mapping:
- t3code EventSink one-transaction persist  -> OutboxStore.commit_step()
  (run events + side-effect enqueue commit in ONE sqlite transaction)
- t3code EffectWorker claim/execute/settle  -> OutboxStore.claim_next() /
  settle() with persisted available_at backoff (at-least-once delivery)
- t3code idempotent command receipts        -> OutboxStore.record_command()
  (a replayed command_id is a no-op returning the recorded result;
  backed by policies.ReceiptCache — #13 single idempotency ownership)
- t3code ProviderRuntimeRecoveryService     -> OutboxStore.reconcile()
  (expired leases requeue, orphaned-run effects retire)

Crash model: WAL + synchronous=FULL — a kill -9 between commit_step and
effect execution loses nothing; the effect is re-delivered on restart and
consumers dedupe via receipts / (run_id, node_id, action) receipt keys.

Issue #233 settle semantics: settle(ok=True) records "the effect fn
returned normally" — it NEVER means "the external world verified". When a
fn's response is lost before its external commit lands, workers must
settle(outcome="unknown"): the row returns to pending with backoff instead
of silently claiming done while the world holds no effect. Redelivery
after crash-before-settle duplicates external effects unless execution is
guarded — use execute_effect_guarded(), which wraps fn in the outbox's
ReceiptCache keyed on the effect receipt_key (default posture).
"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import time
from dataclasses import dataclass
from typing import Any, Callable

from fusion_harness.policies import ReceiptCache, idempotency_key

logger = logging.getLogger(__name__)

_SCHEMA_VERSION = 1

_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS run_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL,
    type TEXT NOT NULL,
    payload TEXT,
    created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS outbox (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    receipt_key TEXT NOT NULL,
    run_id TEXT NOT NULL DEFAULT '',
    node_id TEXT NOT NULL DEFAULT '',
    action TEXT NOT NULL,
    payload TEXT,
    status TEXT NOT NULL DEFAULT 'pending',
    available_at REAL NOT NULL,
    lease_expires REAL NOT NULL DEFAULT 0,
    attempts INTEGER NOT NULL DEFAULT 0,
    last_error TEXT,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_outbox_receipt
    ON outbox(receipt_key);
CREATE INDEX IF NOT EXISTS idx_outbox_claim
    ON outbox(status, available_at);
CREATE INDEX IF NOT EXISTS idx_outbox_run
    ON outbox(run_id, status);
CREATE INDEX IF NOT EXISTS idx_run_events_run
    ON run_events(run_id, id);
"""

PENDING = "pending"
IN_FLIGHT = "in_flight"
DONE = "done"
RETIRED = "retired"

# Issue #233 tri-state settle outcomes.
OUTCOME_OK = "ok"
OUTCOME_FAILED = "failed"
OUTCOME_UNKNOWN = "unknown"
SETTLE_OUTCOMES = (OUTCOME_OK, OUTCOME_FAILED, OUTCOME_UNKNOWN)


class ReceiptReplayed(Exception):
    """Raised by execute_command when command_id already has a receipt."""

    def __init__(self, command_id: str, result: Any):
        self.command_id = command_id
        self.result = result
        super().__init__(f"command already executed: {command_id}")


@dataclass
class Effect:
    id: int
    receipt_key: str
    run_id: str
    node_id: str
    action: str
    payload: dict
    status: str
    attempts: int
    available_at: float
    last_error: str | None = None
    lease_token: float | None = None


@dataclass
class ReconcileReport:
    requeued_effects: int
    retired_effects: int
    orphaned_runs: int

    def __str__(self) -> str:
        return (
            f"reconcile: requeued={self.requeued_effects} "
            f"retired={self.retired_effects} orphaned_runs={self.orphaned_runs}"
        )


class OutboxStore:
    def __init__(
        self,
        db_path: str,
        *,
        lease_seconds: float = 60.0,
        clock: Callable[[], float] = time.time,
    ):
        self.db_path = db_path
        self.lease_seconds = lease_seconds
        self._clock = clock
        parent = os.path.dirname(os.path.abspath(db_path))
        if parent:
            os.makedirs(parent, exist_ok=True)
        self._conn = sqlite3.connect(db_path, isolation_level=None, timeout=10.0)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA synchronous=FULL")
        self._conn.execute("PRAGMA busy_timeout=10000")
        self._conn.executescript(_SCHEMA)
        self._conn.execute(
            "INSERT INTO meta(key, value) VALUES('schema_version', ?) ON CONFLICT(key) DO NOTHING",
            (str(_SCHEMA_VERSION),),
        )
        # #13: command receipts are a ReceiptCache over this connection —
        # single idempotency implementation owned by policies.py
        self._receipts = ReceiptCache(conn=self._conn, clock=clock)
        logger.info("outbox store opened db=%s lease=%.1fs", db_path, lease_seconds)

    def close(self) -> None:
        self._conn.close()

    # -------------------------------------------------- command receipts

    def record_command(
        self,
        command_id: str,
        aggregate: str,
        fn: Callable[..., Any],
        *args: Any,
        **kwargs: Any,
    ) -> tuple[Any, bool]:
        # Idempotent command execution, delegated to the shared
        # ReceiptCache (#13): a replayed command_id returns the recorded
        # result without re-running fn (cow#381 duplicate-issue
        # prevention lives at this layer).
        return self._receipts.first(command_id, aggregate, fn, *args, **kwargs)

    def execute_command(
        self,
        command_id: str,
        aggregate: str,
        fn: Callable[..., Any],
        *args: Any,
        **kwargs: Any,
    ) -> Any:
        result, replayed = self.record_command(command_id, aggregate, fn, *args, **kwargs)
        if replayed:
            raise ReceiptReplayed(command_id, result)
        return result

    def has_receipt(self, command_id: str) -> bool:
        return self._receipts.has(command_id)

    # -------------------------------------------------- transactional outbox

    def commit_step(
        self,
        run_id: str,
        events: list[dict],
        effects: list[dict],
    ) -> list[int]:
        # One transaction: step events + side-effect enqueue (t3code
        # EventSink one-transaction persist). effects entries:
        # {node_id, action, payload, receipt_key?} — receipt_key defaults
        # to f"{run_id}:{node_id}:{action}".
        now = self._clock()
        effect_ids: list[int] = []
        try:
            self._conn.execute("BEGIN IMMEDIATE")
            for ev in events:
                self._conn.execute(
                    "INSERT INTO run_events(run_id, type, payload, created_at) VALUES(?, ?, ?, ?)",
                    (
                        run_id,
                        str(ev.get("type", "")),
                        json.dumps(ev.get("payload", {})),
                        now,
                    ),
                )
            for fx in effects:
                receipt_key = str(
                    fx.get("receipt_key")
                    or idempotency_key(
                        run_id, str(fx.get("node_id", "")), str(fx.get("action", ""))
                    )
                )
                cur = self._conn.execute(
                    "INSERT OR IGNORE INTO outbox("
                    "receipt_key, run_id, node_id, action, payload, status, "
                    "available_at, created_at, updated_at) "
                    "VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        receipt_key,
                        run_id,
                        str(fx.get("node_id", "")),
                        str(fx.get("action", "")),
                        json.dumps(fx.get("payload", {})),
                        PENDING,
                        now,
                        now,
                        now,
                    ),
                )
                if cur.rowcount:
                    effect_ids.append(int(cur.lastrowid))
                else:
                    logger.info("outbox effect deduped receipt_key=%s", receipt_key)
            self._conn.execute("COMMIT")
        except Exception:
            self._conn.execute("ROLLBACK")
            raise
        if effects:
            logger.info(
                "step committed run=%s events=%d effects=%d", run_id, len(events), len(effect_ids)
            )
        return effect_ids

    def _row_to_effect(self, row: sqlite3.Row) -> Effect:
        return Effect(
            id=row["id"],
            receipt_key=row["receipt_key"],
            run_id=row["run_id"],
            node_id=row["node_id"],
            action=row["action"],
            payload=json.loads(row["payload"]) if row["payload"] else {},
            status=row["status"],
            attempts=row["attempts"],
            available_at=row["available_at"],
            last_error=row["last_error"],
        )

    def claim_next(self) -> Effect | None:
        # Serial claim with a lease: at-least-once delivery; a crashed
        # worker's lease expires and reconcile() requeues the effect.
        now = self._clock()
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            row = self._conn.execute(
                "SELECT * FROM outbox WHERE status = ? AND available_at <= ? ORDER BY id LIMIT 1",
                (PENDING, now),
            ).fetchone()
            if row is None:
                self._conn.execute("COMMIT")
                return None
            self._conn.execute(
                "UPDATE outbox SET status = ?, lease_expires = ?, attempts = attempts + 1, "
                "updated_at = ? WHERE id = ?",
                (IN_FLIGHT, now + self.lease_seconds, now, row["id"]),
            )
            self._conn.execute("COMMIT")
            effect = self._row_to_effect(row)
            effect.status = IN_FLIGHT
            effect.attempts = row["attempts"] + 1
            # Issue #369: the claim hands out a fence token (the lease
            # expiry); settle() binds on it so a straggler worker cannot
            # write to a row it no longer owns.
            effect.lease_token = now + self.lease_seconds
            logger.info(
                "effect claimed id=%s action=%s run=%s attempts=%d",
                effect.id,
                effect.action,
                effect.run_id,
                effect.attempts,
            )
            return effect
        except Exception:
            self._conn.execute("ROLLBACK")
            raise

    def settle(
        self,
        effect_id: int,
        ok: bool | None = None,
        error: str | None = None,
        backoff_seconds: float = 0.0,
        outcome: str | None = None,
        lease_token: float | None = None,
        force: bool = False,
    ) -> None:
        # Issue #233 tri-state settle. ok=True is the legacy two-state form
        # and means "the effect fn returned normally" — never "the external
        # world verified". outcome overrides ok when given and must be one
        # of SETTLE_OUTCOMES:
        #   "ok"      -> row done (fn returned)
        #   "failed"  -> row pending with persisted backoff (known failure)
        #   "unknown" -> row pending with persisted backoff; the external
        #                effect state could not be observed (response lost
        #                before commit). Marking done here would record a
        #                claim the world does not back — requeue instead.
        # Persisted backoff: a requeued effect returns to pending with
        # available_at in the future — never an in-memory retry timer.
        if outcome is None:
            if ok is None:
                raise ValueError("settle requires ok (bool) or outcome (SETTLE_OUTCOMES)")
            outcome = OUTCOME_OK if ok else OUTCOME_FAILED
        elif outcome not in SETTLE_OUTCOMES:
            raise ValueError(
                f"invalid settle outcome: {outcome!r} (expected one of {SETTLE_OUTCOMES})"
            )
        now = self._clock()
        # Issue #369: settle is fenced — the row must still be in_flight
        # (and, when a lease token is supplied, held under THAT lease).
        # Without the fence a straggler could resurrect a RETIRED row or
        # mark DONE a row another worker re-claimed and is executing.
        # Issue #421: the fence is mandatory — a status-only settle from
        # a straggler whose lease expired matches the row a NEW holder
        # is executing and clobbers it. Unfenced settles need explicit
        # force=True (admin recovery only).
        if lease_token is None and not force:
            raise ValueError(
                "settle requires the claim's lease_token (straggler fencing); "
                "pass force=True only for unfenced admin recovery"
            )
        if lease_token is not None:
            fence_sql = " AND status = ? AND lease_expires = ?"
            fence_params: tuple = (IN_FLIGHT, float(lease_token))
        else:
            fence_sql = " AND status = ?"
            fence_params = (IN_FLIGHT,)
        if outcome == OUTCOME_OK:
            cur = self._conn.execute(
                "UPDATE outbox SET status = ?, updated_at = ? WHERE id = ?" + fence_sql,
                (DONE, now, effect_id, *fence_params),
            )
            if cur.rowcount == 0:
                logger.warning(
                    "settle fenced out id=%s lease_token=%s — row not in_flight under this lease",
                    effect_id,
                    lease_token,
                )
                return
            logger.info("effect done id=%s", effect_id)
            return
        if outcome == OUTCOME_UNKNOWN and error is None:
            error = "outcome unknown: external effect state not verified"
        available_at = now + max(0.0, backoff_seconds)
        cur = self._conn.execute(
            "UPDATE outbox SET status = ?, available_at = ?, last_error = ?, updated_at = ? "
            "WHERE id = ?" + fence_sql,
            (PENDING, available_at, error, now, effect_id, *fence_params),
        )
        if cur.rowcount == 0:
            logger.warning(
                "settle fenced out id=%s lease_token=%s — row not in_flight under this lease",
                effect_id,
                lease_token,
            )
            return
        logger.warning(
            "effect %s id=%s backoff=%.1fs error=%s", outcome, effect_id, backoff_seconds, error
        )

    # -------------------------------------------------- startup reconcile

    def reconcile(self, orphaned_run_ids: list[str] | None = None) -> ReconcileReport:
        # Boot reconcile (t3code ProviderRuntimeRecoveryService): expired
        # in-flight leases requeue in delivery order; effects of orphaned
        # runs retire; callers mark orphaned runs' honest terminal state
        # on their own run registry.
        now = self._clock()
        requeued = 0
        retired = 0
        orphaned = 0
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            cur = self._conn.execute(
                "UPDATE outbox SET status = ?, updated_at = ? "
                "WHERE status = ? AND lease_expires < ?",
                (PENDING, now, IN_FLIGHT, now),
            )
            requeued = cur.rowcount
            if orphaned_run_ids:
                for run_id in orphaned_run_ids:
                    cur = self._conn.execute(
                        "UPDATE outbox SET status = ?, last_error = 'run orphaned', "
                        "updated_at = ? WHERE run_id = ? AND status IN (?, ?)",
                        (RETIRED, now, run_id, PENDING, IN_FLIGHT),
                    )
                    retired += cur.rowcount
            orphaned = len(orphaned_run_ids or [])
            self._conn.execute("COMMIT")
        except Exception:
            self._conn.execute("ROLLBACK")
            raise
        report = ReconcileReport(requeued, retired, orphaned)
        if requeued or retired or orphaned:
            logger.info("%s", report)
        return report

    # -------------------------------------------------- inspection

    def effect(self, effect_id: int) -> Effect | None:
        row = self._conn.execute("SELECT * FROM outbox WHERE id = ?", (effect_id,)).fetchone()
        return self._row_to_effect(row) if row is not None else None

    def effect_by_receipt(self, receipt_key: str) -> Effect | None:
        row = self._conn.execute(
            "SELECT * FROM outbox WHERE receipt_key = ?", (receipt_key,)
        ).fetchone()
        return self._row_to_effect(row) if row is not None else None

    def effects_for_run(self, run_id: str) -> list[Effect]:
        rows = self._conn.execute(
            "SELECT * FROM outbox WHERE run_id = ? ORDER BY id", (run_id,)
        ).fetchall()
        return [self._row_to_effect(r) for r in rows]

    def events_for_run(self, run_id: str) -> list[dict]:
        rows = self._conn.execute(
            "SELECT type, payload, created_at FROM run_events WHERE run_id = ? ORDER BY id",
            (run_id,),
        ).fetchall()
        return [
            {"type": r["type"], "payload": json.loads(r["payload"]), "created_at": r["created_at"]}
            for r in rows
        ]

    def pending_count(self) -> int:
        row = self._conn.execute(
            "SELECT COUNT(*) AS n FROM outbox WHERE status = ?", (PENDING,)
        ).fetchone()
        return int(row["n"])

    def delivered_since(self, since: float) -> int:
        # Durable delivery count for dispatch rate limiting: done rows in
        # the window [since, now). updated_at is the settle timestamp, so
        # the budget survives process restarts without a separate table.
        row = self._conn.execute(
            "SELECT COUNT(*) AS n FROM outbox WHERE status = ? AND updated_at >= ?",
            (DONE, float(since)),
        ).fetchone()
        return int(row["n"])


def execute_effect_guarded(
    store: OutboxStore,
    effect: Effect,
    fn: Callable[..., Any],
    *args: Any,
    **kwargs: Any,
) -> tuple[Any, bool]:
    # Issue #233 Gap 2 default posture: run the effect fn under the outbox's
    # ReceiptCache keyed on the effect's receipt_key. A crash between the
    # external commit and settle() leaves a recorded receipt, so the
    # lease-expiry redelivery replays the receipt instead of re-running fn.
    # Recommended flow (Issue #421: settle MUST carry the claim's lease
    # token so a straggler cannot clobber the row a new holder owns):
    #   effect = store.claim_next()
    #   try:
    #       result, replayed = execute_effect_guarded(store, effect, fn)
    #       store.settle(effect.id, outcome="ok", lease_token=effect.lease_token)
    #   except Exception as exc:
    #       store.settle(effect.id, outcome="failed", error=str(exc),
    #                    lease_token=effect.lease_token, backoff_seconds=...)
    # If fn returns but the worker cannot observe whether the external commit
    # landed, settle(outcome="unknown") requeues with backoff instead of
    # marking done (Gap 1).
    # Honest delivery contract (Issue #421): at-least-once with receipt
    # dedupe ONLY for attempts whose fn returned normally. An fn that
    # commits externally and then raises (lost response) records no
    # receipt — the redelivery re-runs it. fns with non-idempotent external
    # commits must be idempotent themselves or settle outcome="unknown" on
    # response loss instead of letting the exception path settle "failed".
    return store.record_command(effect.receipt_key, "outbox-effect", fn, *args, **kwargs)
