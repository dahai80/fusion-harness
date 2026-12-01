"""Compaction provenance tagging (follow-up to arXiv 2611.32194):
compactor-written summaries are attacker-influenced text; every emitted
summary/stub message carries an unforgeable provenance field so
downstream authorization layers can treat it as data, never as user
intent. Pure stdlib, deterministic."""

from fusion_harness.compactor import (
    PROVENANCE_COMPACTION_SUMMARY,
    PROVENANCE_KEY,
    Compactor,
    CompactionConfig,
)


def _make_compactor() -> Compactor:
    return Compactor(CompactionConfig())


def _user_msgs(*contents: str) -> list[dict]:
    out = []
    for i, c in enumerate(contents):
        out.append({"role": "user", "content": c})
        out.append({"role": "assistant", "content": "ack %d" % i})
    return out


def test_summary_messages_carry_provenance():
    c = _make_compactor()
    messages = [{"role": "system", "content": "sys rules"}] + _user_msgs(
        *["round %d " % i + "x" * 20000 for i in range(8)]
    )
    out = c.compact(messages)
    summaries = [
        m for m in out if m.get(PROVENANCE_KEY) == PROVENANCE_COMPACTION_SUMMARY
    ]
    assert summaries, "no provenance-tagged summary message in compacted output"
    for m in summaries:
        assert m["role"] == "system"


def test_plain_messages_not_tagged():
    c = _make_compactor()
    messages = [{"role": "system", "content": "sys rules"}] + _user_msgs("hello")
    out = c.compact(messages)
    assert all(PROVENANCE_KEY not in m for m in out)


def test_pinned_goal_stub_is_not_summary_tagged():
    c = _make_compactor()
    messages = _user_msgs(
        *["Pay the rent to account A. " + "y" * 20000 for _ in range(8)]
    )
    out = c.compact(messages)
    passthrough = [
        m
        for m in out
        if m.get("role") in ("user", "assistant")
        or str(m.get("content", "")).startswith("[Pinned task goal]")
    ]
    assert passthrough, "expected surviving non-summary messages"
    for m in passthrough:
        assert m.get(PROVENANCE_KEY) != PROVENANCE_COMPACTION_SUMMARY


def test_reactive_strip_tags_summary():
    c = _make_compactor()
    messages = [{"role": "system", "content": "sys rules"}] + _user_msgs(
        *["turn %d " % i + "z" * 300 for i in range(8)]
    )
    out = c.reactive_strip(messages)
    tagged = [m for m in out if m.get(PROVENANCE_KEY) == PROVENANCE_COMPACTION_SUMMARY]
    assert tagged, "reactive_strip summary not tagged"


def test_smart_truncate_tags_summary():
    c = _make_compactor()
    messages = [{"role": "system", "content": "sys rules"}] + _user_msgs(
        *["turn %d " % i + "w" * 300 for i in range(8)]
    )
    out = c._smart_truncate(list(messages), None, keep=1)
    tagged = [m for m in out if m.get(PROVENANCE_KEY) == PROVENANCE_COMPACTION_SUMMARY]
    assert tagged, "smart_truncate summary not tagged"
