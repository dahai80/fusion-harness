"""Tool-call replay — pure (readonly) tool results replay from a content-hash cache; effectful and unknown tools always execute."""

from __future__ import annotations

import asyncio

from fusion_harness.tool_replay import (
    ToolReplayCache,
    classify_tool,
    tool_replay_key,
    with_tool_replay,
)


class _Counter:
    def __init__(self, result=None):
        self.calls = 0
        self.result = result or {"ok": True, "data": "r1"}

    async def __call__(self, **kwargs):
        self.calls += 1
        return dict(self.result)


def test_key_is_canonical_and_discriminating():
    a = tool_replay_key(tool_name="web_search", args={"q": "x", "n": 3}, node_label="n1")
    b = tool_replay_key(tool_name="web_search", args={"n": 3, "q": "x"}, node_label="n1")
    assert a == b
    assert a != tool_replay_key(tool_name="web_search", args={"q": "x", "n": 4}, node_label="n1")
    assert a != tool_replay_key(tool_name="fetch_url", args={"q": "x", "n": 3}, node_label="n1")
    assert a != tool_replay_key(tool_name="web_search", args={"q": "x", "n": 3}, node_label="n2")


def test_classify_tool():
    readonly = ["web_search", "read_file"]
    assert classify_tool("web_search", readonly) == "pure"
    assert classify_tool("shell_exec", readonly) == "effectful"
    assert classify_tool("unknown_tool", readonly) == "effectful"


def test_pure_miss_then_hit_single_execution():
    cache = ToolReplayCache()
    execute = _Counter()
    hits = []
    r1 = asyncio.run(
        with_tool_replay(
            cache,
            execute,
            tool_name="web_search",
            args={"q": "x"},
            node_label="n1",
            readonly_tools=["web_search"],
            on_hit=hits.append,
        )
    )
    assert r1["replayed"] is False and execute.calls == 1
    r2 = asyncio.run(
        with_tool_replay(
            cache,
            execute,
            tool_name="web_search",
            args={"q": "x"},
            node_label="n1",
            readonly_tools=["web_search"],
            on_hit=hits.append,
        )
    )
    assert r2["replayed"] is True and r2["data"] == "r1"
    assert execute.calls == 1
    assert len(hits) == 1
    assert cache.stats()["hits"] == 1 and cache.stats()["misses"] == 1
    cache.close()


def test_effectful_and_unknown_never_cached():
    cache = ToolReplayCache()
    execute = _Counter()
    for tool in ("shell_exec", "mystery_tool"):
        for _ in range(2):
            asyncio.run(
                with_tool_replay(
                    cache,
                    execute,
                    tool_name=tool,
                    args={"cmd": "ls"},
                    node_label="n1",
                    readonly_tools=["web_search"],
                )
            )
    assert execute.calls == 4
    assert cache.stats()["entries"] == 0
    cache.close()


def test_different_args_do_not_alias():
    cache = ToolReplayCache()
    execute = _Counter()
    asyncio.run(
        with_tool_replay(
            cache,
            execute,
            tool_name="read_file",
            args={"path": "/a"},
            node_label="n1",
            readonly_tools=["read_file"],
        )
    )
    asyncio.run(
        with_tool_replay(
            cache,
            execute,
            tool_name="read_file",
            args={"path": "/b"},
            node_label="n1",
            readonly_tools=["read_file"],
        )
    )
    assert execute.calls == 2
    assert cache.stats()["entries"] == 2
    cache.close()


def test_persist_across_instances(tmp_path):
    path = str(tmp_path / "tool_replay.db")
    cache1 = ToolReplayCache(path=path)
    execute = _Counter()
    asyncio.run(
        with_tool_replay(
            cache1,
            execute,
            tool_name="web_search",
            args={"q": "x"},
            node_label="n1",
            readonly_tools=["web_search"],
        )
    )
    cache1.close()
    cache2 = ToolReplayCache(path=path)
    r = asyncio.run(
        with_tool_replay(
            cache2,
            execute,
            tool_name="web_search",
            args={"q": "x"},
            node_label="n1",
            readonly_tools=["web_search"],
        )
    )
    assert r["replayed"] is True and execute.calls == 1
    cache2.close()


def test_prune_keeps_newest():
    cache = ToolReplayCache()
    execute = _Counter()
    for i in range(5):
        asyncio.run(
            with_tool_replay(
                cache,
                execute,
                tool_name="web_search",
                args={"q": f"q{i}"},
                node_label="n1",
                readonly_tools=["web_search"],
            )
        )
    assert cache.stats()["entries"] == 5
    removed = cache.prune(keep_last=2)
    assert removed == 3 and cache.stats()["entries"] == 2
    cache.close()


def test_exception_not_recorded():
    cache = ToolReplayCache()

    async def boom(**kwargs):
        raise RuntimeError("tool failed")

    try:
        asyncio.run(
            with_tool_replay(
                cache,
                boom,
                tool_name="web_search",
                args={"q": "x"},
                node_label="n1",
                readonly_tools=["web_search"],
            )
        )
    except RuntimeError:
        pass
    assert cache.stats()["entries"] == 0
    cache.close()


def test_execute_options_are_cache_identity():
    # #398: forwarded executor kwargs (timeout_s etc.) must key the cache.
    cache = ToolReplayCache()
    execute = _Counter()
    r1 = asyncio.run(
        with_tool_replay(
            cache,
            execute,
            tool_name="web_search",
            args={"q": "x"},
            node_label="n1",
            readonly_tools=["web_search"],
            timeout_s=1,
        )
    )
    assert r1["replayed"] is not True
    r2 = asyncio.run(
        with_tool_replay(
            cache,
            execute,
            tool_name="web_search",
            args={"q": "x"},
            node_label="n1",
            readonly_tools=["web_search"],
            timeout_s=2,
        )
    )
    assert r2["replayed"] is not True
    assert execute.calls == 2
    r3 = asyncio.run(
        with_tool_replay(
            cache,
            execute,
            tool_name="web_search",
            args={"q": "x"},
            node_label="n1",
            readonly_tools=["web_search"],
            timeout_s=1,
        )
    )
    assert r3["replayed"] is True
    assert execute.calls == 2
    assert tool_replay_key(
        tool_name="t", args={}, execute_options={"timeout_s": 1}
    ) != tool_replay_key(tool_name="t", args={}, execute_options={"timeout_s": 2})
