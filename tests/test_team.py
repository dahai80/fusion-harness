"""Team entity tests (issue #31, T1): TeamDefinition validation,
TeamRuntime lifecycle/task-board/mailbox/persistence, zero-model-call CI check."""

import json
import os

import pytest

from fusion_harness.funnels import LifecycleBus
from fusion_harness.spawn_protocol import SpawnBrief
from fusion_harness.subagent import SubagentResult
from fusion_harness.team import TeamDefError, TeamDefinition, TeamMember
from fusion_harness.team_runtime import (
    MSG_TYPES,
    TeamMessage,
    TeamMessageError,
    TeamRuntime,
    TeamStateError,
    TeamTask,
)


def _member(name, **kw):
    return TeamMember(name=name, role="worker", **kw)


def _definition(**kw):
    params = dict(
        name="scan-team",
        namespace_key="team:scan-2026-11",
        members=[_member("lead"), _member("worker1"), _member("worker2")],
    )
    params.update(kw)
    return TeamDefinition(**params)


def _brief(token_budget=5000):
    return SpawnBrief(
        objective="scan module X",
        output_format="json findings list",
        tool_guidance="use ripgrep",
        boundaries="read-only",
        token_budget=token_budget,
        concurrency=1,
        depth=1,
    )


class TestTeamDefinition:
    def test_valid_definition(self):
        d = _definition()
        assert d.memory_anchor == {"tier": "team", "key": "team:scan-2026-11"}

    def test_duplicate_names_rejected(self):
        with pytest.raises(TeamDefError):
            TeamDefinition(name="t", namespace_key="k", members=[_member("a"), _member("a")])

    def test_empty_namespace_rejected(self):
        with pytest.raises(TeamDefError):
            TeamDefinition(name="t", namespace_key="", members=[_member("a")])

    def test_depth_overflow_rejected(self):
        with pytest.raises(TeamDefError):
            _definition(max_depth=4)

    def test_member_budget_over_lead_rejected(self):
        with pytest.raises(TeamDefError):
            _definition(lead_budget_tokens=1000, members=[_member("a", budget_tokens=5000)])


class TestMemberSpendAccessor:
    def test_empty_ledger(self):
        rt = TeamRuntime(_definition(), state_dir=temp_dir())
        assert rt.member_spend() == {}

    def test_returns_copy_isolated_from_internal(self):
        rt = TeamRuntime(_definition(), state_dir=temp_dir())
        rt._member_spent["worker1"] = 12345
        view = rt.member_spend()
        assert view == {"worker1": 12345}
        view["worker1"] = 0
        view["worker2"] = 999
        assert rt._member_spent == {"worker1": 12345}


class TestLifecycle:
    def test_legal_path(self):
        rt = TeamRuntime(_definition(), state_dir=temp_dir())
        assert rt.lifecycle == "DEFINED"
        rt.activate()
        rt.pause()
        rt.resume()
        rt.disband()
        assert rt.lifecycle == "DISBANDED"

    def test_illegal_transitions_raise_typed(self):
        rt = TeamRuntime(_definition(), state_dir=temp_dir())
        with pytest.raises(TeamStateError):
            rt.pause()
        rt.activate()
        rt.disband()
        with pytest.raises(TeamStateError):
            rt.resume()


def temp_dir():
    import tempfile

    return tempfile.mkdtemp(prefix="team-rt-")


class TestTaskBoard:
    def test_whitelist_transitions(self):
        rt = TeamRuntime(_definition(), state_dir=temp_dir())
        rt.activate()
        tid = rt.add_task(TeamTask(title="scan", detail="d"))
        assert tid == "scan-team-t1"
        rt.transition_task(tid, "in_progress")
        rt.transition_task(tid, "done")
        assert rt.task(tid).status == "done"

    def test_illegal_transition_typed_error(self):
        rt = TeamRuntime(_definition(), state_dir=temp_dir())
        rt.activate()
        tid = rt.add_task(TeamTask(title="t"))
        with pytest.raises(TeamStateError):
            rt.transition_task(tid, "done")

    def test_blocked_requires_blocked_by(self):
        rt = TeamRuntime(_definition(), state_dir=temp_dir())
        rt.activate()
        tid = rt.add_task(TeamTask(title="t"))
        with pytest.raises(TeamStateError):
            rt.transition_task(tid, "blocked", blocked_by=[])
        rt.transition_task(tid, "blocked", blocked_by=["dep-x"])
        assert rt.task(tid).blocked_by == ["dep-x"]

    def test_claim_is_atomic_single_winner(self):
        rt = TeamRuntime(_definition(), state_dir=temp_dir())
        rt.activate()
        tid = rt.add_task(TeamTask(title="t"))
        assert rt.claim_task(tid, "worker1") is True
        assert rt.claim_task(tid, "worker2") is False
        assert rt.task(tid).assignee == "worker1"


