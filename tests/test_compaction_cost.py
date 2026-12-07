"""Compaction cost-contract tests (issue #257): summarizer defaults to the
deterministic local path; LLM is explicit opt-in, metered and capped; one
audit line per compaction."""

import asyncio
import logging


from fusion_harness.compactor import CompactionConfig, Compactor

logging.getLogger().setLevel(logging.CRITICAL)


class _RecordingGateway:
    def __init__(self, content: str = "summary text " * 20):
        self.calls = 0
        self.content = content

    async def chat(self, messages=None, model=None, max_tokens=None, temperature=None):
        self.calls += 1
        return {"content": self.content}


class _Budget:
    def __init__(self):
        self.recorded = []

    def record_usage(self, prompt_tokens, completion_tokens):
        self.recorded.append((prompt_tokens, completion_tokens))


def _msgs():
    msgs = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "task: fix the thing"},
    ]
    for i in range(6):
        msgs.append({"role": "user", "content": f"question {i} " + "tok " * 300})
        msgs.append({"role": "assistant", "content": f"answer {i} " + "ans " * 300})
    return msgs


def test_default_never_calls_gateway():
    gw = _RecordingGateway()
    c = Compactor(CompactionConfig(context_window=4000), llm_gateway=gw)
    c.compact(_msgs())
    assert gw.calls == 0
    assert c._compaction_mode == "deterministic"
    assert c._compaction_llm_spend == {"in_tokens": 0, "out_tokens": 0}


def test_opt_in_config_routes_to_llm_and_meters():
    gw = _RecordingGateway()
    budget = _Budget()
    cfg = CompactionConfig(context_window=4000, llm_summarizer="llm", llm_token_budget=10**6)
    c = Compactor(cfg, llm_gateway=gw, budget=budget)
    out = c.compact(_msgs())
    assert gw.calls >= 1
    assert isinstance(out, list) and out
    assert c._compaction_mode == "llm"
    assert c._compaction_llm_spend["in_tokens"] > 0
    assert c._compaction_llm_spend["out_tokens"] > 0
    assert budget.recorded, "opt-in LLM spend must be metered into the budget"


def test_token_budget_caps_llm_spend():
    gw = _RecordingGateway()
    cfg = CompactionConfig(context_window=4000, llm_summarizer="llm", llm_token_budget=10**9)
    c = Compactor(cfg, llm_gateway=gw)
    c.compact(_msgs())
    first_calls = gw.calls
    cfg2 = CompactionConfig(context_window=4000, llm_summarizer="llm", llm_token_budget=0)
    c2 = Compactor(cfg2, llm_gateway=gw)
    c2.compact(_msgs())
    assert gw.calls == first_calls, "exhausted cap must refuse further gateway calls"
    assert c2.failure_stats["fallbacks"] >= 1


def test_env_opt_in():
    gw = _RecordingGateway()
    c = Compactor(CompactionConfig(context_window=4000), llm_gateway=gw)
    import os

    os.environ["FUSION_COMPACT_LLM"] = "1"
    try:
        c.compact(_msgs())
    finally:
        os.environ.pop("FUSION_COMPACT_LLM", None)
    assert gw.calls >= 1
    assert c._compaction_mode == "llm"


def test_single_audit_line_per_compaction(caplog):
    gw = _RecordingGateway()
    cfg = CompactionConfig(context_window=4000, llm_summarizer="llm", llm_token_budget=10**6)
    c = Compactor(cfg, llm_gateway=gw)
    with caplog.at_level(logging.INFO, logger="fusion_harness.compactor"):
        c.compact(_msgs())
    lines = [r.message for r in caplog.records if r.message.startswith("compaction mode=")]
    assert len(lines) == 1
    assert lines[0].startswith("compaction mode=llm in_tokens=")


def test_compact_async_opt_in_gating():
    gw = _RecordingGateway()
    c = Compactor(CompactionConfig(context_window=4000), llm_gateway=gw)
    asyncio.run(c.compact_async(_msgs()))
    assert gw.calls == 0

    c2 = Compactor(
        CompactionConfig(context_window=4000, llm_summarizer="llm", llm_token_budget=10**6),
        llm_gateway=gw,
    )
    asyncio.run(c2.compact_async(_msgs()))
    assert gw.calls >= 1


def test_deterministic_summary_still_lands():
    c = Compactor(CompactionConfig(context_window=4000))
    out = c.compact(_msgs())
    assert isinstance(out, list) and out
    assert all(m.get("content") is not None for m in out)
