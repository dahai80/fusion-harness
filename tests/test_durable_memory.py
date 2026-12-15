"""Durable memory tests — issue #315."""

from __future__ import annotations

from fusion_harness.compactor import Compactor


class TestDurableMemory:
    def test_remember_and_retrieve(self):
        c = Compactor()
        c.remember_durable("api_limit", "API returns 429 after 3 calls/min")
        assert c.durable_memories() == {"api_limit": "API returns 429 after 3 calls/min"}

    def test_forget_durable(self):
        c = Compactor()
        c.remember_durable("key1", "value1")
        assert c.forget_durable("key1")
        assert not c.forget_durable("key1")
        assert c.durable_memories() == {}

    def test_durable_system_segments(self):
        c = Compactor()
        c.remember_durable("key1", "value1")
        segments = c._durable_system_segments()
        assert len(segments) == 1
        assert segments[0]["role"] == "system"
        assert "key1" in segments[0]["content"]
        assert "value1" in segments[0]["content"]

    def test_inject_durable_memories_empty(self):
        c = Compactor()
        msgs = [{"role": "user", "content": "hello"}]
        result = c._inject_durable_memories(msgs)
        assert result == msgs

    def test_inject_durable_memories_inserts_after_system(self):
        c = Compactor()
        c.remember_durable("key1", "value1")
        msgs = [
            {"role": "system", "content": "existing system"},
            {"role": "user", "content": "hello"},
        ]
        result = c._inject_durable_memories(msgs)
        assert len(result) == 3
        assert result[0]["role"] == "system"
        assert result[0]["content"] == "existing system"
        assert result[1]["role"] == "system"
        assert "key1" in result[1]["content"]
        assert result[2]["role"] == "user"

    def test_inject_durable_memories_idempotent(self):
        c = Compactor()
        c.remember_durable("key1", "value1")
        msgs = [{"role": "user", "content": "hello"}]
        first = c._inject_durable_memories(msgs)
        second = c._inject_durable_memories(first)
        assert first == second

    def test_durable_survives_compaction(self):
        c = Compactor()
        c.remember_durable("critical", "API rate limit: 3 calls/min")
        # simulate a long conversation that triggers compaction
        msgs = [{"role": "user", "content": "hello"}] + [
            {"role": "assistant", "content": f"response {i}"} for i in range(100)
        ]
        result = c.compact(msgs, level="warning")
        durable_contents = [m["content"] for m in result if "critical" in str(m.get("content", ""))]
        assert len(durable_contents) == 1
        assert "API rate limit" in durable_contents[0]

    def test_durable_survives_hard_compaction(self):
        c = Compactor()
        c.remember_durable("critical", "API rate limit: 3 calls/min")
        msgs = [{"role": "user", "content": "hello"}] + [
            {"role": "assistant", "content": f"response {i}" * 100} for i in range(200)
        ]
        result = c.compact(msgs, level="error")
        durable_contents = [m["content"] for m in result if "critical" in str(m.get("content", ""))]
        assert len(durable_contents) == 1

    def test_no_durable_no_change(self):
        c = Compactor()
        msgs = [{"role": "user", "content": "hello"}]
        result = c.compact(msgs, level="warning")
        # no durable memories injected
        assert not any("[Durable memory" in str(m.get("content", "")) for m in result)