class TestMemberExecution:
    def test_constraints_stack_only_tighten(self):
        rt = TeamRuntime(
            _definition(
                members=[_member("w", tool_allowlist=["read_file"], permission_mode="plan")]
            ),
            state_dir=temp_dir(),
        )
        rt.activate()
        member = rt.definition.member("w")
        tid = rt.add_task(TeamTask(title="t"))
        captured = {}

        async def fake_run(spec, agent_fn, event_sink=None, steer_queue=None, **kwargs):
            captured["spec"] = spec
            return SubagentResult(
                subagent_id="s1", name=member.name, status="completed", summary="done"
            )

        rt.runner.run = fake_run
        import asyncio

        result = asyncio.run(rt.run_member(member, tid, _brief(token_budget=1000), None))
        assert result.status == "completed"
        spec = captured["spec"]
        assert spec.tool_allowlist == ["read_file"]
        assert spec.permission_mode == "plan"
        assert spec.budget_tokens == 1000
        board = rt.task(tid).metadata["results"]
        assert board[0]["summary"] == "done"

    def test_depth_overflow_rejected_at_runtime(self):
        rt = TeamRuntime(_definition(max_depth=2), state_dir=temp_dir())
        rt.activate()
        tid = rt.add_task(TeamTask(title="t"))
        import asyncio

        with pytest.raises(TeamStateError):
            asyncio.run(rt.run_member(rt.definition.member("lead"), tid, _brief(), None, depth=2))
        asyncio.run(rt.run_member(rt.definition.member("lead"), tid, _brief(), None, depth=1))

    def test_member_failure_lands_on_board_not_raised(self):
        rt = TeamRuntime(_definition(), state_dir=temp_dir())
        rt.activate()
        tid = rt.add_task(TeamTask(title="t"))

        async def boom(spec, agent_fn):
            raise RuntimeError("child exploded")

        import asyncio

        result = asyncio.run(rt.run_member(rt.definition.member("worker1"), tid, _brief(), boom))
        assert result.status == "failed"
        assert rt.task(tid).metadata["results"][0]["status"] == "failed"


class TestMailbox:
    def test_send_delivered_only_on_write_success(self):
        rt = TeamRuntime(_definition(), state_dir=temp_dir())
        rt.activate()
        outcome = rt.send(TeamMessage(type="text", sender="lead", recipient="worker1", body="hi"))
        assert outcome["delivered"] is True
        assert outcome["msg_id"].startswith("msg_")
        record = rt.inbox("worker1")[0]
        assert record["body"] == "hi"
        assert record["msg_id"] == outcome["msg_id"]

    def test_send_failure_returns_delivered_false(self):
        rt = TeamRuntime(_definition(), state_dir=temp_dir())
        rt.activate()
        rt._inbox_path = lambda name: "/proc/nonexistent-dir/x.json"
        outcome = rt.send(TeamMessage(type="text", sender="lead", recipient="worker1", body="hi"))
        assert outcome["delivered"] is False
        assert outcome["msg_id"].startswith("msg_")
        assert rt.inbox("worker1") == []

    def test_message_type_enum_validated(self):
        with pytest.raises(TeamMessageError):
            TeamMessage(type="gossip", sender="lead", recipient="worker1")
        assert set(MSG_TYPES) == {
            "text",
            "plan_approval",
            "shutdown_request",
            "shutdown_response",
            "destructive_gate",
        }

    def test_destructive_gate_message_round_trips(self):
        # Issue #153: destructive_gate cards are inert mailbox data; approval
        # resolution stays host-side (ApprovalGate/HumanGate queue, harness #66).
        rt = TeamRuntime(_definition(), state_dir=temp_dir())
        rt.activate()
        card = json.dumps({"gate_call_id": "call_deadbeef", "risk": "high"})
        outcome = rt.send(
            TeamMessage(
                type="destructive_gate",
                sender="lead",
                recipient="worker1",
                body=card,
            )
        )
        assert outcome["delivered"] is True
        inbox = rt.inbox("worker1")
        assert len(inbox) == 1
        assert inbox[0]["type"] == "destructive_gate"
        assert json.loads(inbox[0]["body"])["gate_call_id"] == "call_deadbeef"

    def test_broadcast_one_delivery_per_member(self):
        rt = TeamRuntime(_definition(), state_dir=temp_dir())
        rt.activate()
        assert rt.broadcast("lead", "standup") == 2
        assert len(rt.inbox("worker1")) == 1
        assert len(rt.inbox("worker2")) == 1
        assert rt.inbox("lead") == []


