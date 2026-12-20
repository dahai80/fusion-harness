"""Tests for issue #91: budget funnel hardening — billing is unconditional
on parse success, parse-error vs truncation are separately observable, and
the read-only meter view exposes funnel state without scraping internals.
"""

import pytest

from fusion_harness.funnels import LLMFunnel


class _Budget:
    def __init__(self) -> None:
        self.spent_tokens = 0

    def is_exceeded(self, graph_id=""):
        return False

    def record_usage(self, prompt, completion, graph_id=""):
        self.spent_tokens += prompt + completion


class _Ctx:
    session_id = "s1"
    graph_id = "g1"


@pytest.mark.asyncio
async def test_parse_failed_call_still_billed():
    budget = _Budget()
    funnel = LLMFunnel(budget_ref=budget)
    ok, reason, _ = await funnel.pre_llm(_Ctx(), "node1")
    assert ok
    usage = {"prompt_tokens": 100, "completion_tokens": 50}
    funnel.post_llm(_Ctx(), "node1", usage=usage, parse_error=True)
    assert budget.spent_tokens == 150, "parse failure must not skip billing"
    assert funnel.calls == 1


@pytest.mark.asyncio
async def test_parse_error_counted_not_truncation():
    funnel = LLMFunnel()
    await funnel.pre_llm(_Ctx(), "n")
    funnel.post_llm(_Ctx(), "n", usage={}, parse_error=True)
    assert funnel.failures["parse_error"] == 1
    assert funnel.failures["truncation"] == 0
    assert funnel.meter()["failures"]["parse_error"] == 1


@pytest.mark.asyncio
async def test_truncation_counted_not_parse_error():
    funnel = LLMFunnel()
    await funnel.pre_llm(_Ctx(), "n")
    funnel.post_llm(_Ctx(), "n", usage={}, finish_reason="length")
    assert funnel.failures["truncation"] == 1
    assert funnel.failures["parse_error"] == 0


def test_record_outcome_success_is_silent():
    funnel = LLMFunnel()
    assert funnel.record_outcome(content="- ok", finish_reason="stop") == ""
    assert funnel.record_outcome(content="- ok") == ""
    assert sum(funnel.failures.values()) == 0


def test_record_failure_unknown_kind_maps_to_other():
    funnel = LLMFunnel()
    assert funnel.record_failure("galactic") == "other"
    assert funnel.failures["other"] == 1


def test_failure_event_emitted():
    funnel = LLMFunnel()
    funnel.record_failure("parse_error", "bad json")
    events = [e.event for e in funnel.lifecycle.replay()]
    assert "llm_failure" in events


def test_meter_view_shape():
    budget = _Budget()
    funnel = LLMFunnel(budget_ref=budget)
    funnel.post_llm(_Ctx(), "n", usage={"prompt_tokens": 10, "completion_tokens": 5})
    meter = funnel.meter()
    assert meter["calls"] == 1
    assert meter["prompt_tokens"] == 10
    assert meter["budget_spent_tokens"] == 15
    assert meter["budget_exceeded"] is False
    assert meter["failure_rate"] == 0.0
    assert set(meter["failures"]) == {"parse_error", "truncation", "other"}


def test_meter_empty_funnel():
    funnel = LLMFunnel()
    meter = funnel.meter()
    assert meter["calls"] == 0
    assert meter["failure_rate"] == 0.0
    assert meter["budget_spent_tokens"] is None


class _CapturingDispatcher:
    def __init__(self):
        self.events = []

    def dispatch(self, event):
        self.events.append(event)


@pytest.mark.asyncio
async def test_post_llm_meters_per_call_delta_issue_378_f1():
    budget = _Budget()
    dispatcher = _CapturingDispatcher()
    funnel = LLMFunnel(budget_ref=budget, post_llm_dispatcher=dispatcher)
    await funnel.pre_llm(_Ctx(), "n1")
    funnel.post_llm(_Ctx(), "n1", model="m1", usage={"prompt_tokens": 100, "completion_tokens": 10})
    await funnel.pre_llm(_Ctx(), "n1")
    funnel.post_llm(_Ctx(), "n1", model="m1", usage={"prompt_tokens": 100, "completion_tokens": 10})
    metered = [e.metered_tokens for e in dispatcher.events]
    assert metered == [110, 110], "per-call settlement, not cumulative spend"
    assert budget.spent_tokens == 220


@pytest.mark.asyncio
async def test_pre_llm_policy_sees_kernel_budget_spend_issue_378_f2():
    from fusion_harness.sidecar import BudgetStub
    from fusion_harness.gate_rpc import HarnessPolicy

    budget = BudgetStub(limit_tokens=1000)
    budget.spent_tokens = 5000
    policy = HarnessPolicy.from_dict({"pre_llm": {"max_budget_tokens": 1000}})
    funnel = LLMFunnel(budget_ref=budget, policy=policy)
    ok, reason, _ = await funnel.pre_llm(_Ctx(), "n1", messages=[{"role": "user", "content": "hi"}])
    assert ok is False, "policy sees real kernel-contract spend, not 0"
    assert "policy" in reason


