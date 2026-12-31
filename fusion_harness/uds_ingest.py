"""UDS ingestion server for gateway post_llm events (issue #338).

fusion-gateway#863: the gateway sends terminal LLM accounting events to
fusion-harness over UDS; harness persists them to usage.db in batches.
This is the versioned external ingestion contract — the counterpart to
#317's in-process producer.

Contract (JSON-RPC 2.0 over UDS, newline-delimited):
- hello: handshake {protocol: "fusion-telemetry", version: "1.0"} →
  {ok: true, version, capabilities}.
- post_llm: notification with the #317 payload → at-least-once
  acknowledgement {ok: true, event_id, deduped}; duplicate event_ids are
  deduplicated on replay (idempotent batch writes).
- telemetry.subscribe / pre_llm: server-side verdict endpoints mirroring
  #318 HarnessPolicy.pre_llm_verdict for gateway-side budget admission.

Batch writes: legacy events accumulate in memory and flush to usage.db
every batch_size events or flush_interval_sec, whichever comes first.
The unauthenticated receiver does not accept versioned settlements.

Pure stdlib (socket/threading/sqlite3).
"""

import json
import logging
import os
import socket
import sqlite3
import threading
import time
from collections import deque
from dataclasses import dataclass
from typing import Any, Dict, List, Optional

from fusion_harness.usage_query import (
    UsageLedger,
    UsageQueryError,
    _settlement_data,
    _unattributed_post_llm,
)

logger = logging.getLogger(__name__)

PROTOCOL_NAME = "fusion-telemetry"
PROTOCOL_VERSION = "1.0"
DEFAULT_BATCH_SIZE = 20
DEFAULT_FLUSH_INTERVAL_SEC = 2.0
SOCKET_BACKLOG = 8
# Recent acknowledgements are bounded; durable replay checks live in the ledger.
MAX_SEEN_IDS = 100_000


class UdsIngestError(Exception):
    pass


@dataclass
class IngestStats:
    received: int = 0
    deduped: int = 0
    flushed: int = 0
    flushes: int = 0