class TestMessageExtension:
    def test_msg_id_generated_stored_unique(self):
        rt = TeamRuntime(_definition(), state_dir=temp_dir())
        rt.activate()
        first = rt.send(TeamMessage(type="text", sender="lead", recipient="worker1", body="a"))
        second = rt.send(TeamMessage(type="text", sender="lead", recipient="worker1", body="b"))
        assert first["msg_id"] != second["msg_id"]
        inbox = rt.inbox("worker1")
        assert [r["msg_id"] for r in inbox] == [first["msg_id"], second["msg_id"]]

    def test_reply_to_malformed_rejected(self):
        with pytest.raises(TeamMessageError):
            TeamMessage(type="text", sender="lead", recipient="worker1", reply_to="abc123")
        msg = TeamMessage(type="text", sender="lead", recipient="worker1", reply_to="msg_ab12cd34")
        assert msg.reply_to == "msg_ab12cd34"

    def test_unknown_mention_rejected_at_send(self):
        rt = TeamRuntime(_definition(), state_dir=temp_dir())
        rt.activate()
        with pytest.raises(TeamStateError):
            rt.send(
                TeamMessage(
                    type="text",
                    sender="lead",
                    recipient="worker1",
                    mentions=("ghost-member",),
                )
            )
        assert rt.inbox("worker1") == []

    def test_known_mention_and_fields_persisted(self):
        rt = TeamRuntime(_definition(), state_dir=temp_dir())
        rt.activate()
        outcome = rt.send(
            TeamMessage(
                type="text",
                sender="lead",
                recipient="worker1",
                body="check",
                mentions=("worker2",),
                attachments=("run1/out.json",),
                audio_ref="run1/voice.wav",
                transcript="please verify",
            )
        )
        assert outcome["delivered"] is True
        record = rt.inbox("worker1")[0]
        assert record["mentions"] == ["worker2"]
        assert record["attachments"] == ["run1/out.json"]
        assert record["audio_ref"] == "run1/voice.wav"
        assert record["transcript"] == "please verify"

    def test_broadcast_with_mention_delivers_excluding_sender(self):
        rt = TeamRuntime(_definition(), state_dir=temp_dir())
        rt.activate()
        delivered = rt.broadcast("worker1", "standup", mentions=("worker2",))
        assert delivered == 2
        assert len(rt.inbox("worker2")) == 1
        assert len(rt.inbox("lead")) == 1
        assert rt.inbox("worker1") == []

    def test_broadcast_unknown_mention_rejected_up_front(self):
        rt = TeamRuntime(_definition(), state_dir=temp_dir())
        rt.activate()
        with pytest.raises(TeamStateError):
            rt.broadcast("lead", "standup", mentions=("nobody",))
        assert rt.inbox("worker1") == []
        assert rt.inbox("worker2") == []

    def test_empty_attachment_string_rejected(self):
        with pytest.raises(TeamMessageError):
            TeamMessage(type="text", sender="lead", recipient="worker1", attachments=("",))

    def test_old_persisted_record_loads_with_defaults(self):
        rt = TeamRuntime(_definition(), state_dir=temp_dir())
        rt.activate()
        pre_extension = {
            "type": "text",
            "sender": "lead",
            "recipient": "worker1",
            "body": "legacy",
        }
        rt._inboxes["worker1"].append(pre_extension)
        path = os.path.join(rt.state_dir, "state.json")
        rt.save_state(path)

        rt2 = TeamRuntime(_definition(), state_dir=temp_dir())
        rt2.load_state(path)
        records = rt2.inbox("worker1")
        assert records[0]["body"] == "legacy"
        assert records[0].get("msg_id", "") == ""
        assert records[0].get("mentions") is None or records[0].get("mentions") in ((), None)


