"""Tests for issue #273: TeamRuntime.run_member must hand the dispatcher's
tool surface and permission mode to SubagentRunner.run (members were spawned
with a zero-tool surface), and a member that declares output_artifacts must
have written them via a tool call — prose-only "completed" runs downgrade to
failed."""

import asyncio
import tempfile

from fusion_harness.spawn_protocol import SpawnBrief
from fusion_harness.subagent import SubagentResult
from fusion_harness.team import TeamDefinition, TeamMember
from fusion_harness.team_runtime import TeamRuntime, TeamTask


def _member(name, **kw):
    return TeamMember(name=name, role="worker", **kw)


def _definition(**kw):
    params = dict(
        name="tool-team",
        namespace_key="team:tools-2026-12",
        members=[_member("w", tool_allowlist=["read_file", "write_file"])],
    )
    params.update(kw)
    return TeamDefinition(**params)


def _brief(token_budget=5000):
    return SpawnBrief(
        objective="do the thing",
        output_format="text",
        tool_guidance="use tools",
        boundaries="read-write",
        token_budget=token_budget,
        concurrency=1,
        depth=1,
    )


def _runtime(parent_tools=None, parent_mode="default", member_kw=None):
    rt = TeamRuntime(
        _definition(members=[_member("w", **(member_kw or {}))]),
        state_dir=tempfile.mkdtemp(),
        parent_tools=parent_tools,
        parent_mode=parent_mode,
    )
    rt.activate()
    return rt


def _run(rt, member, tid, captured, status="completed", tool_events=()):
    async def fake_run(spec, agent_fn, event_sink=None, steer_queue=None, **kwargs):
        captured["kwargs"] = kwargs
        captured["spec"] = spec
        for ev in tool_events:
            event_sink("tool_call", ev)
        return SubagentResult(subagent_id="s1", name=member.name, status=status, summary="done")

    rt.runner.run = fake_run
    return asyncio.run(rt.run_member(member, tid, _brief(), None))


def test_ctor_defaults_keep_legacy_passthrough():
    rt = _runtime()
    captured = {}
    member = rt.definition.member("w")
    tid = rt.add_task(TeamTask(title="t"))
    _run(rt, member, tid, captured)
    assert captured["kwargs"]["parent_tools"] == []
    assert captured["kwargs"]["parent_mode"] == "default"


def test_dispatcher_surface_threaded_into_runner():
    rt = _runtime(parent_tools=["read_file", "write_file", "shell"], parent_mode="plan")
    captured = {}
    member = rt.definition.member("w")
    tid = rt.add_task(TeamTask(title="t"))
    _run(rt, member, tid, captured)
    assert captured["kwargs"]["parent_tools"] == ["read_file", "write_file", "shell"]
    assert captured["kwargs"]["parent_mode"] == "plan"


def test_percall_override_wins_over_ctor():
    rt = _runtime(parent_tools=["read_file"], parent_mode="plan")
    captured = {}
    member = rt.definition.member("w")
    tid = rt.add_task(TeamTask(title="t"))

    async def fake_run(spec, agent_fn, event_sink=None, steer_queue=None, **kwargs):
        captured["kwargs"] = kwargs
        return SubagentResult(subagent_id="s1", name=member.name, status="completed", summary="ok")

    rt.runner.run = fake_run
    asyncio.run(
        rt.run_member(member, tid, _brief(), None, parent_tools=["grep"], parent_mode="approved")
    )
    assert captured["kwargs"]["parent_tools"] == ["grep"]
    assert captured["kwargs"]["parent_mode"] == "approved"


def test_declared_artifact_written_stays_completed():
    rt = _runtime(
        parent_tools=["write_file"],
        member_kw={"output_artifacts": ["out/report.md"]},
    )
    captured = {}
    member = rt.definition.member("w")
    tid = rt.add_task(TeamTask(title="t"))
    result = _run(
        rt,
        member,
        tid,
        captured,
        tool_events=[{"tool": "write_file", "args": {"path": "out/report.md", "text": "hi"}}],
    )
    assert result.status == "completed"


