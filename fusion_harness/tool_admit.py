"""tool_admit RPC — L0-L2 tool permission fence (issue #334).

fusion-console v1.6 §5.3: console launches a claude subprocess with a
managed PreToolUse Hook pointing at harness; the hook calls tool_admit
per invocation and harness returns allow/deny/pending_approval.

Fence layers:
- L0 read-only (file read, search, list): always allow.
- L1 write within workspace: allow with audit log.
- L2 dangerous: pending_approval — block until a human approves via the
  console UI (HITL §6.4), CAS-locked decision, timeout auto-denies.
- Deny list: explicit patterns (--dangerously-skip-permissions etc.)
  always deny regardless of layer.

Audit: every call is recorded with trace_id; queryable via usage.query
(#335). Pure stdlib, deterministic.
"""

import copy
import hashlib
import json
import logging
import re
import time
import uuid
from dataclasses import dataclass
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)

L0_READ_ONLY_TOOLS = (
    "read_file",
    "read_artifact",
    "kb_search",
    "grep",
    "glob",
    "list_dir",
    "search",
    "ls",
)
L2_DANGEROUS_TOOLS = (
    "run_agent",
    "outbound_send",
    "shell_exec",
    "bash",
    "delete_file",
    "rm",
    "drop_table",
    "cloud_escalation",
)
DENY_PATTERNS = (
    "--dangerously-skip-permissions",
    "rm -rf /",
    "sudo ",
    ":(){:|:&};:",
)

VERDICT_ALLOW = "allow"
VERDICT_DENY = "deny"
VERDICT_PENDING = "pending_approval"

DEFAULT_APPROVAL_TIMEOUT_SEC = 300.0


class ToolAdmitError(Exception):
    pass


@dataclass
class ApprovalRequest:
    approval_id: str
    tool_name: str
    tool_input: Dict[str, Any]
    agent_id: str
    session_id: str
    trace_id: str
    created_at: float
    content_sha256: str = ""
    status: str = "pending"
    version: int = 0
    decided_at: float = 0.0
    decided_by: str = ""


@dataclass
class ToolAdmitVerdict:
    verdict: str
    reason: str = ""
    pending_approval_id: str = ""

    def to_dict(self) -> Dict[str, Any]:
        out = {"verdict": self.verdict}
        if self.pending_approval_id:
            out["pending_approval_id"] = self.pending_approval_id
        if self.reason:
            out["reason"] = self.reason
        return out


@dataclass
class AuditEntry:
    tool_name: str
    verdict: str
    agent_id: str
    session_id: str
    trace_id: str
    timestamp: float
    reason: str = ""


def classify_layer(tool_name: str) -> str:
    if tool_name in L0_READ_ONLY_TOOLS:
        return "L0"
    if tool_name in L2_DANGEROUS_TOOLS:
        return "L2"
    return "L1"


def _normalize_text(value: str) -> str:
    return re.sub(r"\s+", " ", value).strip().lower()


def _deny_listed(tool_name: str, tool_input: Dict[str, Any]) -> str:
    raw = tool_name + " " + " ".join(str(v) for v in tool_input.values())
    haystack = _normalize_text(raw)
    for pattern in DENY_PATTERNS:
        if _normalize_text(pattern) in haystack:
            return pattern
    return ""