class TestPersistence:
    def test_roundtrip_reproduces_board_and_inboxes(self):
        state_dir = temp_dir()
        rt = TeamRuntime(_definition(), state_dir=state_dir)
        rt.activate()
        tid = rt.add_task(TeamTask(title="t1", detail="d"))
        rt.transition_task(tid, "in_progress")
        rt.claim_task(tid, "worker1")
        rt.send(TeamMessage(type="text", sender="lead", recipient="worker2", body="m1"))
        path = os.path.join(state_dir, "state.json")
        rt.save_state(path)
        before_board = {k: v.status for k, v in rt._tasks.items()}
        before_inbox = rt.inbox("worker2")

        rt2 = TeamRuntime(_definition(), state_dir=temp_dir())
        rt2.load_state(path)
        after_board = {k: v.status for k, v in rt2._tasks.items()}
        after_inbox = rt2.inbox("worker2")
        assert before_board == after_board
        assert before_inbox == after_inbox
        assert rt2.task(tid).assignee == "worker1"
        assert json.load(open(path))["lifecycle"] == "ACTIVE"

    def test_load_foreign_state_rejected(self):
        rt = TeamRuntime(_definition(name="other"), state_dir=temp_dir())
        path = os.path.join(temp_dir(), "s.json")
        with open(path, "w") as fh:
            json.dump(
                {
                    "definition": {"name": "scan-team"},
                    "lifecycle": "DEFINED",
                    "task_seq": 0,
                    "tasks": {},
                    "inboxes": {},
                },
                fh,
            )
        with pytest.raises(TeamStateError):
            rt.load_state(path)


class TestZeroModelCalls:
    def test_no_model_call_tokens_in_source(self):
        repo = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        for fname in (
            "team.py",
            "team_runtime.py",
            "scoped_permissions.py",
            "dag_node.py",
            "checkpoint_binding.py",
            "trajectory.py",
        ):
            src = open(os.path.join(repo, "fusion_harness", fname)).read()
            for banned in ("llm_gateway", "MLXClient", "mlx_client", ".chat(", "compactor"):
                assert banned not in src, "%s references %s" % (fname, banned)


class TestBusEvents:
    def test_task_and_msg_events_flow(self):
        bus = LifecycleBus()
        events = []
        bus.subscribe(lambda ev: events.append(ev.event))
        rt = TeamRuntime(_definition(), bus=bus, state_dir=temp_dir())
        rt.activate()
        rt.add_task(TeamTask(title="t"))
        rt.send(TeamMessage(type="text", sender="lead", recipient="worker1", body="b"))
        assert "team.task.added" in events
        assert "team.msg.sent" in events


