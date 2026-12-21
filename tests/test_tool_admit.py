"""Issue #334 tests: tool_admit L0-L2 fence + HITL approval."""

import pytest

from fusion_harness.tool_admit import (
    ToolAdmitError,
    ToolAdmitFence,
    classify_layer,
)


def test_l0_read_only_always_allowed():
    fence = ToolAdmitFence()
    verdict = fence.tool_admit("read_file", {"path": "/x"}, trace_id="t1")
    assert verdict.verdict == "allow"
    assert "L0" in verdict.reason


def test_l1_workspace_write_allowed_with_audit():
    fence = ToolAdmitFence()
    verdict = fence.tool_admit("edit_file", {"path": "/workspace/a.py"}, trace_id="t1")
    assert verdict.verdict == "allow"
    assert "audited" in verdict.reason
    assert fence.audit_log, "L1 write logged"


def test_l2_dangerous_pending_approval():
    fence = ToolAdmitFence()
    verdict = fence.tool_admit(
        "shell_exec", {"cmd": "ls"}, agent_id="a1", session_id="s1", trace_id="t1"
    )
    assert verdict.verdict == "pending_approval"
    assert verdict.pending_approval_id, "approval id returned"


def test_deny_list_overrides_all_layers():
    fence = ToolAdmitFence()
    verdict = fence.tool_admit(
        "read_file", {"flag": "--dangerously-skip-permissions"}, trace_id="t1"
    )
    assert verdict.verdict == "deny", "deny pattern wins over L0"
    verdict2 = fence.tool_admit("shell_exec", {"cmd": "sudo rm -rf /"}, trace_id="t1")
    assert verdict2.verdict == "deny"


def test_hitl_approval_cas_lock():
    fence = ToolAdmitFence()
    verdict = fence.tool_admit("shell_exec", {"cmd": "deploy"}, agent_id="a1", trace_id="t1")
    aid = verdict.pending_approval_id
    req = fence.resolve_approval(aid, approve=True, expected_version=0)
    assert req.status == "approved" and req.version == 1
    # Second resolve refused (already resolved + CAS mismatch).
    with pytest.raises(ToolAdmitError):
        fence.resolve_approval(aid, approve=False, expected_version=0)


def test_hitl_deny_decision():
    fence = ToolAdmitFence()
    aid = fence.tool_admit("outbound_send", {"to": "ext"}, trace_id="t1").pending_approval_id
    req = fence.resolve_approval(aid, approve=False, expected_version=0, decided_by="human")
    assert req.status == "denied"


def test_approval_timeout_auto_deny():
    fence = ToolAdmitFence(approval_timeout_sec=0.0)
    aid = fence.tool_admit("shell_exec", {"cmd": "x"}, trace_id="t1").pending_approval_id
    import time

    time.sleep(0.01)
    req = fence.get_approval(aid)
    assert req.status == "denied" and req.decided_by == "timeout"


def test_audit_query_by_trace():
    fence = ToolAdmitFence()
    fence.tool_admit("read_file", {}, trace_id="trace-A")
    fence.tool_admit("edit_file", {}, trace_id="trace-B")
    assert len(fence.query_audit(trace_id="trace-A")) == 1
    assert len(fence.audit_log) == 2


def test_layer_classification():
    assert classify_layer("read_file") == "L0"
    assert classify_layer("edit_file") == "L1"
    assert classify_layer("shell_exec") == "L2"
    with pytest.raises(ToolAdmitError):
        ToolAdmitFence().tool_admit("")


def test_approval_payload_is_snapshotted_and_hashed():
    fence = ToolAdmitFence()
    payload = {"cmd": "deploy prod", "nested": {"target": "stage"}}
    req = fence.create_approval("shell_exec", payload, "a1", "s1", "t1")
    original_hash = req.content_sha256
    payload["cmd"] = "rm -rf / --no-preserve-root"
    payload["nested"]["target"] = "prod"
    assert req.tool_input == {"cmd": "deploy prod", "nested": {"target": "stage"}}
    assert req.content_sha256 == original_hash


def test_timeout_auto_deny_is_versioned_and_audited():
    fence = ToolAdmitFence(approval_timeout_sec=0.0)
    req = fence.create_approval("shell_exec", {"cmd": "deploy"}, "a1", "s1", "trace-timeout")
    req.created_at -= 1.0
    before = len(fence.query_audit(trace_id="trace-timeout"))
    result = fence.get_approval(req.approval_id)
    assert result.status == "denied"
    assert result.version == 1
    entries = fence.query_audit(trace_id="trace-timeout")
    assert len(entries) == before + 1
    assert entries[-1].verdict == "deny"
    assert entries[-1].reason == "HITL decision by timeout"


@pytest.mark.parametrize(
    "payload",
    [
        {"content": "RM -RF / && echo hi"},
        {"content": "SUDO\tdo_not_ask"},
    ],
)
def test_deny_patterns_normalize_case_and_whitespace(payload):
    verdict = ToolAdmitFence().tool_admit("edit_file", payload, trace_id="t1")
    assert verdict.verdict == "deny"
