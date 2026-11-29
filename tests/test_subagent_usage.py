"""Tests for SubagentResult usage breakdown (issue #188)."""

import pytest

from fusion_harness.policies import TokenLedger
from fusion_harness.subagent import SubagentResult, SubagentRunner, SubagentSpec


def _ledger_runner():
    ledger = TokenLedger()

    def factory():
        return ledger

    return SubagentRunner(ledger_factory=factory), ledger


@pytest.mark.asyncio
async def test_usage_breakdown_from_ledger():
    runner, ledger = _ledger_runner()

    async def agent(spec, session):
        session.record_turn(tokens=30)
        ledger.append(scope=session.subagent_id, prompt_tokens=70, completion_tokens=5)
        return "done"

    result = await runner.run(SubagentSpec(name="a", prompt="p"), agent)
    assert result.status == "completed"
    assert result.usage == {
        "prompt_tokens": 70,
        "completion_tokens": 35,
        "reasoning_tokens": 0,
        "total_tokens": 105,
    }
    # tokens_spent is the budget-accounting view (record_turn moments);
    # usage recomputes the full ledger balance — never drifts from entries.


@pytest.mark.asyncio
async def test_usage_aggregate_without_ledger():
    runner = SubagentRunner()

    async def agent(spec, session):
        session.record_turn(tokens=42)
        return "done"

    result = await runner.run(SubagentSpec(name="a", prompt="p"), agent)
    assert result.usage == {"total_tokens": 42}


@pytest.mark.asyncio
async def test_usage_present_on_failure():
    runner, ledger = _ledger_runner()

    async def agent(spec, session):
        session.record_turn(tokens=10)
        raise RuntimeError("boom")

    result = await runner.run(SubagentSpec(name="a", prompt="p"), agent)
    assert result.status == "failed"
    assert result.usage["total_tokens"] == 10


def test_result_default_empty():
    result = SubagentResult(subagent_id="s", name="n", status="completed")
    assert result.usage == {}