class TestIssue380:
    def test_t1_reset_to_todo_clears_assignee(self):
        rt = TeamRuntime(_definition(), state_dir=temp_dir())
        rt.activate()
        tid = rt.add_task(TeamTask(title="t1", detail="d"))
        rt.transition_task(tid, "in_progress")
        rt.claim_task(tid, "worker1")
        rt.transition_task(tid, "todo")
        assert rt.task(tid).assignee is None, "pick-pool return must clear stale assignee"
        assert rt.claim_task(tid, "worker2") is True
        assert rt.claim_task(tid, "worker1") is False

    def test_t2_member_spent_survives_roundtrip(self):
        state_dir = temp_dir()
        rt = TeamRuntime(_definition(), state_dir=state_dir)
        rt.activate()
        rt._member_spent["worker1"] = 80
        path = os.path.join(state_dir, "state.json")
        rt.save_state(path)
        rt2 = TeamRuntime(_definition(), state_dir=temp_dir())
        rt2.load_state(path)
        assert rt2.member_spend() == {"worker1": 80}

    def test_t2_load_legacy_state_without_ledger(self):
        rt = TeamRuntime(_definition(), state_dir=temp_dir())
        rt.activate()
        rt._member_spent["worker1"] = 80
        path = os.path.join(temp_dir(), "legacy.json")
        rt.save_state(path)
        data = json.load(open(path))
        del data["member_spent"]
        json.dump(data, open(path, "w"))
        rt2 = TeamRuntime(_definition(), state_dir=temp_dir())
        rt2.load_state(path)
        assert rt2.member_spend() == {}, "older state files load with empty ledger"

    def test_t4_send_after_disband_rejected(self):
        state_dir = temp_dir()
        rt = TeamRuntime(_definition(), state_dir=state_dir)
        rt.activate()
        inbox = os.path.join(state_dir, "inboxes", "worker1.json")
        rt.send(TeamMessage(type="text", sender="lead", recipient="worker1", body="pre"))
        assert os.path.exists(inbox)
        rt.disband(cleanup_inboxes=True)
        assert not os.path.exists(inbox)
        with pytest.raises(TeamStateError, match="DISBANDED"):
            rt.send(TeamMessage(type="text", sender="lead", recipient="worker1", body="m"))
        assert not os.path.exists(inbox), "no inbox file recreated after disband"

    def test_t5_resubmit_after_approved(self):
        rt = TeamRuntime(_definition(), state_dir=temp_dir())
        rt.activate()
        tid = rt.add_task(TeamTask(title="t1", detail="d", requires_independent_review=True))
        # requires_independent_review auto-promotes to needs_review on
        # construction; the reviewer records directly.
        assert rt.task(tid).review_state == "needs_review"
        rt.record_review(tid, "worker2", "approved")
        assert rt.task(tid).review_state == "approved"
        # Issue #380 T5: rework loop may resubmit from approved.
        rt.submit_for_review(tid)
        assert rt.task(tid).review_state == "needs_review"


class TestLeadSenderAndRollbackIssues:
    def test_lead_alias_accepted_as_sender_issue_422(self):
        rt = TeamRuntime(_definition(), state_dir=temp_dir())
        rt.activate()
        outcome = rt.send(TeamMessage(type="text", sender="lead", recipient="worker1", body="hi"))
        assert outcome["delivered"] is True
        assert rt.inbox("worker1")[0]["sender"] == "lead"

    def test_unknown_recipient_rejected_issue_422(self):
        rt = TeamRuntime(_definition(), state_dir=temp_dir())
        rt.activate()
        with pytest.raises(Exception):
            rt.send(TeamMessage(type="text", sender="worker1", recipient="nobody", body="hi"))

    def test_unknown_sender_rejected_issue_422(self):
        rt = TeamRuntime(_definition(), state_dir=temp_dir())
        rt.activate()
        with pytest.raises(Exception):
            rt.send(TeamMessage(type="text", sender="nobody", recipient="worker1", body="hi"))

    def test_rollback_removes_exact_record_issue_428(self):
        # On persist failure the rollback must remove the record we appended,
        # not the tail — a concurrent sender may have appended after us.
        rt = TeamRuntime(_definition(), state_dir=temp_dir())
        rt.activate()
        inbox = rt._inboxes["worker1"]
        original_persist = rt._persist_inbox

        def failing_persist(recipient):
            # Simulate another sender appending between our append and the
            # rollback path.
            inbox.append({"type": "text", "sender": "worker2", "body": "concurrent"})
            return False

        rt._persist_inbox = failing_persist
        outcome = rt.send(TeamMessage(type="text", sender="lead", recipient="worker1", body="ours"))
        assert outcome["delivered"] is False
        # Our record is gone; the concurrent record survives.
        bodies = [r["body"] for r in inbox]
        assert "ours" not in bodies
        assert "concurrent" in bodies
        rt._persist_inbox = original_persist