def _content_sha256(tool_input: Dict[str, Any]) -> str:
    canonical = json.dumps(tool_input, sort_keys=True, default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


class ToolAdmitFence:
    """Deterministic tool_admit RPC handler + HITL approval store."""

    def __init__(self, approval_timeout_sec: float = DEFAULT_APPROVAL_TIMEOUT_SEC) -> None:
        self.approval_timeout_sec = approval_timeout_sec
        self._approvals: Dict[str, ApprovalRequest] = {}
        self.audit_log: List[AuditEntry] = []

    def _audit(
        self,
        tool_name: str,
        verdict: str,
        agent_id: str,
        session_id: str,
        trace_id: str,
        reason: str = "",
    ) -> None:
        self.audit_log.append(
            AuditEntry(tool_name, verdict, agent_id, session_id, trace_id, time.time(), reason)
        )

    def tool_admit(
        self,
        tool_name: str,
        tool_input: Optional[Dict[str, Any]] = None,
        agent_id: str = "",
        session_id: str = "",
        trace_id: str = "",
    ) -> ToolAdmitVerdict:
        if not tool_name:
            raise ToolAdmitError("tool_name is required")
        tool_input = tool_input or {}
        denied = _deny_listed(tool_name, tool_input)
        if denied:
            self._audit(
                tool_name, VERDICT_DENY, agent_id, session_id, trace_id, "deny list: %s" % denied
            )
            logger.warning("tool_admit deny %s (deny list: %s)", tool_name, denied)
            return ToolAdmitVerdict(VERDICT_DENY, "explicit deny pattern: %s" % denied)
        layer = classify_layer(tool_name)
        if layer == "L0":
            self._audit(tool_name, VERDICT_ALLOW, agent_id, session_id, trace_id, "L0 read-only")
            return ToolAdmitVerdict(VERDICT_ALLOW, "L0 read-only")
        if layer == "L1":
            self._audit(
                tool_name,
                VERDICT_ALLOW,
                agent_id,
                session_id,
                trace_id,
                "L1 workspace write (audited)",
            )
            return ToolAdmitVerdict(VERDICT_ALLOW, "L1 write within workspace (audited)")
        approval = self.create_approval(tool_name, tool_input, agent_id, session_id, trace_id)
        self._audit(tool_name, VERDICT_PENDING, agent_id, session_id, trace_id, "L2 dangerous")
        return ToolAdmitVerdict(
            VERDICT_PENDING, "L2 dangerous — awaiting human approval", approval.approval_id
        )

    def create_approval(
        self,
        tool_name: str,
        tool_input: Dict[str, Any],
        agent_id: str,
        session_id: str,
        trace_id: str,
    ) -> ApprovalRequest:
        snapshot = copy.deepcopy(tool_input)
        req = ApprovalRequest(
            approval_id=uuid.uuid4().hex[:16],
            tool_name=tool_name,
            tool_input=snapshot,
            agent_id=agent_id,
            session_id=session_id,
            trace_id=trace_id,
            created_at=time.time(),
            content_sha256=_content_sha256(snapshot),
        )
        logger.info(
            "tool_admit: approval %s created for %s (sha256=%s)",
            req.approval_id,
            tool_name,
            req.content_sha256[:12],
        )
        self._approvals[req.approval_id] = req
        return req

    def get_approval(self, approval_id: str) -> Optional[ApprovalRequest]:
        req = self._approvals.get(approval_id)
        if req is None:
            return None
        if req.status == "pending" and (time.time() - req.created_at) > self.approval_timeout_sec:
            req.status = "denied"
            req.version += 1
            req.decided_by = "timeout"
            req.decided_at = time.time()
            self._audit(
                req.tool_name,
                VERDICT_DENY,
                req.agent_id,
                req.session_id,
                req.trace_id,
                "HITL decision by timeout",
            )
            logger.info("approval %s auto-denied after timeout", approval_id)
        return req

    def resolve_approval(
        self,
        approval_id: str,
        approve: bool,
        expected_version: int,
        decided_by: str = "console-ui",
    ) -> ApprovalRequest:
        """CAS-locked decision: expected_version must match, else the
        resolution is refused (a second decider can't overwrite)."""
        req = self._approvals.get(approval_id)
        if req is None:
            raise ToolAdmitError("unknown approval_id %r" % approval_id)
        if req.version != expected_version:
            raise ToolAdmitError(
                "CAS conflict: expected_version %d != current %d" % (expected_version, req.version)
            )
        if req.status != "pending":
            raise ToolAdmitError("approval %s already resolved: %s" % (approval_id, req.status))
        req.status = "approved" if approve else "denied"
        req.version += 1
        req.decided_at = time.time()
        req.decided_by = decided_by
        self._audit(
            req.tool_name,
            VERDICT_ALLOW if approve else VERDICT_DENY,
            req.agent_id,
            req.session_id,
            req.trace_id,
            "HITL decision by %s" % decided_by,
        )
        return req

    def consume_approval(
        self,
        approval_id: str,
        tool_input: Dict[str, Any],
        expected_version: int,
    ) -> ApprovalRequest:
        """Single-use redemption binding execution to the approved bytes.

        G2 mediated-execution (vHarness 2612.20556) mapping: an approved
        approval is redeemable exactly once, only for the exact argument
        bytes that were approved (content_sha256 match), and only by a
        caller that saw the post-decision version (CAS). The executor must
        call this immediately before OS dispatch; a mutated or replayed
        invocation raises instead of executing."""
        req = self._approvals.get(approval_id)
        if req is None:
            raise ToolAdmitError("unknown approval_id %r" % approval_id)
        if req.status != "approved":
            raise ToolAdmitError(
                "approval %s not redeemable: status=%s" % (approval_id, req.status)
            )
        if req.version != expected_version:
            raise ToolAdmitError(
                "CAS conflict: expected_version %d != current %d" % (expected_version, req.version)
            )
        input_sha = _content_sha256(copy.deepcopy(tool_input))
        if input_sha != req.content_sha256:
            self._audit(
                req.tool_name,
                VERDICT_DENY,
                req.agent_id,
                req.session_id,
                req.trace_id,
                "redemption: argument bytes differ from approved content",
            )
            logger.warning(
                "approval %s redemption refused: argument bytes differ (approved=%s got=%s)",
                approval_id,
                req.content_sha256[:12],
                input_sha[:12],
            )
            raise ToolAdmitError(
                "approval %s: argument bytes differ from approved content" % approval_id
            )
        req.status = "consumed"
        req.version += 1
        req.decided_at = time.time()
        req.decided_by = "executor"
        self._audit(
            req.tool_name,
            VERDICT_ALLOW,
            req.agent_id,
            req.session_id,
            req.trace_id,
            "redemption: single-use consumption by executor",
        )
        logger.info("approval %s consumed (single-use redemption)", approval_id)
        return req

    def query_audit(self, trace_id: str = "", session_id: str = "") -> List[AuditEntry]:
        out = self.audit_log
        if trace_id:
            out = [e for e in out if e.trace_id == trace_id]
        if session_id:
            out = [e for e in out if e.session_id == session_id]
        return out
