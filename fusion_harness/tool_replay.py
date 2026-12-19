"""Durable replay for pure (read-only) tool calls — sibling of llm_replay.

Only tools classified pure (in the caller's readonly set) are replayed:
their result is a function of (tool, args), so a content-hash cache is
sound. Effectful and unclassified tools always execute — their external
effects belong to the outbox receipt path (issue #233), not here.

The cache is its own sqlite store keyed by content hash, so it survives
restarts by construction without checkpoint coupling. Pure stdlib.
"""

import hashlib
import json
import logging
import sqlite3
import time
from typing import Any, Awaitable, Callable, Dict, Iterable, Optional

logger = logging.getLogger(__name__)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS tool_replay (
    key TEXT PRIMARY KEY,
    created_at REAL NOT NULL,
    node TEXT NOT NULL DEFAULT '',
    tool TEXT NOT NULL DEFAULT '',
    result TEXT NOT NULL DEFAULT '{}'
)
"""


def tool_replay_key(
    tool_name: str = "",
    args: Optional[Dict[str, Any]] = None,
    node_label: str = "",
    execute_options: Optional[Dict[str, Any]] = None,
) -> str:
    # canonical dump: dict key order must not change the identity
    # Execute options are call identity (#398): forwarding timeout_s etc.
    # to the executor while excluding them from the key aliased different
    # invocations into one replay hit.
    payload = json.dumps(
        {
            "tool": tool_name,
            "node": node_label,
            "args": dict(args or {}),
            "options": dict(execute_options or {}),
        },
        ensure_ascii=False,
        sort_keys=True,
        default=str,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def classify_tool(tool_name: str, readonly_tools: Iterable[str]) -> str:
    # pure = listed readonly; everything else (effectful, unknown) never replays
    return "pure" if tool_name in set(readonly_tools or []) else "effectful"


class ToolReplayCache:
    """Content-hash result cache for pure tool calls, sqlite-backed."""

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
        logger.info("tool replay cache ready path=%s", path)

    def lookup(
        self, key: str, node_label: str = "", tool_name: str = ""
    ) -> Optional[Dict[str, Any]]:
        row = self._conn.execute(
            "SELECT result FROM tool_replay WHERE key = ?",
            (key,),
        ).fetchone()
        if row is None:
            self.misses += 1
            return None
        self.hits += 1
        entry = dict(json.loads(row[0] or "{}"))
        entry["replayed"] = True
        logger.info("tool replay hit node=%s tool=%s key=%s", node_label, tool_name, key[:12])
        return entry

    def record(
        self,
        key: str,
        result: Optional[Dict[str, Any]] = None,
        node_label: str = "",
        tool_name: str = "",
    ) -> None:
        self._conn.execute(
            "INSERT OR REPLACE INTO tool_replay (key, created_at, node, tool, result) VALUES (?, ?, ?, ?, ?)",
            (
                key,
                self._clock(),
                node_label,
                tool_name,
                json.dumps(dict(result or {}), ensure_ascii=False, default=str),
            ),
        )
        self._conn.commit()
        logger.info("tool replay recorded node=%s tool=%s key=%s", node_label, tool_name, key[:12])

    def stats(self) -> Dict[str, int]:
        row = self._conn.execute("SELECT COUNT(*) FROM tool_replay").fetchone()
        return {
            "entries": int(row[0]),
            "hits": self.hits,
            "misses": self.misses,
        }

    def prune(self, keep_last: int = 1000) -> int:
        row = self._conn.execute("SELECT COUNT(*) FROM tool_replay").fetchone()
        total = int(row[0])
        if total <= keep_last:
            return 0
        cur = self._conn.execute(
            "DELETE FROM tool_replay WHERE key NOT IN (SELECT key FROM tool_replay ORDER BY created_at DESC LIMIT ?)",
            (keep_last,),
        )
        self._conn.commit()
        logger.info("tool replay cache pruned removed=%d", cur.rowcount)
        return cur.rowcount

    def close(self) -> None:
        self._conn.close()


async def with_tool_replay(
    cache: ToolReplayCache,
    execute: Callable[..., Awaitable[Dict[str, Any]]],
    *,
    tool_name: str = "",
    args: Optional[Dict[str, Any]] = None,
    node_label: str = "",
    readonly_tools: Iterable[str] = (),
    on_hit: Optional[Callable[[Dict[str, Any]], None]] = None,
    **execute_kwargs: Any,
) -> Dict[str, Any]:
    """Replay-or-call wrapper around one tool invocation.

    Pure tools (named in `readonly_tools`) hit the cache; everything else
    executes every time and is never recorded. On a hit `execute` is not
    invoked and `on_hit` fires with the entry. Exceptions from `execute`
    are not recorded — the next attempt runs the tool again."""
    if classify_tool(tool_name, readonly_tools) != "pure":
        return await execute(**execute_kwargs)
    key = tool_replay_key(
        tool_name=tool_name, args=args, node_label=node_label, execute_options=execute_kwargs
    )
    hit = cache.lookup(key, node_label=node_label, tool_name=tool_name)
    if hit is not None:
        if on_hit is not None:
            try:
                on_hit(hit)
            except Exception as e:
                logger.warning("tool replay on_hit callback failed: %s", e)
        return hit
    result = await execute(**execute_kwargs)
    result = {**result, "replayed": False}
    cache.record(key, result=result, node_label=node_label, tool_name=tool_name)
    return result


__all__ = ["ToolReplayCache", "classify_tool", "tool_replay_key", "with_tool_replay"]
