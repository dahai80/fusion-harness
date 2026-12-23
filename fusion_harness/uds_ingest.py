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

Batch writes: events accumulate in a bounded in-memory buffer and flush
to usage.db every batch_size events or flush_interval_sec, whichever
first. Flushes are idempotent by event_id (INSERT OR IGNORE).

Pure stdlib (socket/threading/sqlite3).
"""

import json
import logging
import os
import socket
import threading
import time
from collections import deque
from dataclasses import dataclass
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)

PROTOCOL_NAME = "fusion-telemetry"
PROTOCOL_VERSION = "1.0"
DEFAULT_BATCH_SIZE = 20
DEFAULT_FLUSH_INTERVAL_SEC = 2.0
SOCKET_BACKLOG = 8
# Cap on the in-memory dedup window (issue #373). The ledger's
# INSERT OR IGNORE is the durable dedup; this set only short-circuits
# acks within recent traffic and must stay bounded.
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
        self._buffer: List[Dict[str, Any]] = []
        self._seen: set = set()
        # Issue #373: bounded dedup window — the set is not persisted and
        # durable dedup is the ledger's INSERT OR IGNORE, so evicting the
        # oldest ids loses nothing; unbounded growth was a memory leak.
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
        """Buffer one event; dedup by request_id; flush when batch full.
        Returns {ok, event_id, deduped} (at-least-once ack)."""
        event_id = str(payload.get("request_id", "") or payload.get("event_id", ""))
        if not event_id:
            return {"ok": False, "error": "missing request_id/event_id"}
        with self._lock:
            self.stats.received += 1
            if event_id in self._seen:
                self.stats.deduped += 1
                return {"ok": True, "event_id": event_id, "deduped": True}
            self._seen.add(event_id)
            self._seen_order.append(event_id)
            while len(self._seen_order) > MAX_SEEN_IDS:
                self._seen.discard(self._seen_order.popleft())
            self._buffer.append(payload)
            should_flush = len(self._buffer) >= self.batch_size
        if should_flush:
            self.flush()
        return {"ok": True, "event_id": event_id, "deduped": False}

    def _flush_loop(self) -> None:
        while self._running:
            time.sleep(self.flush_interval_sec)
            self.flush()

    def flush(self) -> int:
        """Batch-write buffered events to the ledger; idempotent."""
        with self._lock:
            if not self._buffer:
                return 0
            batch = self._buffer
            self._buffer = []
        written = 0
        failed: List[Dict[str, Any]] = []
        if self.ledger is not None:
            for payload in batch:
                try:
                    self.ledger.record_post_llm(payload)
                    written += 1
                except Exception as exc:  # noqa: BLE001 - flush is best-effort per event
                    logger.error("ledger write failed for %s: %s", payload.get("request_id"), exc)
                    failed.append(payload)
        with self._lock:
            self.stats.flushed += written
            self.stats.flushes += 1
            if failed:
                # Issue #373: a failed write must NOT leave the id in _seen —
                # the gateway holds an ok ack, so its retry would be deduped
                # against a buffer that dropped the event: silent permanent
                # loss. Un-see and re-buffer for the next flush.
                for payload in failed:
                    eid = str(payload.get("request_id", "") or payload.get("event_id", ""))
                    self._seen.discard(eid)
                    try:
                        self._seen_order.remove(eid)
                    except ValueError:
                        pass
                    self._buffer.append(payload)
                logger.warning("requeued %d failed event(s) for retry", len(failed))
        logger.info("ingest flush: %d event(s) written", written)
        return written
