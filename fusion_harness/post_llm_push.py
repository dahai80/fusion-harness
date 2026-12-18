"""post_llm event push for downstream cost/telemetry consumers (issue #317).

fusion-console P0-3: console no longer computes cost from SSE usage chunks;
the single source of truth for cost rows is the harness post_llm event.
This module pushes a structured post_llm payload to subscribers over UDS
JSON-RPC notifications (fusion-memory pattern) with the same bounded
SQLite WAL spool as #307 — a single failed push never blocks the agent
loop; a killed subscriber's events land on disk and replay in order when
the subscriber returns.

Pure stdlib. Transport: UDS JSON-RPC notification (method="post_llm").
Subscriber registration via telemetry.subscribe RPC (TTL-based cleanup).
"""

import json
import logging
import socket
import time
from dataclasses import asdict, dataclass, field
from typing import Any, Dict, List, Optional

from fusion_harness.telemetry_spool import TelemetrySpool

logger = logging.getLogger(__name__)

EVENT_METHOD = "post_llm"
DEFAULT_SUBSCRIBER_TTL_SEC = 300.0
SPOOL_PREFIX = "post_llm"


class PostLlmPushError(Exception):
    pass


@dataclass
class TraceContext:
    work_item_id: str = ""
    dispatch_id: str = ""
    brain_mode: str = ""
    agent_name: str = ""


@dataclass
class PostLlmEvent:
    """Single post_llm payload (RFC-012 1b settlement fields + trace)."""

    request_id: str
    provider: str
    model: str
    metered_tokens: int
    raw_tokens: int
    cached_tokens: int
    generation_duration_ms: int
    abort: bool = False
    error: str = ""
    trace_context: Dict[str, str] = field(default_factory=dict)
    # Issue #383: explicit split so the ledger can record real tokens_in /
    # tokens_out instead of deriving dead columns from bundled counts.
    prompt_total: int = 0
    completion_tokens: int = 0

    def to_payload(self) -> Dict[str, Any]:
        return asdict(self)


def build_post_llm_event(
    request_id: str,
    provider: str,
    model: str,
    metered_tokens: int,
    raw_tokens: int,
    cached_tokens: int,
    generation_duration_ms: int,
    abort: bool = False,
    error: str = "",
    trace_context: Optional[Dict[str, str]] = None,
    prompt_total: int = 0,
    completion_tokens: int = 0,
) -> PostLlmEvent:
    if not request_id or not provider or not model:
        raise PostLlmPushError("request_id, provider, model are required")
    if metered_tokens < 0 or raw_tokens < 0 or cached_tokens < 0:
        raise PostLlmPushError("token counts must be >= 0")
    if prompt_total < 0 or completion_tokens < 0:
        raise PostLlmPushError("token counts must be >= 0")
    if generation_duration_ms < 0:
        raise PostLlmPushError("generation_duration_ms must be >= 0")
    return PostLlmEvent(
        request_id=request_id,
        provider=provider,
        model=model,
        metered_tokens=metered_tokens,
        raw_tokens=raw_tokens,
        cached_tokens=cached_tokens,
        generation_duration_ms=generation_duration_ms,
        abort=abort,
        error=error or "",
        trace_context=dict(trace_context or {}),
        prompt_total=prompt_total,
        completion_tokens=completion_tokens,
    )


def _uds_send(endpoint: str, payload: Dict[str, Any], timeout_sec: float = 0.3) -> None:
    """One UDS JSON-RPC notification. Raises on transport failure; caller
    spools. Timeout keeps the agent loop non-blocking."""
    notification = {"jsonrpc": "2.0", "method": EVENT_METHOD, "params": payload}
    data = json.dumps(notification, sort_keys=True, separators=(",", ":")).encode("utf-8") + b"\n"
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.settimeout(timeout_sec)
    try:
        sock.connect(endpoint)
        sock.sendall(data)
    finally:
        sock.close()