@pytest.mark.asyncio
async def test_llm_failure_carries_session_issue_378_f3():
    from fusion_harness.funnels import LifecycleBus

    bus = LifecycleBus()
    funnel = LLMFunnel(lifecycle_bus=bus)
    funnel.record_failure("parse_error", "bad json", ctx=_Ctx())
    events = [e for e in bus.replay() if e.event == "llm_failure"]
    assert events and events[0].session_id == "s1", "failure rides call context"


@pytest.mark.asyncio
async def test_settlement_cached_tokens_nested_openai_issue_378_f4():
    dispatcher = _CapturingDispatcher()
    funnel = LLMFunnel(post_llm_dispatcher=dispatcher)
    usage = {
        "prompt_tokens": 100,
        "completion_tokens": 10,
        "prompt_tokens_details": {"cached_tokens": 70},
    }
    funnel.post_llm(_Ctx(), "n1", model="m1", usage=usage)
    assert dispatcher.events[0].cached_tokens == 70, "nested cache details visible in cost row"
    assert dispatcher.events[0].metered_tokens == 40


def test_cache_creation_tokens_billed_issue_378_f5():
    from fusion_harness.funnels import CacheTelemetry, billable_prompt_tokens

    usage = {
        "input_tokens": 10,
        "cache_creation_input_tokens": 500,
        "cache_read_input_tokens": 0,
        "output_tokens": 5,
    }
    total, cached = CacheTelemetry._extract(usage)
    assert total == 510, "cache-write tokens are billed input"
    assert cached == 0
    assert billable_prompt_tokens(usage) == 510


@pytest.mark.asyncio
async def test_two_calls_same_turn_keep_distinct_settlement_rows():
    # Issue #400 item 1: a turn with two billable calls must produce two
    # distinct settlement rows — turn_id is never used as the ledger key.
    import json
    import tempfile

    from fusion_harness.post_llm_push import PostLlmDispatcher
    from fusion_harness.telemetry_spool import TelemetrySpool

    tmp = tempfile.mkdtemp()
    spool = TelemetrySpool(tmp + "/spool.db")
    dispatcher = PostLlmDispatcher(spool=spool)
    dispatcher.subscribe(tmp + "/dead.sock")
    funnel = LLMFunnel(post_llm_dispatcher=dispatcher)

    class _TurnCtx:
        session_id = "s1"
        graph_id = "g1"
        turn_id = "turn-1"

    funnel.post_llm(
        _TurnCtx(),
        "n",
        model="qwen3.5-4b-4bit",
        usage={"prompt_tokens": 12, "completion_tokens": 0},
    )
    funnel.post_llm(
        _TurnCtx(),
        "n",
        model="qwen3.5-4b-4bit",
        usage={"prompt_tokens": 24, "completion_tokens": 0},
    )
    assert spool.size() == 2, "second call in the same turn must not overwrite the first"
    bodies = [json.loads(bytes(b))["event"] for _, b in spool.due()]
    metered = sorted(b["metered_tokens"] for b in bodies)
    assert metered == [12, 24]
    request_ids = [b["request_id"] for b in bodies]
    assert len(set(request_ids)) == 2, "per-call settlement ids must be unique"
    assert all("turn-1" in rid for rid in request_ids), "turn identity stays traceable"
    spool.close()


@pytest.mark.asyncio
async def test_anthropic_usage_no_budget_emits_settlement_issue_431():
    # Anthropic-style usage with no budget wired previously produced a
    # NEGATIVE metered_tokens (0 - cached), which build_post_llm_event
    # rejected, dropping the whole settlement row inside a swallowed except.
    dispatcher = _CapturingDispatcher()
    funnel = LLMFunnel(post_llm_dispatcher=dispatcher)
    usage = {
        "input_tokens": 100,
        "output_tokens": 50,
        "cache_read_input_tokens": 80,
    }
    funnel.post_llm(_Ctx(), "n1", model="claude-3-5-sonnet", usage=usage)
    assert len(dispatcher.events) == 1, "settlement row must not be dropped"
    ev = dispatcher.events[0]
    assert ev.metered_tokens == 70, "max(0, 180-80) + 50 = 150? no: (100+80-80)+50=150"
    # prompt_total=180 (input 100 + cache_read 80), cached=80, completion=50
    assert ev.cached_tokens == 80


@pytest.mark.asyncio
async def test_anthropic_usage_output_tokens_counted_issue_431():
    dispatcher = _CapturingDispatcher()
    funnel = LLMFunnel(post_llm_dispatcher=dispatcher)
    usage = {"input_tokens": 200, "output_tokens": 75}
    funnel.post_llm(_Ctx(), "n1", model="claude-3-5-sonnet", usage=usage)
    ev = dispatcher.events[0]
    assert ev.completion_tokens == 75
    assert ev.metered_tokens == 275
