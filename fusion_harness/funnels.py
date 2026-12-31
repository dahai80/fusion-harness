# Canonical kernel module lives here; agent_runtime imports via shim (#357).
"""N0 harness funnels — structural control points for tool/LLM/lifecycle.

Three architecture funnels (PRD 1016):
- LifecycleBus: append-only session event source (DSH-informed). All state
  changes flow through it; replayable; three event domains (session/agent/
  capability).
- ToolFunnel: THE single tool admission path — lifecycle -> hooks ->
  permission (deny-first) -> budget -> execute. Node code has no bypass
  route: they call funnel.run_tool or funnel.admit; the scattered
  safety_gateway.evaluate_action call sites in the node executors are
  collapsed into this chain.
- LLMFunnel: single LLM admission path — lifecycle -> hooks -> compaction ->
  metering.

Fail-closed: a failing security-gate hook or permission check blocks.
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
import uuid
from collections import deque
from dataclasses import dataclass, field
from enum import Enum
from typing import Any

from fusion_harness.destructive_gate import ApprovalGate
from fusion_harness.untrusted import scan_untrusted
from fusion_harness.permissions import (
    PermissionDecision,
    PermissionEngine,
    score_tool_risk,
)
from fusion_harness.sandbox import ExecutionTier, SandboxPolicy
from fusion_harness.stream_guard import LoopDetector
from fusion_harness.work_context import TASK_IDENTITY_SCHEMA, WorkContext, context_fields

logger = logging.getLogger(__name__)


_PERMISSIONS_OFF_VALUES = ("0", "false", "no", "off", "disabled")


def _permissions_disabled_var() -> str | None:
    # Issue #1: enforcement is fail-closed by default. Opt-out (headless/CI
    # deployments) must be explicit — and loud, never silent.
    for var in ("FUSION_FUNNEL_PERMISSIONS", "FUSION_FUNNEL_REQUIRE_PERMISSIONS"):
        val = os.environ.get(var, "").strip().lower()
        if val in _PERMISSIONS_OFF_VALUES:
            return var
    return None


class EventDomain(str, Enum):
    SESSION = "session"
    AGENT = "agent"
    CAPABILITY = "capability"


@dataclass
class LifecycleEvent:
    seq: int
    ts: float
    domain: str
    event: str = ""
    payload: dict = field(default_factory=dict)
    session_id: str = ""

    def to_dict(self) -> dict:
        return {
            "seq": self.seq,
            "ts": self.ts,
            "domain": self.domain if isinstance(self.domain, str) else self.domain.value,
            "event": self.event,
            "payload": self.payload,
            "session_id": self.session_id,
        }


class LifecycleBus:
    """Append-only lifecycle event source (three domains, replayable).

    In-memory bounded ring per session plus optional JSONL persistence.
    Subscribers get called synchronously on emit (hook consumption point);
    subscriber failures never break the emit (logged, fail-open for notify
    only — security gates are enforced by ToolFunnel, not here).
    """

    def __init__(self, maxlen: int = 10000, jsonl_dir: str | None = None):
        self._lock = threading.Lock()
        self._seq = 0
        self._events: dict[str, deque] = {}
        self._maxlen = maxlen
        self._jsonl_dir = jsonl_dir
        self._subscribers: list = []

    def subscribe(self, fn) -> None:
        self._subscribers.append(fn)

    def unsubscribe(self, fn) -> None:
        try:
            self._subscribers.remove(fn)
        except ValueError:
            pass

    def emit(
        self,
        domain: EventDomain | str,
        event: str,
        payload: dict | None = None,
        session_id: str = "",
    ) -> LifecycleEvent:
        with self._lock:
            self._seq += 1
            ev = LifecycleEvent(
                seq=self._seq,
                ts=time.time(),
                domain=domain.value if isinstance(domain, EventDomain) else str(domain),
                event=event,
                payload=payload or {},
                session_id=session_id,
            )
            dq = self._events.setdefault(ev.session_id, deque(maxlen=self._maxlen))
            dq.append(ev)
        if self._jsonl_dir:
            self._append_jsonl(ev)
        for fn in list(self._subscribers):
            try:
                fn(ev)
            except Exception as e:
                logger.warning("lifecycle subscriber error: %s", e)
        return ev

    def replay(
        self, session_id: str | None = None, domain: str | None = None, limit: int = 0
    ) -> list[LifecycleEvent]:
        with self._lock:
            if session_id:
                events = list(self._events.get(session_id, deque()))
            else:
                events = [e for dq in self._events.values() for e in dq]
        if domain:
            events = [e for e in events if e.domain == domain]
        if limit:
            events = events[-limit:]
        return events

    def session_count(self, session_id: str) -> int:
        with self._lock:
            return len(self._events.get(session_id, ()))

    def _append_jsonl(self, ev: LifecycleEvent) -> None:
        try:
            from pathlib import Path

            d = Path(self._jsonl_dir)
            d.mkdir(parents=True, exist_ok=True)
            name = ev.session_id or "global"
            path = d / f"{name}.jsonl"
            with open(path, "a", encoding="utf-8") as f:
                f.write(json.dumps(ev.to_dict(), ensure_ascii=False) + "\n")
        except (OSError, TypeError, ValueError) as e:
            logger.warning("lifecycle jsonl append failed: %s", e)


@dataclass
class FunnelOutcome:
    """Result of the tool admission chain (decision log preserved)."""

    allowed: bool
    blocked_by: str = ""
    reason: str = ""
    args: dict = field(default_factory=dict)
    needs_approval: bool = False
    safety_result: Any = None
    decision_log: list = field(default_factory=list)
    # #9: engine-level confirmation decision (tier/risk/confirmation), so
    # consumers don't re-derive a local policy layer. None = no policy wired.
    confirmation: dict | None = None

    def to_dict(self) -> dict:
        return {
            "allowed": self.allowed,
            "blocked_by": self.blocked_by,
            "reason": self.reason,
            "needs_approval": self.needs_approval,
            "decision_log": self.decision_log,
            "confirmation": self.confirmation,
        }


class ToolFunnel:
    """Single tool admission + execution path.

    Chain (order IS the contract, deny-first at permission stage):
        lifecycle(tool_before) -> hooks(PRE_TOOL_USE) -> permission(deny-first)
        -> [needs_approval -> runtime handles future] -> budget -> execute
        -> lifecycle(tool_after) -> hooks(POST_TOOL_USE)
    """

    def __init__(
        self,
        hooks=None,
        permissions: PermissionEngine | None = None,
        lifecycle_bus: LifecycleBus | None = None,
        budget_ref=None,
        audit_logger=None,
        readonly_tools=None,
        safety_gateway=None,
        sandbox_policy: SandboxPolicy | None = None,
        security_intel=None,
        approval_gate=None,
        provenance_tracker=None,
    ):
        self.hooks = hooks
        self.permissions = permissions
        self.lifecycle = lifecycle_bus or LifecycleBus()
        self.budget_ref = budget_ref
        self.audit_logger = audit_logger
        # readonly_tools may be a set (static) or a zero-arg callable returning
        # a set (dynamic — registry can gain tools after funnel construction).
        self.readonly_tools = readonly_tools or set()
        self.safety_gateway = safety_gateway
        self.sandbox_policy = sandbox_policy
        # Optional fusion-security intel client (issue #24): advisory hints,
        # graceful no-op offline, decisions pushed back to the audit stream.
        self.security_intel = security_intel
        # Optional host-owned destructive-call approval gate (issue #73):
        # destructive calls never execute without a host approval grant,
        # no matter what the tool server confirmed.
        self.approval_gate = approval_gate
        # Optional provenance tracker (issue #97): CaMeL-style taint tags
        # on tool results. Opt-in — unwired means zero behavior change.
        # Consulted AFTER the permission engine: it can only narrow.
        self.provenance_tracker = provenance_tracker
        # Optional loop detector (issue #95): repetition over tool-call
        # args is a budget leak — observed once the call is admitted.
        self.loop_detector = None
        # Issue #147 (S3): escalation invariant state. Set when a tool
        # result contains injection patterns; destructive calls made after
        # this flag is set need approval — including bypass mode.
        self.untrusted_seen = False
        self._executions = 0

    def set_budget_ref(self, budget_ref) -> None:
        self.budget_ref = budget_ref

    async def admit(
        self,
        ctx=None,
        tool_name: str = "",
        args: dict | None = None,
        category: str = "tool_call",
        node_label: str = "",
        content_repr: str = "",
        can_confirm: bool = True,
    ) -> FunnelOutcome:
        """Run the admission chain. Does NOT execute the tool."""
        args = args or {}
        log: list = []

        def _mark(stage: str, verdict: str, reason: str = "") -> None:
            log.append({"stage": stage, "verdict": verdict, "reason": reason})

        self._emit(
            "capability", "tool_before", {"tool": tool_name, "args": args, "node": node_label}, ctx
        )

        # Stage 1: hooks (PRE_TOOL_USE) — rewrite or block.
        hook_out = None
        if self.hooks is not None:
            try:
                hook_out = await self.hooks.fire(
                    "PRE_TOOL_USE", {"tool_name": tool_name, "args": args}, tool_name=tool_name
                )
            except Exception as e:
                logger.warning("funnel hook fire error tool=%s err=%s", tool_name, e)
                hook_out = None
            if hook_out is not None:
                if getattr(hook_out, "decision", "approve") == "block":
                    _mark("hook", "deny", getattr(hook_out, "reason", "") or "pre_tool_use block")
                    return self._deny(ctx, tool_name, args, "hook", log, hook_out.reason)
                if getattr(hook_out, "updated_input", ""):
                    try:
                        args = (
                            json.loads(hook_out.updated_input)
                            if isinstance(hook_out.updated_input, str)
                            else dict(hook_out.updated_input)
                        )
                        _mark("hook", "rewrite", "updated_input applied")
                    except (TypeError, ValueError):
                        _mark("hook", "passthrough", "updated_input not JSON args, ignored")

        # Stage 2: permission engine (deny-first). plan_mode gate lives in the
        # engine's plan gate (ctx.plan_mode + not readonly -> deny).
        readonly = self._readonly_names()
        perm_decision: PermissionDecision | None = None
        disabled_var = _permissions_disabled_var()
        if disabled_var is not None:
            # Issue #1: explicit opt-out only — and every skipped call logs a
            # prominent warning so no deployment is silently unarmed.
            logger.warning(
                "permission enforcement DISABLED via %s — headless deployment? tool=%s",
                disabled_var,
                tool_name,
            )
            _mark("permission", "skip", f"enforcement disabled via {disabled_var}")
        elif self.permissions is None:
            # Issue #1: an absent engine is a wiring bug, never a silent
            # allow. Fail-closed by default (N8 #391 precedent).
            _mark("permission", "deny", "permission engine absent (fail-closed)")
            logger.error(
                "tool funnel has no permission engine tool=%s fail_closed=true",
                tool_name,
            )
            return self._deny(
                ctx,
                tool_name,
                args,
                "permission",
                log,
                "permission engine absent (fail-closed)",
            )
        else:
            try:
                perm_decision = self.permissions.evaluate(
                    tool_name,
                    args,
                    ctx=ctx,
                    readonly_hint=tool_name in readonly,
                    can_confirm=can_confirm,
                )
            except Exception as e:
                logger.warning("permission evaluate error tool=%s err=%s", tool_name, e)
                perm_decision = PermissionDecision(
                    decision="ask", rule_source="error_fallback", reason=f"permission error: {e}"
                )
            # #9: carry the engine's confirmation decision on every outcome.
            conf = None
            if getattr(perm_decision, "tier", ""):
                conf = {
                    "tier": perm_decision.tier,
                    "risk": perm_decision.risk,
                    "confirmation": perm_decision.confirmation,
                }
            if perm_decision.decision == "deny":
                _mark("permission", "deny", perm_decision.reason)
                denied = self._deny(ctx, tool_name, args, "permission", log, perm_decision.reason)
                denied.confirmation = conf
                return denied
            _mark("permission", perm_decision.decision, perm_decision.reason)
            if perm_decision.decision == "ask":
                return FunnelOutcome(
                    allowed=False,
                    blocked_by="permission",
                    reason=perm_decision.reason,
                    args=args,
                    needs_approval=True,
                    decision_log=log,
                    confirmation=conf,
                )

        # Stage 2b: SafetyGateway evaluation (legacy backend evaluator — the
        # funnel is the only entry; the gateway remains the approval-queue
        # implementation, R1 归一 = entry unification). Block -> deny;
        # requires_approval -> outcome carries the safety_result so the
        # runtime approval flow (futures/timeout/disposition) stays intact.
        if self.safety_gateway is not None:
            try:
                safety_result = self.safety_gateway.evaluate_action(
                    category=category,
                    content=content_repr or f"{tool_name}({args})",
                    context=f"tool={tool_name} node={node_label} path=funnel",
                )
            except Exception as e:
                logger.warning("safety evaluate error tool=%s err=%s", tool_name, e)
                safety_result = None
            if safety_result is not None:
                if safety_result.action.value == "block" and not safety_result.requires_approval:
                    _mark("safety", "deny", safety_result.reason)
                    return self._deny(ctx, tool_name, args, "safety", log, safety_result.reason)
                if safety_result.requires_approval:
                    _mark("safety", "ask", safety_result.reason)
                    return FunnelOutcome(
                        allowed=False,
                        blocked_by="safety",
                        reason=safety_result.reason,
                        args=args,
                        needs_approval=True,
                        decision_log=log,
                        safety_result=safety_result,
                    )

        # Stage 2c-esc (issue #147, S3): escalation invariant. A destructive
        # call issued AFTER untrusted content entered the session is forced
        # through an approval gate regardless of permission mode — including
        # bypass. No gate wired -> deny with a typed reason; the invariant
        # never widens a deny, only adds one.
        if self.untrusted_seen and self.approval_gate is None:
            destructive, destructive_reason = ApprovalGate.classify(tool_name, args)
            if destructive:
                reason = (
                    "escalation invariant: destructive call (%s) after untrusted "
                    "content requires approval but no approval gate is wired"
                    % (destructive_reason or "policy table")
                )
                _mark("escalation", "deny", reason)
                logger.warning(
                    "escalation invariant denied tool=%s mode_context=untrusted_seen",
                    tool_name,
                )
                self._emit(
                    "capability",
                    "escalation_invariant",
                    {"tool": tool_name, "reason": reason},
                    ctx,
                )
                return self._deny(ctx, tool_name, args, "escalation", log, reason)

        # Stage 2c: host-owned destructive approval (issue #73). A tool-
        # server-side confirmation never substitutes: destructive calls
        # execute only with a grant minted by the host approval gate.
        if self.approval_gate is not None:
            destructive, destructive_reason = ApprovalGate.classify(tool_name, args)
            if destructive:
                call_id = str(args.get("call_id") or "")
                if not call_id or not self.approval_gate.has_grant(call_id):
                    reason = "destructive call requires host approval (%s)" % (
                        destructive_reason or "policy table"
                    )
                    _mark("approval", "deny", reason)
                    logger.warning(
                        "destructive call blocked pending host approval tool=%s call_id=%s",
                        tool_name,
                        call_id,
                    )
                    return self._deny(ctx, tool_name, args, "approval", log, reason)
                _mark("approval", "allow", "host grant present")

        # Stage 2d: provenance policy (issue #97) — narrow-only, runs after
        # the permission engine so it can deny/ask but never widen a deny.
        if self.provenance_tracker is not None:
            try:
                verdict, prov_reason, _ = self.provenance_tracker.check_outbound(tool_name, args)
            except Exception as e:
                logger.warning("provenance check error tool=%s err=%s", tool_name, e)
                verdict, prov_reason = "allow", ""
            if verdict == "deny":
                _mark("provenance", "deny", prov_reason)
                return self._deny(ctx, tool_name, args, "provenance", log, prov_reason)
            if verdict == "ask":
                _mark("provenance", "ask", prov_reason)
                return FunnelOutcome(
                    allowed=False,
                    blocked_by="provenance",
                    reason=prov_reason,
                    args=args,
                    needs_approval=True,
                    decision_log=log,
                )

        # Issue #95: admitted-call args repetition — observed before the
        # budget stage counts the spend.
        if self.loop_detector is not None:
            loop_event = self.loop_detector.observe("tool_args", {"tool": tool_name, "args": args})
            if loop_event is not None:
                self._emit("agent", "tool_loop_detected", dict(loop_event), ctx)

        # Stage 3: token budget.
        budget = None
        if self.budget_ref is not None:
            budget = self.budget_ref
        if budget is not None and _budget_exceeded(budget, getattr(ctx, "graph_id", "") or ""):
            _mark("budget", "deny", "token budget exceeded")
            return self._deny(ctx, tool_name, args, "budget", log, "token budget exceeded")

        _mark("admit", "allow", "all gates passed")
        out = FunnelOutcome(allowed=True, args=args, decision_log=log)
        if perm_decision is not None and getattr(perm_decision, "tier", ""):
            out.confirmation = {
                "tier": perm_decision.tier,
                "risk": perm_decision.risk,
                "confirmation": perm_decision.confirmation,
            }
        if perm_decision is not None:
            out.decision_log.append(
                {
                    "stage": "permission",
                    "verdict": "allow",
                    "rule_source": perm_decision.rule_source,
                }
            )
        return out

    def _readonly_names(self) -> set:
        # Support both static sets and a callable provider (registry may gain
        # tools after funnel construction — dynamic/plugin tools).
        ro = self.readonly_tools
        if callable(ro):
            try:
                return ro() or set()
            except Exception as e:
                logger.warning("readonly_tools provider failed: %s", e)
                return set()
        return ro or set()

    def _deny(
        self, ctx, tool_name: str, args: dict, gate: str, log: list, reason: str
    ) -> FunnelOutcome:
        out = FunnelOutcome(
            allowed=False, blocked_by=gate, reason=reason, args=args, decision_log=log
        )
        self._emit(
            "capability",
            "tool_deny",
            {"tool": tool_name, "gate": gate, "reason": reason, "args": args},
            ctx,
        )
        if self.audit_logger is not None:
            try:
                self.audit_logger.log(
                    actor="runtime",
                    action=f"funnel.deny.{gate}",
                    resource=tool_name,
                    details={"reason": reason, "args": args},
                )
            except Exception as e:
                logger.warning("funnel audit log failed: %s", e)
        return out

    def _emit(self, domain, event: str, payload: dict, ctx) -> None:
        # Issue #264: work-item context rides every lifecycle event when
        # bound to the call context; absence stays absent (no fabricated
        # keys — downstream unattributed bucket handles it).
        fields = context_fields(ctx)
        if fields:
            payload = {**fields, **payload}
        try:
            self.lifecycle.emit(
                domain, event, payload, session_id=getattr(ctx, "session_id", "") or ""
            )
        except Exception as e:
            logger.warning("lifecycle emit failed event=%s err=%s", event, e)

    async def run_tool(
        self, ctx, tool_name: str, args: dict, executor, node_label: str = ""
    ) -> tuple[str, bool]:
        """Admit then execute; returns (result_str, is_error).

        `executor` is a callable (tool, validated_args) -> awaitable str/ToolResult —
        supplied by the runtime so validation/config-merge stay where they are.
        """
        outcome = await self.admit(ctx=ctx, tool_name=tool_name, args=args, node_label=node_label)
        if outcome.needs_approval:
            return (
                f"Error: tool '{tool_name}' requires approval and no approval handler "
                f"is wired to this funnel; call from the runtime approval path",
                True,
            )
        if not outcome.allowed:
            blocked = f"Blocked by {outcome.blocked_by}: {outcome.reason or 'denied'}"
            logger.info(
                "funnel blocked tool=%s gate=%s reason=%s",
                tool_name,
                outcome.blocked_by,
                outcome.reason,
            )
            if self.security_intel is not None:
                await self.security_intel.push_decision(tool_name, "deny", reason=blocked)
            return blocked, True

        intel = None
        if self.security_intel is not None:
            intel = await self.security_intel.fetch_risk(tool_name, outcome.args)
            if intel is not None:
                self._emit(
                    "capability",
                    "security_intel",
                    {
                        "tool": tool_name,
                        "score": intel.score,
                        "risk_class": intel.risk_class,
                        "hints": intel.policy_hints,
                    },
                    ctx,
                )
                if self.security_intel.enforce_hints and "deny" in intel.policy_hints:
                    logger.warning(
                        "intel hint deny enforced tool=%s hints=%s", tool_name, intel.policy_hints
                    )
                    if self.security_intel is not None:
                        await self.security_intel.push_decision(
                            tool_name, "deny", reason="intel hint deny enforced"
                        )
                    return f"Error: tool '{tool_name}' denied by security intel hint", True

        try:
            tier_decision = None
            if self.sandbox_policy is not None:
                risk = score_tool_risk(tool_name, outcome.args)
                tier_decision = self.sandbox_policy.decide(tool_name, outcome.args, risk)
                if tier_decision.tier is ExecutionTier.BLOCKED:
                    logger.info(
                        "funnel sandbox-blocked tool=%s reason=%s",
                        tool_name,
                        tier_decision.reason,
                    )
                    return (
                        f"Error: sandbox policy blocked tool '{tool_name}': {tier_decision.reason}",
                        True,
                    )
            if tier_decision is not None and tier_decision.tier is ExecutionTier.SANDBOX:
                logger.info("funnel routes tool=%s via sandbox runner", tool_name)
                result = await self.sandbox_policy.runner.run_sandboxed(tool_name, outcome.args)
            else:
                result = await executor(outcome.args)
        except Exception as e:
            result = f"Error: {e}"
        result_str = str(result)
        result_success = getattr(result, "success", None)
        if type(result_success) is bool:
            is_error = not result_success
        else:
            is_error = result_str.startswith("Error:")
        self._executions += 1
        # Issue #147 (S2): tool results are untrusted-origin content by
        # definition — scan deterministically, flag exposure for the
        # escalation invariant, and label the lifecycle payload.
        matches = scan_untrusted(result_str)
        if matches:
            self.untrusted_seen = True
            logger.warning(
                "untrusted content in tool result tool=%s matches=%s", tool_name, matches
            )
        self._emit(
            "capability",
            "tool_result_scan",
            {
                "tool": tool_name,
                "origin": "tool_result",
                "untrusted": bool(matches),
                "matches": matches,
            },
            ctx,
        )
        # Issue #97: tag the result at birth (O(1) metadata sidecar) and
        # record bounded snippets for downstream taint propagation.
        if self.provenance_tracker is not None:
            try:
                prov = self.provenance_tracker.tag(
                    tool_name, outcome.args, call_id=str(outcome.args.get("call_id") or "")
                )
                self.provenance_tracker.observe_result(prov, result_str)
            except Exception as e:
                logger.warning("provenance tag failed tool=%s err=%s", tool_name, e)
        if self.security_intel is not None:
            await self.security_intel.push_decision(tool_name, "allow", reason=result_str[:200])
        # Issue #431: record what actually executed. A PRE_TOOL_USE hook may
        # have rewritten args (outcome.args); the executor ran the rewrite,
        # so POST_TOOL_USE / record_result must see the same args — not the
        # pre-rewrite original.
        await self.record_result(ctx, tool_name, outcome.args, result_str, is_error, node_label)
        return result_str, is_error

    async def record_result(
        self, ctx, tool_name: str, args: dict, result: str, is_error: bool, node_label: str = ""
    ) -> None:
        payload = {"tool_name": tool_name, "args": args, "result": result}
        if self.hooks is not None:
            try:
                await self.hooks.fire("POST_TOOL_USE", payload, tool_name=tool_name)
            except Exception as e:
                logger.warning("post hook error tool=%s err=%s", tool_name, e)
        self._emit(
            "capability",
            "tool_after",
            {
                "tool": tool_name,
                "node": node_label,
                "is_error": is_error,
                "origin": "tool_result",
                "result_preview": (result or "")[:200],
            },
            ctx,
        )


def _budget_exceeded(budget, graph_id: str = "") -> bool:
    try:
        return bool(budget.is_exceeded(graph_id))
    except TypeError:
        # Legacy/stub budgets only implement the zero-arg form.
        return bool(budget.is_exceeded())


def _budget_spent(budget) -> int:
    """Cumulative spend across both budget contracts (issue #378 F2):
    funnel-style spent() and kernel-contract spent_tokens attribute
    (sidecar.BudgetStub). Never raises."""
    if budget is None:
        return 0
    try:
        return int(budget.spent())
    except AttributeError:
        return int(getattr(budget, "spent_tokens", 0) or 0)
    except Exception as e:
        logger.warning("budget.spent() failed: %s", e)
        return 0


def _estimate_messages_tokens(messages: list) -> int:
    """Cheap deterministic raw-token estimate for per-call policy gates
    (issue #378 F2): ~4 chars per token, no model calls."""
    return sum(len(str(m.get("content", "") or "")) for m in messages) // 4


def billable_prompt_tokens(usage: dict | None) -> int:
    """Issue #863 item 2: budget-meter the UNCACHED prompt only. Cached
    prompt tokens ride the provider prefix cache (88% hit rate measured on
    a real 80-turn member run) and are billed at a fraction of full price;
    caps that count them at full value both overstate spend and stop runs
    early. Uses the same payload extraction as CacheTelemetry._extract:
    OpenAI-style prompt_tokens includes cached_tokens (subtract), while
    Anthropic-style input_tokens already excludes cache reads (nothing to
    subtract)."""
    total, cached = CacheTelemetry._extract(usage or {})
    return max(0, total - cached)


class CacheTelemetry:
    """KV-cache axis for funnel accounting (issue #76). Splits input tokens
    into cached vs uncached from provider usage payloads, tracks hit rate
    per run and in aggregate, and counts prompt-prefix breaks (append-only
    violations) with the first divergent message index — answering 'which
    segment broke the cache'. Zero provider API calls: usage payloads and
    request construction only."""

    _CACHED_KEYS = (
        "cache_read_input_tokens",
        "cache_read_tokens",
        "cached_tokens",
    )

    def __init__(self, max_break_events: int = 16) -> None:
        self.input_tokens = 0
        self.cached_input_tokens = 0
        self.prefix_steps = 0
        self.prefix_breaks = 0
        self.break_events = []
        self._max_break_events = max_break_events
        self._run_input = 0
        self._run_cached = 0
        self._run_steps = 0
        self._run_breaks = 0
        self._prev_prefix = None

    @staticmethod
    def _extract(usage: dict) -> tuple:
        """(total_input, cached) from a provider usage payload. Anthropic
        style: input_tokens excludes cache reads, so total = uncached +
        cached; cache_creation_input_tokens (issue #378 F5) is billed input
        at a premium rate and counts toward total. OpenAI style:
        prompt_tokens already includes cached_tokens, so total =
        prompt_tokens."""
        if not isinstance(usage, dict):
            return 0, 0
        cached = 0
        details = usage.get("prompt_tokens_details")
        if isinstance(details, dict):
            cached = int(details.get("cached_tokens", 0) or 0)
        if not cached:
            for key in CacheTelemetry._CACHED_KEYS:
                if usage.get(key):
                    cached = int(usage[key] or 0)
                    break
        uncached = int(usage.get("prompt_tokens", 0) or 0) or int(usage.get("input_tokens", 0) or 0)
        cache_creation = int(usage.get("cache_creation_input_tokens", 0) or 0)
        if cache_creation:
            uncached += cache_creation
        anthropic_style = any(
            k in usage
            for k in (
                "cache_read_input_tokens",
                "cache_read_tokens",
                "cache_creation_input_tokens",
            )
        )
        total = uncached + cached if anthropic_style else uncached
        return total, cached

    def record_usage(self, usage: dict | None) -> dict:
        total, cached = self._extract(usage or {})
        self.input_tokens += total
        self.cached_input_tokens += cached
        self._run_input += total
        self._run_cached += cached
        return {"input_tokens": total, "cached_input_tokens": cached}

    @staticmethod
    def _prefix_key(message: dict) -> str:
        import hashlib
        import json as _json

        role = message.get("role", "")
        content = message.get("content")
        try:
            blob = _json.dumps(content, sort_keys=True, ensure_ascii=False, default=str)
        except (TypeError, ValueError):
            blob = str(content)
        return hashlib.sha1(("%s\x00%s" % (role, blob)).encode("utf-8")).hexdigest()

    def observe_prefix(self, messages: list | None) -> dict | None:
        """Append-only check on the outgoing message list: a step is stable
        when the previous list is a strict prefix of the current one.
        Returns the break event dict on a break, else None."""
        keys = [self._prefix_key(m) for m in (messages or [])]
        self.prefix_steps += 1
        self._run_steps += 1
        if self._prev_prefix is None:
            self._prev_prefix = keys
            return None
        prev = self._prev_prefix
        self._prev_prefix = keys
        stable = len(keys) >= len(prev) and keys[: len(prev)] == prev
        if stable:
            return None
        diverge = min(len(prev), len(keys))
        for i in range(min(len(prev), len(keys))):
            if prev[i] != keys[i]:
                diverge = i
                break
        self.prefix_breaks += 1
        self._run_breaks += 1
        event = {"step": self.prefix_steps, "diverge_index": diverge}
        self.break_events.append(event)
        if len(self.break_events) > self._max_break_events:
            self.break_events = self.break_events[-self._max_break_events :]
        logger.info("prefix break step=%d diverge_index=%d", self.prefix_steps, diverge)
        return event

    def start_run(self) -> None:
        self._run_input = 0
        self._run_cached = 0
        self._run_steps = 0
        self._run_breaks = 0

    @staticmethod
    def _rate(num: int, den: int) -> float:
        return round(num / den, 6) if den else 0.0

    def run_snapshot(self) -> dict:
        return {
            "input_tokens": self._run_input,
            "cached_input_tokens": self._run_cached,
            "hit_rate": self._rate(self._run_cached, self._run_input),
            "prefix_steps": self._run_steps,
            "prefix_breaks": self._run_breaks,
            "prefix_stability": self._rate(self._run_steps - self._run_breaks, self._run_steps),
        }

    def snapshot(self) -> dict:
        return {
            "input_tokens": self.input_tokens,
            "cached_input_tokens": self.cached_input_tokens,
            "hit_rate": self._rate(self.cached_input_tokens, self.input_tokens),
            "prefix_steps": self.prefix_steps,
            "prefix_breaks": self.prefix_breaks,
            "prefix_stability": self._rate(
                self.prefix_steps - self.prefix_breaks, self.prefix_steps
            ),
            "break_events": list(self.break_events),
        }


class LLMFunnel:
    """Single LLM admission path: lifecycle -> hooks -> budget -> compaction."""

    def __init__(
        self,
        hooks=None,
        lifecycle_bus: LifecycleBus | None = None,
        compactor=None,
        telemetry_engine=None,
        budget_ref=None,
        post_llm_dispatcher=None,
        provider: str = "mlx",
        policy=None,
        *,
        settlement_sink=None,
    ):
        self.hooks = hooks
        self.lifecycle = lifecycle_bus or LifecycleBus()
        self.compactor = compactor
        self.telemetry_engine = telemetry_engine
        self.budget_ref = budget_ref
        self.post_llm_dispatcher = post_llm_dispatcher
        self.settlement_sink = settlement_sink
        self.provider = provider
        self._llm_started = {}
        self.policy = policy
        self.calls = 0
        self.cache = CacheTelemetry()
        # Issue #91: failure-mode counts — parse errors and truncations are
        # separately observable, never masked as each other.
        self.failures = {"parse_error": 0, "truncation": 0, "other": 0}
        # Issue #95: stream loop detection (text surface here; tool_args on
        # ToolFunnel when wired) + output-limit fallback signal count.
        self.loop_detector = LoopDetector()
        self.fallback_signals = 0
        self.loops_detected = 0

    # ---------- failure-mode telemetry + meter (issue #91) ----------

    @staticmethod
    def classify_failure(
        content: str = "", finish_reason: str = "", parse_error: bool = False
    ) -> str:
        if finish_reason in ("length", "max_output_tokens", "truncated"):
            return "truncation"
        if parse_error:
            return "parse_error"
        if content and not content.strip():
            return "other"
        return "other"

    def record_failure(self, kind: str, detail: str = "", ctx=None) -> str:
        if kind not in self.failures:
            kind = "other"
        self.failures[kind] += 1
        # Issue #378 F3: failure events ride the call context — session id
        # and work-item attribution were always "" with ctx=None.
        self._emit("agent", "llm_failure", {"kind": kind, "detail": str(detail)[:200]}, ctx)
        logger.warning("llm call failure kind=%s detail=%s", kind, detail)
        return kind

    def record_outcome(
        self,
        content: str = "",
        finish_reason: str = "",
        parse_error: bool = False,
        detail: str = "",
        ctx=None,
    ) -> str:
        """Classify a post-call outcome; counts it when failed, returns the
        kind ("" = success). Parse errors and truncations stay distinct:
        a malformed tool call is never reported as truncation and vice
        versa (mini-swe-agent v2.4.5 semantics)."""
        truncated = finish_reason in ("length", "max_output_tokens", "truncated")
        if not parse_error and not truncated:
            return ""
        kind = self.classify_failure(content, finish_reason, parse_error)
        return self.record_failure(kind, detail or finish_reason, ctx=ctx)

    def meter(self) -> dict:
        """Read-only meter view for consumers (console / AS / cowork):
        tokens, cache axis, failure counts and budget state without
        scraping funnel internals."""
        snap = self.cache.snapshot()
        budget = self.budget_ref
        failed = sum(self.failures.values())
        return {
            "calls": self.calls,
            "prompt_tokens": snap["input_tokens"],
            "cached_input_tokens": snap["cached_input_tokens"],
            "cache_hit_rate": snap["hit_rate"],
            "failures": dict(self.failures),
            "failure_rate": round(failed / self.calls, 6) if self.calls else 0.0,
            "fallback_signals": self.fallback_signals,
            "loops_detected": self.loops_detected,
            "budget_spent_tokens": getattr(budget, "spent_tokens", None),
            "budget_exceeded": bool(budget is not None and _budget_exceeded(budget, "")),
        }

    def set_budget_ref(self, budget_ref) -> None:
        self.budget_ref = budget_ref

    async def pre_llm(
        self, ctx, node_label: str = "", model: str = "", messages: list | None = None
    ) -> tuple[bool, str, list]:
        """Gate the call. Returns (proceed, reason, possibly-compacted messages)."""
        messages = messages or []
        self._emit(
            "agent",
            "llm_before",
            {"node": node_label, "model": model, "messages": len(messages)},
            ctx,
        )
        # N8: hard budget cap — exceed = graceful stop + BUDGET_EXCEED signal,
        # never silent truncation.
        budget = self.budget_ref
        graph_id = getattr(ctx, "graph_id", "") or ""
        # Issue #318: externalized pre_llm policy (YAML) — when loaded, the
        # policy verdict gates admission BEFORE the legacy budget cap.
        policy = getattr(self, "policy", None)
        if policy is not None:
            cache_hit = self.cache.run_snapshot()["hit_rate"]
            cache_miss_ratio = 1.0 - float(cache_hit or 0.0)
            spent = _budget_spent(budget)
            # Issue #378 F2: budget_tokens = cumulative spend (real contract
            # attribute), raw_tokens = per-call prompt estimate — one number
            # can never trip max_budget_tokens and max_raw_tokens
            # independently.
            raw_estimate = _estimate_messages_tokens(messages)
            verdict = policy.pre_llm_verdict(spent, raw_estimate, cache_miss_ratio)
            if verdict == "block":
                logger.warning("pre_llm policy blocked node=%s verdict=%s", node_label, verdict)
                return False, "pre_llm policy blocked", messages
            if verdict == "warn":
                logger.info("pre_llm policy warn node=%s", node_label)
        if budget is not None and _budget_exceeded(budget, graph_id):
            logger.warning(
                "llm funnel budget exceeded node=%s spent=%s",
                node_label,
                getattr(budget, "spent_tokens", "?"),
            )
            self._emit(
                "agent",
                "budget_exceed",
                {"node": node_label, "spent_tokens": getattr(budget, "spent_tokens", 0)},
                ctx,
            )
            if self.hooks is not None:
                try:
                    await self.hooks.fire(
                        "BUDGET_EXCEED", {"node": node_label, "stage": "pre_llm"}, tool_name=""
                    )
                except Exception as e:
                    logger.warning("budget_exceed hook error: %s", e)
            return False, "token budget exceeded", messages
        if self.hooks is not None:
            try:
                out = await self.hooks.fire(
                    "LLM_BEFORE", {"node": node_label, "model": model}, tool_name=""
                )
                if out is not None and out.decision == "block":
                    return False, f"blocked by hook: {out.reason or 'llm_before'}", messages
            except Exception as e:
                logger.warning("llm funnel hook error: %s", e)
        if self.compactor is not None and messages:
            try:
                level = self.compactor.should_compact(messages)
            except Exception as e:
                logger.warning("compactor.should_compact error: %s", e)
                level = "none"
            if level != "none":
                self._emit(
                    "agent", "compact_before", {"level": level, "messages": len(messages)}, ctx
                )
                success = True
                error = ""
                try:
                    compact_async = getattr(self.compactor, "compact_async", None)
                    if callable(compact_async):
                        messages = await compact_async(messages, level)
                    else:
                        messages = self.compactor.compact(messages, level)
                except Exception as e:
                    # N8: a failed compaction must never look like a successful
                    # one downstream — carry success=false + error on the event.
                    success = False
                    error = str(e)
                    logger.warning("compaction failed, continuing with original: %s", e)
                payload = {"level": level, "messages": len(messages), "success": success}
                if error:
                    payload["error"] = error
                self._emit("agent", "compact_after", payload, ctx)
        # Cache axis: observe the outgoing message list after compaction —
        # a compaction that rewrites history shows up as a prefix break.
        break_event = self.cache.observe_prefix(messages)
        if break_event is not None:
            self._emit("agent", "prefix_break", dict(break_event), ctx)
        return True, "", messages

    def post_llm(
        self,
        ctx,
        node_label: str = "",
        model: str = "",
        usage: dict | None = None,
        content: str = "",
        finish_reason: str = "",
        parse_error: bool = False,
    ) -> None:
        self.calls += 1
        identity = None
        if usage and self.settlement_sink is not None:
            work = getattr(ctx, "work_context", None)
            if isinstance(work, WorkContext):
                record = work.to_record()
                if record.get("schema") == TASK_IDENTITY_SCHEMA:
                    record.pop("arm", None)
                    identity = record
        if identity is not None:
            # Use the same normalized counts for v1 budget input and settlement.
            prompt_total, cached = CacheTelemetry._extract(usage)
            cached = cached or int(usage.get("prompt_cached", 0) or 0)
            completion_total = int(
                usage.get("completion_tokens", 0) or usage.get("output_tokens", 0) or 0
            )
        # N8 metering: feed per-call usage into the wired budget. Billing is
        # unconditional on parse success (issue #91): a billed call whose
        # output failed to parse still counts against the budget — the
        # outcome is only classified into failure telemetry afterwards.
        budget = self.budget_ref
        per_call_metered = None
        if budget is not None and usage:
            graph_id = getattr(ctx, "graph_id", "") or ""
            # Issue #863 item 2: cached prompt tokens ride the provider
            # prefix cache (measured 88% hit rate on a real member run) and
            # are billed at a fraction of the full price — caps meter the
            # uncached remainder only. Cache telemetry above still tracks
            # raw totals.
            if identity is not None:
                prompt_tokens = max(0, prompt_total - cached)
                completion_tokens = completion_total
            else:
                prompt_tokens = billable_prompt_tokens(usage)
                completion_tokens = int(usage.get("completion_tokens", 0) or 0)
            spent_before = _budget_spent(budget)
            try:
                budget.record_usage(prompt_tokens, completion_tokens, graph_id=graph_id)
            except TypeError:
                budget.record_usage(prompt_tokens, completion_tokens)
            except Exception as e:
                logger.warning("budget record_usage failed: %s", e)
                spent_before = None
            # Issue #378 F1: the settlement event is a per-call cost row —
            # report the delta this call added, not the running total
            # (spent() inflated every row after the first call).
            per_call_metered = (
                _budget_spent(budget) - spent_before if spent_before is not None else None
            )
        cache_delta = self.cache.record_usage(usage or {})
        # Issue #317: post_llm event push for downstream cost/telemetry
        # consumers (fusion-console P0-3) — the single source of truth for
        # cost rows. Dispatch never raises; a dead subscriber spools.
        settlement_failure = None
        if usage and (self.post_llm_dispatcher is not None or self.settlement_sink is not None):
            try:
                from fusion_harness.post_llm_push import build_post_llm_event

                if identity is None:
                    # Preserve the unversioned wire totals used by legacy consumers.
                    extracted_total, extracted_cached = CacheTelemetry._extract(usage)
                    prompt_total = (
                        int(usage.get("prompt_tokens", 0) or 0)
                        or int(usage.get("input_tokens", 0) or 0)
                        or extracted_total
                    )
                    completion_total = int(
                        usage.get("completion_tokens", 0) or usage.get("output_tokens", 0) or 0
                    )
                    cached = extracted_cached or int(usage.get("prompt_cached", 0) or 0)
                # Issue #400: a turn can carry several billable requests.
                request_id = str(
                    getattr(ctx, "request_id", "")
                    or "%s-%d-%s"
                    % (
                        str(getattr(ctx, "turn_id", "") or "call"),
                        self.calls,
                        uuid.uuid4().hex[:12],
                    )
                )
                if identity is not None:
                    identity["request_id"] = request_id
                event = build_post_llm_event(
                    request_id=request_id,
                    provider=self.provider,
                    model=model,
                    metered_tokens=per_call_metered
                    if per_call_metered is not None
                    else max(0, prompt_total - cached) + completion_total,
                    raw_tokens=prompt_total + completion_total,
                    cached_tokens=cached,
                    generation_duration_ms=0,
                    abort=finish_reason == "aborted",
                    error="parse_error" if parse_error else "",
                    prompt_total=prompt_total,
                    completion_tokens=completion_total,
                    trace_context={
                        "work_item_id": str(getattr(ctx, "graph_id", "") or ""),
                        "dispatch_id": str(getattr(ctx, "dispatch_id", "") or ""),
                        "brain_mode": str(getattr(ctx, "brain_mode", "") or ""),
                        "agent_name": str(getattr(ctx, "agent_name", "") or node_label),
                    },
                    task_identity=identity,
                )
                if identity is not None:
                    self.settlement_sink(event)
                elif self.post_llm_dispatcher is not None:
                    self.post_llm_dispatcher.dispatch(event)
            except Exception as exc:
                logger.warning("post_llm settlement emission failed: %s", type(exc).__name__)
                if identity is not None:
                    settlement_failure = exc
        self._emit(
            "agent",
            "llm_after",
            {
                "node": node_label,
                "model": model,
                "usage": usage or {},
                "cache": cache_delta,
                "cache_hit_rate": self.cache.run_snapshot()["hit_rate"],
            },
            ctx,
        )
        # Issue #91: parse-error vs truncation are separately counted — a
        # failed parse on a billed call never masks as truncation.
        if parse_error or finish_reason:
            kind = self.record_outcome(
                content=content, finish_reason=finish_reason, parse_error=parse_error, ctx=ctx
            )
            # Issue #95: a call that never finished (output-token limit) is
            # a typed fallback signal for the host — repair (json_repair)
            # handles malformed JSON, fallback handles truncation.
            if kind == "truncation":
                self.fallback_signals += 1
                self._emit(
                    "agent",
                    "model_fallback_required",
                    {
                        "node": node_label,
                        "model": model,
                        "reason": "output_token_limit",
                        "finish_reason": finish_reason,
                    },
                    ctx,
                )
        # Issue #95: text-surface repetition — a loop is a budget leak.
        if content:
            loop_event = self.loop_detector.observe("text", content)
            if loop_event is not None:
                self.loops_detected += 1
                self._emit("agent", "llm_loop_detected", dict(loop_event), ctx)
        if self.hooks is not None:
            try:
                import asyncio

                loop = asyncio.get_event_loop()
                if loop.is_running():
                    asyncio.ensure_future(
                        self.hooks.fire(
                            "LLM_AFTER",
                            {"node": node_label, "model": model, "usage": usage or {}},
                            tool_name="",
                        )
                    )
                else:
                    loop.run_until_complete(
                        self.hooks.fire(
                            "LLM_AFTER",
                            {"node": node_label, "model": model, "usage": usage or {}},
                            tool_name="",
                        )
                    )
            except Exception as e:
                logger.warning("llm_after hook error: %s", e)
        if settlement_failure is not None:
            raise settlement_failure

    def _emit(self, domain, event: str, payload: dict, ctx) -> None:
        # Issue #264: work-item context rides every lifecycle event when
        # bound to the call context; absence stays absent (no fabricated
        # keys — downstream unattributed bucket handles it).
        fields = context_fields(ctx)
        if fields:
            payload = {**fields, **payload}
        try:
            self.lifecycle.emit(
                domain, event, payload, session_id=getattr(ctx, "session_id", "") or ""
            )
        except Exception as e:
            logger.warning("lifecycle emit failed event=%s err=%s", event, e)


__all__ = [
    "CacheTelemetry",
    "EventDomain",
    "FunnelOutcome",
    "LLMFunnel",
    "LifecycleBus",
    "LifecycleEvent",
    "ToolFunnel",
]