@dataclass
class _Subscriber:
    endpoint: str
    registered_at: float
    last_seen: float


class PostLlmDispatcher:
    """Push post_llm events to registered subscribers; failed pushes spool
    to disk (same TelemetrySpool as #307); replay in order on demand."""

    def __init__(
        self,
        spool: Optional[TelemetrySpool] = None,
        subscriber_ttl_sec: float = DEFAULT_SUBSCRIBER_TTL_SEC,
        push_timeout_sec: float = 0.3,
    ) -> None:
        self.spool = spool
        self.subscriber_ttl_sec = subscriber_ttl_sec
        self.push_timeout_sec = push_timeout_sec
        self._subscribers: Dict[str, _Subscriber] = {}
        self._seq = 0

    def subscribe(self, endpoint: str, now: Optional[float] = None) -> str:
        """Register a subscriber endpoint (UDS path). Returns subscriber id."""
        if not endpoint:
            raise PostLlmPushError("endpoint is required")
        now = time.time() if now is None else now
        self._subscribers[endpoint] = _Subscriber(
            endpoint=endpoint, registered_at=now, last_seen=now
        )
        logger.info("post_llm subscriber registered: %s", endpoint)
        return endpoint

    def unsubscribe(self, endpoint: str) -> None:
        self._subscribers.pop(endpoint, None)

    def touch(self, endpoint: str, now: Optional[float] = None) -> None:
        """Subscriber heartbeat — keep the TTL alive."""
        if endpoint in self._subscribers:
            self._subscribers[endpoint].last_seen = time.time() if now is None else now

    def prune_expired(self, now: Optional[float] = None) -> List[str]:
        now = time.time() if now is None else now
        expired = [
            e for e, s in self._subscribers.items() if now - s.last_seen > self.subscriber_ttl_sec
        ]
        for e in expired:
            del self._subscribers[e]
            logger.info("post_llm subscriber expired: %s", e)
        return expired

    def subscriber_count(self) -> int:
        return len(self._subscribers)

    def _spool_key(self, event: PostLlmEvent) -> str:
        return "%s:%s" % (SPOOL_PREFIX, event.request_id)

    def dispatch(self, event: PostLlmEvent) -> Dict[str, Any]:
        """Push to every subscriber. Never raises — a failed push lands in
        the spool for replay. Returns {pushed: [endpoints], spooled: bool}."""
        payload = event.to_payload()
        body = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
        pushed: List[str] = []
        failed = False
        self.prune_expired()
        for endpoint in list(self._subscribers):
            try:
                _uds_send(endpoint, payload, self.push_timeout_sec)
                pushed.append(endpoint)
                self.touch(endpoint)
            except Exception as exc:  # noqa: BLE001 - dispatch never raises
                logger.warning("post_llm push to %s failed: %s", endpoint, exc)
                failed = True
        if failed and self.spool is not None:
            self.spool.push(self._spool_key(event), body)
        return {"pushed": pushed, "spooled": failed and self.spool is not None}

    def replay(self, max_batch: int = 20) -> int:
        """Replay spooled events to current subscribers in FIFO order; each
        replayed event is pushed fresh (no cached socket)."""
        if self.spool is None:
            return 0
        replayed = 0
        for event_id, body in self.spool.due()[:max_batch]:
            try:
                payload = json.loads(body)
            except (ValueError, UnicodeDecodeError) as exc:
                logger.error("spool replay decode failed for %s: %s", event_id, exc)
                self.spool.ack(event_id)
                continue
            ok = True
            for endpoint in list(self._subscribers):
                try:
                    _uds_send(endpoint, payload, self.push_timeout_sec)
                except Exception as exc:  # noqa: BLE001 - replay is best-effort
                    logger.warning("spool replay to %s failed: %s", endpoint, exc)
                    ok = False
            if ok:
                self.spool.ack(event_id)
                replayed += 1
            else:
                self.spool.nack(event_id)
        return replayed
