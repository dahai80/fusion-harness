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
from fusion_harness.work_context import _read_task_identity

logger = logging.getLogger(__name__)

EVENT_METHOD = "post_llm"
USAGE_SETTLEMENT_SCHEMA = "usage.settlement.v1"
DEFAULT_SUBSCRIBER_TTL_SEC = 300.0
SPOOL_PREFIX = "post_llm"


class PostLlmPushError(ValueError):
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
    task_identity: Optional[Dict[str, str]] = None

    def to_payload(self) -> Dict[str, Any]:
        payload = asdict(self)
        if self.task_identity is None:
            payload.pop("task_identity")
        else:
            payload["schema"] = USAGE_SETTLEMENT_SCHEMA
        return payload


def _declares_settlement(payload: Any) -> bool:
    return isinstance(payload, dict) and ("schema" in payload or "task_identity" in payload)


def _read_settlement_identity(payload: Dict[str, Any]) -> Optional[Dict[str, str]]:
    if not _declares_settlement(payload):
        return None
    if payload.get("schema") != USAGE_SETTLEMENT_SCHEMA:
        raise PostLlmPushError("expected usage.settlement.v1")
    identity = _read_task_identity(payload.get("task_identity"), settlement=True)
    if payload.get("request_id") != identity["request_id"]:
        raise PostLlmPushError("settlement request_id mismatch")
    return identity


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
    task_identity: Optional[Dict[str, str]] = None,
) -> PostLlmEvent:
    if not request_id or not provider or not model:
        raise PostLlmPushError("request_id, provider, model are required")
    if metered_tokens < 0 or raw_tokens < 0 or cached_tokens < 0:
        raise PostLlmPushError("token counts must be >= 0")
    if prompt_total < 0 or completion_tokens < 0:
        raise PostLlmPushError("token counts must be >= 0")
    if generation_duration_ms < 0:
        raise PostLlmPushError("generation_duration_ms must be >= 0")
    if task_identity is not None:
        task_identity = _read_settlement_identity(
            {
                "schema": USAGE_SETTLEMENT_SCHEMA,
                "request_id": request_id,
                "task_identity": task_identity,
            }
        )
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
        task_identity=task_identity,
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

    # Issue #400: fan-out delivery is tracked per subscriber. Spooled
    # events carry a delivery envelope ({event, delivered}) listing the
    # endpoints that already received the body, so replay retries only
    # the endpoints that still need it — successful endpoints never get
    # duplicate copies. Spool keys embed a per-dispatch sequence so two
    # distinct calls can never collapse onto one spool row.
    _KEY_SEP = "\x1f"

    def _spool_key(self, event: PostLlmEvent) -> str:
        self._seq += 1
        return self._KEY_SEP.join((SPOOL_PREFIX, event.request_id, str(self._seq)))

    def dispatch(self, event: PostLlmEvent) -> Dict[str, Any]:
        """Push to every subscriber. Never raises — a failed push lands in
        the spool with the successful endpoints recorded as already
        delivered. Returns {pushed: [endpoints], spooled: bool}."""
        payload = event.to_payload()
        if _declares_settlement(payload):
            logger.warning(
                "post_llm dispatch blocked: versioned settlement needs authenticated sink"
            )
            return {"pushed": [], "spooled": False, "blocked": "authenticated_sink_required"}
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
            envelope = json.dumps(
                {"event": payload, "delivered": pushed},
                sort_keys=True,
                separators=(",", ":"),
            ).encode("utf-8")
            self.spool.push(self._spool_key(event), envelope)
        return {"pushed": pushed, "spooled": failed and self.spool is not None}

    def replay(self, max_batch: int = 20) -> int:
        """Replay spooled events to current subscribers in FIFO order; each
        replayed event is pushed fresh (no cached socket). Issue #400: with
        no subscribers nothing is delivered, so nothing is acknowledged —
        spooled events stay on disk until a subscriber registers."""
        if self.spool is None:
            return 0
        if not self._subscribers:
            return 0
        replayed = 0
        eligible = 0
        for event_id, body in self.spool.due():
            if eligible >= max_batch:
                break
            try:
                raw = json.loads(body)
            except (ValueError, UnicodeDecodeError) as exc:
                logger.error("spool replay decode failed for %s: %s", event_id, exc)
                self.spool.ack(event_id)
                eligible += 1
                continue
            envelope = isinstance(raw, dict) and "event" in raw and "delivered" in raw
            payload = raw["event"] if envelope else raw
            if _declares_settlement(raw) or _declares_settlement(payload):
                logger.warning(
                    "post_llm replay held: versioned settlement needs authenticated sink"
                )
                continue
            delivered = set(raw["delivered"]) if envelope else set()
            eligible += 1
            targets = [e for e in list(self._subscribers) if e not in delivered]
            if not targets:
                # Every registered subscriber already has this event.
                self.spool.ack(event_id)
                replayed += 1
                continue
            ok = True
            for endpoint in targets:
                try:
                    _uds_send(endpoint, payload, self.push_timeout_sec)
                    delivered.add(endpoint)
                except Exception as exc:  # noqa: BLE001 - replay is best-effort
                    logger.warning("spool replay to %s failed: %s", endpoint, exc)
                    ok = False
            if ok:
                self.spool.ack(event_id)
                replayed += 1
            else:
                # Record progress so already-delivered endpoints are not
                # re-sent on the next replay attempt.
                envelope = json.dumps(
                    {"event": payload, "delivered": sorted(delivered)},
                    sort_keys=True,
                    separators=(",", ":"),
                ).encode("utf-8")
                self.spool.update_body(event_id, envelope)
                self.spool.nack(event_id)
        return replayed
