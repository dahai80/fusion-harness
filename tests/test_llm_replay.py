# SPDX-License-Identifier: Apache-2.0
"""Durable replay for LLM steps: content-hash result cache, replay
without re-calling the engine, and no re-billing on the hit path."""

from __future__ import annotations

import asyncio

from fusion_harness.llm_replay import LLMReplayCache, llm_replay_key, with_replay


MSGS = [
    {"role": "user", "content": "plan the DAG"},
    {"role": "assistant", "content": "ok"},
]


def _call_counter(result=None):
    result = result or {
        "content": "answer",
        "finish_reason": "stop",
        "parse_error": False,
        "usage": {"prompt_tokens": 100, "completion_tokens": 10},
    }
    calls = []

    async def call(**kw):
        calls.append(kw)
        return dict(result)

    return call, calls


def test_key_is_content_addressed() -> None:
    a = llm_replay_key(model="m", messages=MSGS, node_label="n1")
    b = llm_replay_key(model="m", messages=MSGS, node_label="n1")
    assert a == b
    assert llm_replay_key(model="m2", messages=MSGS, node_label="n1") != a
    assert llm_replay_key(model="m", messages=MSGS, node_label="n2") != a
    assert llm_replay_key(model="m", messages=MSGS[:-1], node_label="n1") != a
    # Full-list hashing: two steps sharing only a suffix must not alias.
    long_tail = [{"role": "user", "content": "same tail"}]
    c = llm_replay_key(model="m", messages=[{"role": "user", "content": "A"}] + long_tail)
    d = llm_replay_key(model="m", messages=[{"role": "user", "content": "B"}] + long_tail)
    assert c != d


def test_miss_then_hit_no_recall() -> None:
    cache = LLMReplayCache()
    call, calls = _call_counter()
    first = asyncio.run(with_replay(cache, call, node_label="plan", model="m", messages=MSGS))
    assert first["replayed"] is not True
    assert len(calls) == 1
    second = asyncio.run(with_replay(cache, call, node_label="plan", model="m", messages=MSGS))
    assert second["replayed"] is True
    assert second["content"] == "answer"
    assert len(calls) == 1, "replay must not re-invoke the engine"
    stats = cache.stats()
    assert stats["entries"] == 1 and stats["hits"] == 1 and stats["misses"] == 1


def test_hit_fires_on_hit_callback() -> None:
    cache = LLMReplayCache()
    call, calls = _call_counter()
    seen = []
    asyncio.run(with_replay(cache, call, node_label="n", model="m", messages=MSGS))
    asyncio.run(
        with_replay(
            cache,
            call,
            node_label="n",
            model="m",
            messages=MSGS,
            on_hit=lambda e: seen.append(e),
        )
    )
    assert len(seen) == 1 and seen[0]["replayed"] is True
    # Callback errors never break the replay path.
    asyncio.run(
        with_replay(
            cache,
            call,
            node_label="n",
            model="m",
            messages=MSGS,
            on_hit=lambda e: 1 / 0,
        )
    )
    assert len(calls) == 1


def test_persist_across_instances(tmp_path) -> None:
    db = str(tmp_path / "replay.sqlite3")
    cache1 = LLMReplayCache(db)
    call, _ = _call_counter()
    asyncio.run(with_replay(cache1, call, node_label="n", model="m", messages=MSGS))
    key = llm_replay_key(model="m", messages=MSGS, node_label="n")
    assert cache1.lookup(key)["replayed"] is True
    cache1.close()
    # A fresh store over the same sqlite file replays the record.
    cache2 = LLMReplayCache(db)
    hit = cache2.lookup(key)
    assert hit is not None and hit["replayed"] is True and hit["content"] == "answer"
    cache2.close()


def test_prune_keeps_newest() -> None:
    cache = LLMReplayCache()
    for i in range(5):
        cache.record("k%d" % i, content="c%d" % i)
    removed = cache.prune(keep_last=2)
    assert removed == 3
    assert cache.stats()["entries"] == 2
    # Newest entries survive (insertion order ties -> newest written rows kept).
    assert cache.lookup("k4") is not None


def test_request_options_are_cache_identity() -> None:
    # #398: forwarded call options (temperature/tools/max_tokens) must key
    # the cache — different requests must not replay one another.
    cache = LLMReplayCache()
    call, calls = _call_counter({"content": "cold", "finish_reason": "stop", "usage": {}})
    asyncio.run(with_replay(cache, call, node_label="n", model="m", messages=MSGS, temperature=0.0))
    call2, calls2 = _call_counter({"content": "hot", "finish_reason": "stop", "usage": {}})
    second = asyncio.run(
        with_replay(cache, call2, node_label="n", model="m", messages=MSGS, temperature=1.0)
    )
    assert second["replayed"] is not True
    assert second["content"] == "hot"
    assert len(calls) == 1 and len(calls2) == 1
    third = asyncio.run(
        with_replay(cache, call, node_label="n", model="m", messages=MSGS, temperature=0.0)
    )
    assert third["replayed"] is True
    assert third["content"] == "cold"
    assert llm_replay_key(
        model="m", messages=MSGS, call_options={"max_tokens": 8}
    ) != llm_replay_key(model="m", messages=MSGS, call_options={"max_tokens": 128})


def test_truncated_result_not_recorded() -> None:
    # #398: finish_reason=length is retryable, not replayable.
    cache = LLMReplayCache()
    call, calls = _call_counter({"content": "partial", "finish_reason": "length", "usage": {}})
    first = asyncio.run(with_replay(cache, call, node_label="n", model="m", messages=MSGS))
    assert first["replayed"] is not True
    second = asyncio.run(with_replay(cache, call, node_label="n", model="m", messages=MSGS))
    assert second["replayed"] is not True
    assert len(calls) == 2


def test_parse_error_result_not_recorded() -> None:
    # #398: parse failure must not become a permanent durable hit.
    cache = LLMReplayCache()
    call, calls = _call_counter(
        {"content": "not-json", "finish_reason": "stop", "parse_error": True, "usage": {}}
    )
    asyncio.run(with_replay(cache, call, node_label="n", model="m", messages=MSGS))
    second = asyncio.run(with_replay(cache, call, node_label="n", model="m", messages=MSGS))
    assert second["replayed"] is not True
    assert len(calls) == 2
