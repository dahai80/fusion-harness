"""Durable replay for LLM steps (plan: agent-harness survey proposal 2).

Temporal pattern applied to local model runs: an LLM call is recorded as
an event keyed by the content hash of (model, messages). On checkpoint
restore, a completed-but-uncommitted step replays its recorded result
instead of re-calling fusion-mlx — and is never re-billed. Model reload
is minutes on Apple Silicon; re-running a step is real cost.

The cache is its own sqlite store keyed by content hash, so it survives
restarts by construction without checkpoint coupling. Pure stdlib.
"""

import hashlib
import json
import logging
import sqlite3
import time
from typing import Any, Awaitable, Callable, Dict, List, Optional

logger = logging.getLogger(__name__)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS llm_replay (
    key TEXT PRIMARY KEY,
    created_at REAL NOT NULL,
    node TEXT NOT NULL DEFAULT '',
    model TEXT NOT NULL DEFAULT '',
    content TEXT NOT NULL DEFAULT '',
    finish_reason TEXT NOT NULL DEFAULT '',
    parse_error INTEGER NOT NULL DEFAULT 0,
    usage TEXT NOT NULL DEFAULT '{}'
)
"""


def llm_replay_key(
    model: str = "",
    messages: Optional[List[Dict[str, Any]]] = None,
    node_label: str = "",
    call_options: Optional[Dict[str, Any]] = None,
) -> str:
    """Content hash of the full call identity: model + all messages + node
    + forwarded request options.

    The whole list is hashed — a suffix window would alias two different
    steps that happen to end with the same turns, replaying the wrong
    result. Long histories make the key long but never wrong. Request
    options (temperature, tools, max_tokens, ...) are part of call
    identity (#398): forwarding them to the provider while excluding them
    from the key aliased different requests into one replay hit."""
    payload = json.dumps(
        {
            "model": model,
            "node": node_label,
            "messages": list(messages or []),
            "options": dict(call_options or {}),
        },
        ensure_ascii=False,
        sort_keys=True,
        default=str,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


class LLMReplayCache:
    """Content-hash result cache for LLM steps, sqlite-backed."""

    def __init__(
        self,
        path: str = ":memory:",
        conn: Optional[sqlite3.Connection] = None,
        clock: Any = time.time,
    ) -> None:
        self._conn = conn or sqlite3.connect(path, check_same_thread=False)
        self._clock = clock
        self._conn.executescript(_SCHEMA)
        self._conn.commit()
        self.hits = 0
        self.misses = 0
        logger.info("llm replay cache ready path=%s", path)

    def lookup(self, key: str, node_label: str = "", model: str = "") -> Optional[Dict[str, Any]]:
        row = self._conn.execute(
            "SELECT content, finish_reason, parse_error, usage FROM llm_replay WHERE key = ?",
            (key,),
        ).fetchone()
        if row is None:
            self.misses += 1
            return None
        self.hits += 1
        entry = {
            "content": str(row[0]),
            "finish_reason": str(row[1]),
            "parse_error": bool(row[2]),
            "usage": dict(json.loads(row[3] or "{}")),
            "replayed": True,
        }
        logger.info("llm replay hit node=%s model=%s key=%s", node_label, model, key[:12])
        return entry

    def record(
        self,
        key: str,
        content: str = "",
        finish_reason: str = "",
        parse_error: bool = False,
        usage: Optional[Dict[str, Any]] = None,
        node_label: str = "",
        model: str = "",
    ) -> None:
        self._conn.execute(
            "INSERT OR REPLACE INTO llm_replay (key, created_at, node, model, content, finish_reason, parse_error, usage) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                key,
                self._clock(),
                node_label,
                model,
                content,
                finish_reason,
                1 if parse_error else 0,
                json.dumps(usage or {}, ensure_ascii=False),
            ),
        )
        self._conn.commit()
        logger.info(
            "llm replay recorded node=%s model=%s key=%s finish=%s",
            node_label,
            model,
            key[:12],
            finish_reason,
        )

    def stats(self) -> Dict[str, int]:
        row = self._conn.execute("SELECT COUNT(*) FROM llm_replay").fetchone()
        return {
            "entries": int(row[0]),
            "hits": self.hits,
            "misses": self.misses,
        }

    def prune(self, keep_last: int = 1000) -> int:
        row = self._conn.execute("SELECT COUNT(*) FROM llm_replay").fetchone()
        total = int(row[0])
        if total <= keep_last:
            return 0
        cur = self._conn.execute(
            "DELETE FROM llm_replay WHERE key NOT IN (SELECT key FROM llm_replay ORDER BY created_at DESC LIMIT ?)",
            (keep_last,),
        )
        self._conn.commit()
        logger.info("llm replay cache pruned removed=%d", cur.rowcount)
        return cur.rowcount

    def close(self) -> None:
        self._conn.close()


async def with_replay(
    cache: LLMReplayCache,
    call: Callable[..., Awaitable[Dict[str, Any]]],
    *,
    node_label: str = "",
    model: str = "",
    messages: Optional[List[Dict[str, Any]]] = None,
    on_hit: Optional[Callable[[Dict[str, Any]], None]] = None,
    **call_kwargs: Any,
) -> Dict[str, Any]:
    """Replay-or-call wrapper around one LLM step.

    `call` must be an async callable returning {"content", "finish_reason",
    "parse_error", "usage"}. On a cache hit the recorded result returns
    without invoking `call` (fusion-mlx never sees the request) and
    `on_hit` fires with the entry — consumers use it to emit lifecycle
    events. Budget metering stays with the caller: a hit must NOT be
    re-billed, so skip post_llm on this path."""
    key = llm_replay_key(
        model=model, messages=messages, node_label=node_label, call_options=call_kwargs
    )
    hit = cache.lookup(key, node_label=node_label, model=model)
    if hit is not None:
        if on_hit is not None:
            try:
                on_hit(hit)
            except Exception as e:
                logger.warning("llm replay on_hit callback failed: %s", e)
        return hit
    result = await call(**call_kwargs)
    result = {**result, "replayed": False}
    # Incomplete outcomes are retryable, not replayable (#398): a truncated
    # (finish_reason=length) or parse-failed result must not become a
    # permanent durable hit — the contract replays COMPLETED steps only.
    finish_reason = str(result.get("finish_reason") or "")
    parse_error = bool(result.get("parse_error") or False)
    if finish_reason == "length" or parse_error:
        logger.info(
            "llm replay skip record node=%s finish=%s parse_error=%s (incomplete outcome)",
            node_label,
            finish_reason,
            parse_error,
        )
        return result
    cache.record(
        key,
        content=str(result.get("content") or ""),
        finish_reason=str(result.get("finish_reason") or ""),
        parse_error=bool(result.get("parse_error") or False),
        usage=dict(result.get("usage") or {}),
        node_label=node_label,
        model=model,
    )
    return result


__all__ = ["LLMReplayCache", "llm_replay_key", "with_replay"]
