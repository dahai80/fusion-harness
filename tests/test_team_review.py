"""Tests for team-kernel review state + reviewer independence (issue #186)."""

import pytest

from fusion_harness import REVIEW_STATES
from fusion_harness.team import TeamDefinition, TeamMember
from fusion_harness.team_runtime import TeamRuntime, TeamStateError, TeamTask


def _runtime(requires_review=False, members=("alice", "bob")):
    definition = TeamDefinition(
        name="t",
        namespace_key="team:t",
        members=[
            TeamMember(name=m, role="worker", tool_allowlist=(), budget_tokens=1000)
            for m in members
        ],
    )
    rt = TeamRuntime(definition)
    rt.activate()
    task = TeamTask(
        title="do thing",
        requires_independent_review=requires_review,
    )
    task_id = rt.add_task(task)
    return rt, task_id


def test_review_states_vocabulary():
    assert REVIEW_STATES == ("none", "needs_review", "needs_fix", "approved")


def test_flat_team_unchanged_done_without_review():
    rt, task_id = _runtime()
    rt.transition_task(task_id, "in_progress")
    rt.transition_task(task_id, "done")
    assert rt.task(task_id).status == "done"
    assert rt.task(task_id).review_state == "none"


def test_review_flag_defaults_to_needs_review():
    rt, task_id = _runtime(requires_review=True)
    assert rt.task(task_id).review_state == "needs_review"


def test_done_gate_blocks_unapproved_review_task():
    rt, task_id = _runtime(requires_review=True)
    rt.transition_task(task_id, "in_progress")
    with pytest.raises(TeamStateError) as exc:
        rt.transition_task(task_id, "done")
    assert "review_not_approved" in str(exc.value)


def test_independence_refuses_self_review():
    rt, task_id = _runtime(requires_review=True, members=("alice", "bob"))
    rt.claim_task(task_id, "alice")
    with pytest.raises(TeamStateError) as exc:
        rt.record_review(task_id, "alice", "approved")
    assert "reviewer_independence_violation" in str(exc.value)
    assert rt.task(task_id).review_state == "needs_review"


def test_independent_review_approves_and_gates_done():
    rt, task_id = _runtime(requires_review=True, members=("alice", "bob"))
    rt.claim_task(task_id, "alice")
    rt.record_review(task_id, "bob", "approved")
    task = rt.task(task_id)
    assert task.review_state == "approved"
    assert task.reviewer == "bob"
    rt.transition_task(task_id, "in_progress")
    rt.transition_task(task_id, "done")
    assert rt.task(task_id).status == "done"


def test_review_provenance_recorded():
    rt, task_id = _runtime(requires_review=True, members=("alice", "bob"))
    rt.claim_task(task_id, "alice")
    rt.record_review(task_id, "bob", "needs_fix")
    entry = rt.task(task_id).metadata["results"][-1]
    assert entry == {
        "type": "review",
        "reviewer": "bob",
        "author": "alice",
        "verdict": "needs_fix",
        "independent": True,
    }
    # rework loop: needs_fix -> needs_review -> approved
    rt.submit_for_review(task_id)
    rt.record_review(task_id, "bob", "approved")
    assert rt.task(task_id).review_state == "approved"


def test_verdict_requires_submission_first():
    rt, task_id = _runtime()
    rt.claim_task(task_id, "alice")
    with pytest.raises(TeamStateError):
        rt.record_review(task_id, "bob", "needs_fix")


def test_unknown_reviewer_and_verdict_rejected():
    rt, task_id = _runtime(requires_review=True)
    with pytest.raises(TeamStateError):
        rt.record_review(task_id, "", "approved")
    with pytest.raises(TeamStateError):
        rt.record_review(task_id, "bob", "skipped")


def test_review_state_validation_at_construction():
    with pytest.raises(TeamStateError):
        TeamTask(title="x", review_state="bogus")


def test_non_review_task_accepts_review_records():
    rt, task_id = _runtime()
    rt.claim_task(task_id, "alice")
    rt.submit_for_review(task_id)
    rt.record_review(task_id, "bob", "approved")
    assert rt.task(task_id).review_state == "approved"
    # but done is not gated for flat tasks
    rt.transition_task(task_id, "in_progress")
    rt.transition_task(task_id, "done")