def test_declared_artifact_missing_downgrades_to_failed():
    rt = _runtime(
        parent_tools=["write_file"],
        member_kw={"output_artifacts": ["out/report.md"]},
    )
    captured = {}
    member = rt.definition.member("w")
    tid = rt.add_task(TeamTask(title="t"))
    result = _run(rt, member, tid, captured, tool_events=[{"tool": "read_file", "args": {}}])
    assert result.status == "failed"
    assert "out/report.md" in result.error
    # Downgrade must still land on the task board as failed, not completed.
    recorded = rt._require_task(tid).metadata["results"][-1]
    assert recorded["status"] == "failed"


def test_no_declaration_keeps_legacy_behavior():
    rt = _runtime(parent_tools=["write_file"])
    captured = {}
    member = rt.definition.member("w")
    tid = rt.add_task(TeamTask(title="t"))
    result = _run(rt, member, tid, captured, tool_events=[])
    assert result.status == "completed"


def test_failed_run_not_downgraded_by_artifacts():
    rt = _runtime(
        parent_tools=["write_file"],
        member_kw={"output_artifacts": ["out/report.md"]},
    )
    captured = {}
    member = rt.definition.member("w")
    tid = rt.add_task(TeamTask(title="t"))
    result = _run(rt, member, tid, captured, status="failed", tool_events=[])
    assert result.status == "failed"
    assert "artifacts" not in result.error


def test_read_only_does_not_satisfy_artifact_issue_428():
    # Case A: a path-bearing read_file must not satisfy the declared-artifact
    # contract (the path existed from a prior attempt; the member only read it).
    rt = _runtime(
        parent_tools=["read_file"],
        member_kw={"output_artifacts": ["out/report.md"]},
    )
    captured = {}
    member = rt.definition.member("w")
    tid = rt.add_task(TeamTask(title="t"))
    result = _run(
        rt,
        member,
        tid,
        captured,
        tool_events=[{"tool": "read_file", "args": {"path": "out/report.md"}}],
    )
    assert result.status == "failed"


def test_mention_in_unrelated_args_does_not_satisfy_issue_428():
    # Case B: echoing the path inside shell_exec args must not count.
    rt = _runtime(
        parent_tools=["shell_exec"],
        member_kw={"output_artifacts": ["out/report.md"]},
    )
    captured = {}
    member = rt.definition.member("w")
    tid = rt.add_task(TeamTask(title="t"))
    result = _run(
        rt,
        member,
        tid,
        captured,
        tool_events=[{"tool": "shell_exec", "args": {"cmd": "echo 'write out/report.md later'"}}],
    )
    assert result.status == "failed"


def test_prefix_sibling_path_does_not_satisfy_issue_428():
    # Case C: writing out/report.md.bak must not satisfy out/report.md.
    rt = _runtime(
        parent_tools=["write_file"],
        member_kw={"output_artifacts": ["out/report.md"]},
    )
    captured = {}
    member = rt.definition.member("w")
    tid = rt.add_task(TeamTask(title="t"))
    result = _run(
        rt,
        member,
        tid,
        captured,
        tool_events=[{"tool": "write_file", "args": {"path": "out/report.md.bak"}}],
    )
    assert result.status == "failed"


def test_exact_write_still_satisfies_issue_428():
    rt = _runtime(
        parent_tools=["write_file"],
        member_kw={"output_artifacts": ["out/report.md"]},
    )
    captured = {}
    member = rt.definition.member("w")
    tid = rt.add_task(TeamTask(title="t"))
    result = _run(
        rt,
        member,
        tid,
        captured,
        tool_events=[{"tool": "write_file", "args": {"path": "out/report.md"}}],
    )
    assert result.status == "completed"
