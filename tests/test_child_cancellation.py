"""Issue #443: canceled children must produce terminal results/events, never crash aggregation."""

import asyncio

import pytest

from fusion_harness.orchestrator import ParallelTeam
from fusion_harness.subagent import SubagentRunner, SubagentSpec


class _RecordingBus:
    def __init__(self) -> None:
        self.events = []

    def emit(self, source, event, payload, session_id=None):
        self.events.append((event, dict(payload)))


@pytest.mark.asyncio
async def test_direct_runner_cancellation_returns_failed_result_and_terminal_event():
    bus = _RecordingBus()
    runner = SubagentRunner(bus=bus)

    async def agent(spec, session):
        await asyncio.sleep(10)

    task = asyncio.ensure_future(runner.run(SubagentSpec(name="a", prompt="p"), agent))
    await asyncio.sleep(0.05)
    task.cancel()
    result = await task
    assert result.status == "failed"
    assert "cancel" in result.error.lower()
    starts = [e for e, _ in bus.events if e == "subagent_start"]
    ends = [e for e, _ in bus.events if e == "subagent_end"]
    assert len(starts) == 1
    assert len(ends) == 1


@pytest.mark.asyncio
async def test_team_run_aggregates_canceled_child_without_attribute_error():
    runner = SubagentRunner()

    async def ok_agent(spec, session):
        return "report"

    specs = [SubagentSpec(name="ok", prompt="p"), SubagentSpec(name="slow", prompt="p")]

    async def dispatch(spec, session):
        if spec.name == "ok":
            return "report"
        current = asyncio.current_task()
        asyncio.get_running_loop().call_later(0.05, current.cancel)
        await asyncio.sleep(10)

    team = ParallelTeam(runner)
    results = await team.run(specs, dispatch)
    assert len(results) == 2
    by_name = {r.name: r for r in results}
    assert by_name["ok"].status == "completed"
    assert by_name["ok"].summary == "report"
    assert by_name["slow"].status == "failed"