class UdsIngestServer:
    """Accepts gateway post_llm notifications over UDS; batches into
    usage.db. Thread-per-connection, daemon threads; start()/stop()."""

    def __init__(
        self,
        socket_path: str,
        ledger: Any = None,
        batch_size: int = DEFAULT_BATCH_SIZE,
        flush_interval_sec: float = DEFAULT_FLUSH_INTERVAL_SEC,
        policy: Any = None,
    ) -> None:
        if not socket_path:
            raise UdsIngestError("socket_path is required")
        self.socket_path = socket_path
        self.ledger = ledger
        self.batch_size = batch_size
        self.flush_interval_sec = flush_interval_sec
        self.policy = policy
        self.stats = IngestStats()
        self._buffer: List[tuple[str, str, Dict[str, Any]]] = []
        self._retrying: Dict[str, tuple[str, str, Dict[str, Any]]] = {}
        self._seen: Dict[str, str] = {}
        self._seen_order: deque = deque()
        self._lock = threading.Lock()
        self._sock: Optional[socket.socket] = None
        self._threads: List[threading.Thread] = []
        self._running = False
        self._flusher: Optional[threading.Thread] = None

    def start(self) -> None:
        if os.path.exists(self.socket_path):
            probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            probe.settimeout(0.5)
            try:
                probe.connect(self.socket_path)
                probe.close()
                raise RuntimeError("harness socket already in use: %s" % self.socket_path)
            except (ConnectionRefusedError, FileNotFoundError):
                pass
            except socket.timeout:
                raise RuntimeError(
                    "harness socket unresponsive (probe timeout): %s" % self.socket_path
                )
            finally:
                try:
                    probe.close()
                except OSError:
                    pass
            try:
                os.unlink(self.socket_path)
            except FileNotFoundError:
                # Issue #462: the socket vanished between the exists() check
                # and the takeover — bind() below recreates it; never crash.
                pass
        self._sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self._sock.bind(self.socket_path)
        self._sock.listen(SOCKET_BACKLOG)
        self._sock.settimeout(0.5)
        self._running = True
        accept_thread = threading.Thread(target=self._accept_loop, daemon=True)
        accept_thread.start()
        self._threads.append(accept_thread)
        self._flusher = threading.Thread(target=self._flush_loop, daemon=True)
        self._flusher.start()
        logger.info("UDS ingest server listening on %s", self.socket_path)

    def stop(self) -> None:
        self._running = False
        self.flush()
        if self._sock is not None:
            try:
                self._sock.close()
            except OSError:
                pass
        if os.path.exists(self.socket_path):
            try:
                os.unlink(self.socket_path)
            except OSError:
                pass

    def _accept_loop(self) -> None:
        while self._running:
            try:
                conn, _ = self._sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            thread = threading.Thread(target=self._handle, args=(conn,), daemon=True)
            thread.start()
            self._threads.append(thread)

    def _handle(self, conn: socket.socket) -> None:
        conn.settimeout(5.0)
        data = b""
        try:
            while self._running:
                chunk = conn.recv(65536)
                if not chunk:
                    break
                data += chunk
                while b"\n" in data:
                    line, data = data.split(b"\n", 1)
                    if not line.strip():
                        continue
                    response = self._dispatch_line(line)
                    if response is not None:
                        conn.sendall(
                            json.dumps(response, separators=(",", ":")).encode("utf-8") + b"\n"
                        )
        except (OSError, socket.timeout):
            pass
        finally:
            try:
                conn.close()
            except OSError:
                pass

    def _dispatch_line(self, line: bytes) -> Optional[Dict[str, Any]]:
        try:
            msg = json.loads(line.decode("utf-8"))
        except (ValueError, UnicodeDecodeError) as exc:
            logger.warning("ingest malformed line: %s", exc)
            return {"ok": False, "error": "malformed JSON"}
        method = msg.get("method", "")
        params = msg.get("params", {}) or {}
        msg_id = msg.get("id")
        if method == "hello":
            return {
                "id": msg_id,
                "ok": True,
                "protocol": PROTOCOL_NAME,
                "version": PROTOCOL_VERSION,
                "capabilities": [
                    "post_llm",
                    "pre_llm",
                    "telemetry.subscribe",
                    "batch_write",
                    "usage.query",
                ],
            }
        if method == "post_llm":
            result = self.ingest_post_llm(params)
            return {"id": msg_id, **result}
        if method == "pre_llm":
            return self._handle_pre_llm(msg_id, params)
        if method == "telemetry.subscribe":
            return {"id": msg_id, "ok": True, "subscribed": True}
        if method == "usage.query":
            return self._handle_usage_query(msg_id, params)
        return {"id": msg_id, "ok": False, "error": "unknown method %r" % method}

    def _handle_usage_query(self, msg_id: Any, params: Dict[str, Any]) -> Dict[str, Any]:
        """usage.query on the ingest socket — JSON-RPC envelope matching
        the console client decoder (unlike the legacy {ok:...} shape)."""
        if self.ledger is None:
            return {
                "jsonrpc": "2.0",
                "id": msg_id,
                "error": {"code": "internal_error", "message": "usage.query requires a ledger"},
            }
        try:
            out = self.ledger.query(
                session_id=str(params.get("session_id", "")),
                trace_id=str(params.get("trace_id", "")),
                user=str(params.get("user", "")),
                since=float(params.get("since", 0.0) or 0.0),
                until=float(params.get("until", 0.0) or 0.0),
                granularity=str(params.get("granularity", "") or ""),
                tenant_id=str(params.get("tenant_id", "")),
                include_settlements=False,
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("ingest usage.query failed: %s", exc)
            return {
                "jsonrpc": "2.0",
                "id": msg_id,
                "error": {"code": "invalid_params", "message": str(exc)},
            }
        rows = []
        for row in out["rows"]:
            rows.append(
                {**row, "ts": row.get("timestamp", 0.0), "session_id": row.get("session_id", "")}
            )
        logger.info("ingest usage.query rows=%d", len(rows))
        return {"jsonrpc": "2.0", "id": msg_id, "result": {"rows": rows, "total": out["total"]}}

    def _handle_pre_llm(self, msg_id: Any, params: Dict[str, Any]) -> Dict[str, Any]:
        if self.policy is None:
            return {"id": msg_id, "ok": True, "verdict": "pass", "note": "no policy wired"}
        budget = int(params.get("budget_tokens", 0))
        raw = int(params.get("raw_tokens", 0))
        miss = float(params.get("cache_miss_ratio", 0.0))
        verdict = self.policy.pre_llm_verdict(budget, raw, miss)
        return {"id": msg_id, "ok": True, "verdict": verdict}

    def ingest_post_llm(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        if not isinstance(payload, dict):
            return {"ok": False, "error": "post_llm params must be an object"}
        try:
            payload = _unattributed_post_llm(payload)
            event_id, values, fingerprint = _settlement_data(payload, 0.0, "")
        except UsageQueryError as exc:
            return {"ok": False, "error": str(exc)}
        except (TypeError, ValueError):
            logger.warning("post_llm rejected: invalid legacy settlement")
            return {"ok": False, "error": "invalid post_llm settlement"}
        if not event_id:
            return {"ok": False, "error": "missing request_id/event_id"}
        with self._lock:
            self.stats.received += 1
            if isinstance(self.ledger, UsageLedger):
                try:
                    settled = self.ledger._check_buffered_replay(event_id, values, fingerprint)
                except UsageQueryError as exc:
                    return {"ok": False, "error": str(exc)}
                except sqlite3.Error as exc:
                    logger.error("post_llm replay check failed: %s", type(exc).__name__)
                    return {"ok": False, "error": "usage ledger unavailable"}
                if settled:
                    self.stats.deduped += 1
                    return {"ok": True, "event_id": event_id, "deduped": True}
            pending = self._retrying.get(event_id)
            previous = pending[1] if pending is not None else self._seen.get(event_id)
            if previous is not None and previous != fingerprint:
                logger.warning("post_llm rejected: conflicting settlement replay")
                return {"ok": False, "error": "conflicting settlement replay"}
            if pending is None:
                if previous is not None:
                    self.stats.deduped += 1
                    return {"ok": True, "event_id": event_id, "deduped": True}
                pending = (event_id, fingerprint, payload)
                self._remember(event_id, fingerprint)
                self._buffer.append(pending)
            if len(self._buffer) >= self.batch_size:
                # The timer must not take this batch before its caller knows the outcome.
                _, outcome = self._flush_locked(submitted=pending)
                if outcome is not None:
                    return {"event_id": event_id, **outcome} if outcome["ok"] else outcome
            return {"ok": True, "event_id": event_id, "deduped": False}

    def _remember(self, event_id: str, fingerprint: str) -> None:
        if event_id not in self._seen:
            self._seen_order.append(event_id)
        self._seen[event_id] = fingerprint
        while len(self._seen_order) > MAX_SEEN_IDS:
            self._seen.pop(self._seen_order.popleft(), None)

    def _flush_loop(self) -> None:
        while self._running:
            time.sleep(self.flush_interval_sec)
            self.flush()

    def flush(self) -> int:
        with self._lock:
            written, _ = self._flush_locked()
        return written

    def _flush_locked(
        self, submitted: Optional[tuple[str, str, Dict[str, Any]]] = None
    ) -> tuple[int, Optional[Dict[str, Any]]]:
        if not self._buffer:
            return 0, None
        batch, self._buffer = self._buffer, []
        written = 0
        outcome = None
        if self.ledger is not None:
            for pending in batch:
                event_id, fingerprint, payload = pending
                try:
                    if isinstance(self.ledger, UsageLedger):
                        inserted = self.ledger.record_post_llm(payload, tenant_id="")
                    else:
                        unattributed = {k: v for k, v in payload.items() if k != "tenant_id"}
                        inserted = self.ledger.record_post_llm(unattributed)
                except UsageQueryError:
                    reply = {"ok": False, "error": "conflicting settlement replay"}
                    self._retrying.pop(event_id, None)
                    logger.warning("post_llm flush discarded rejected settlement")
                except Exception as exc:  # noqa: BLE001 - flush is best-effort per event
                    reply = {"ok": False, "error": "usage ledger unavailable"}
                    self._retrying[event_id] = pending
                    self._buffer.append(pending)
                    logger.error("post_llm flush failed; requeued event: %s", type(exc).__name__)
                else:
                    reply = {"ok": True, "deduped": inserted is False}
                    written += inserted is not False
                    self._retrying.pop(event_id, None)
                    self._remember(event_id, fingerprint)
                if not reply["ok"]:
                    # Only keep the unsuccessful event's pending fingerprint, not its ACK.
                    if self._seen.pop(event_id, None) is not None:
                        self._seen_order.remove(event_id)
                if pending is submitted:
                    outcome = reply
                    if reply.get("deduped"):
                        self.stats.deduped += 1
        self.stats.flushed += written
        self.stats.flushes += 1
        logger.info("ingest flush: %d event(s) written", written)
        return written, outcome
