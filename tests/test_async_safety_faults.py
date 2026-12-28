import pytest

from fusion_harness.tool_admit import ToolAdmitError, ToolAdmitFence

# Async-safety fault-injection suite (vHarness 2612.20556 G2 mapping).
# G2 Mediated Tool Execution: an L2 approval must be redeemable exactly once
# and only for the exact argument bytes that were approved. Before this
# suite, content_sha256 was recorded but nothing consumed it at execution
# time — a hook-rewritten or mutated tool_input could run under an approval
# minted for different bytes (TOCTOU / ActionCap gap).


def _fence_with_approval():
    fence = ToolAdmitFence()
    req = fence.create_approval(
        "shell_exec",
        {"cmd": "rm build.tmp"},
        agent_id="a1",
        session_id="s1",
        trace_id="t1",
    )
    return fence, req


def test_consume_approval_redeems_once_for_matching_bytes():
    fence, req = _fence_with_approval()
    fence.resolve_approval(req.approval_id, True, expected_version=0)
    consumed = fence.consume_approval(req.approval_id, {"cmd": "rm build.tmp"}, expected_version=1)
    assert consumed.approval_id == req.approval_id
    assert consumed.status == "consumed"


def test_consume_approval_rejects_mutated_input():
    fence, req = _fence_with_approval()
    fence.resolve_approval(req.approval_id, True, expected_version=0)
    with pytest.raises(ToolAdmitError, match="argument bytes"):
        fence.consume_approval(req.approval_id, {"cmd": "rm -rf /"}, expected_version=1)


def test_consume_approval_is_single_use():
    fence, req = _fence_with_approval()
    fence.resolve_approval(req.approval_id, True, expected_version=0)
    fence.consume_approval(req.approval_id, {"cmd": "rm build.tmp"}, expected_version=1)
    with pytest.raises(ToolAdmitError, match="not redeemable"):
        fence.consume_approval(req.approval_id, {"cmd": "rm build.tmp"}, expected_version=1)


def test_consume_approval_rejects_unapproved():
    fence, req = _fence_with_approval()
    with pytest.raises(ToolAdmitError, match="not redeemable"):
        fence.consume_approval(req.approval_id, {"cmd": "rm build.tmp"}, expected_version=0)


def test_consume_approval_rejects_denied():
    fence, req = _fence_with_approval()
    fence.resolve_approval(req.approval_id, False, expected_version=0)
    with pytest.raises(ToolAdmitError, match="not redeemable"):
        fence.consume_approval(req.approval_id, {"cmd": "rm build.tmp"}, expected_version=1)


def test_consume_approval_rejects_cas_conflict():
    fence, req = _fence_with_approval()
    fence.resolve_approval(req.approval_id, True, expected_version=0)
    with pytest.raises(ToolAdmitError, match="CAS conflict"):
        fence.consume_approval(req.approval_id, {"cmd": "rm build.tmp"}, expected_version=0)


def test_consume_approval_rejects_unknown_id():
    fence = ToolAdmitFence()
    with pytest.raises(ToolAdmitError, match="unknown approval_id"):
        fence.consume_approval("nope", {"cmd": "x"}, expected_version=0)


def test_consumed_approval_shows_in_audit():
    fence, req = _fence_with_approval()
    fence.resolve_approval(req.approval_id, True, expected_version=0)
    fence.consume_approval(req.approval_id, {"cmd": "rm build.tmp"}, expected_version=1)
    entries = fence.query_audit(trace_id="t1")
    assert any(e.reason.startswith("redemption:") for e in entries)
