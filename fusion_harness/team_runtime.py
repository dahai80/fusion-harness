"""Team runtime: lifecycle state machine, task board, mailbox (issue #31, T1).

Deterministic mechanisms only — zero model calls. A message counts as
delivered only when its JSON file write succeeds (mailbox semantics);
inbox content is NEVER auto-injected into anyone's context — injection
timing is the consumer's call. Task claims are compare-and-set atomic.
Single member failure never cancels siblings (ParallelTeam precedent).
"""

import json
import logging
import os
import re
import threading
import uuid
from dataclasses import asdict, dataclass, field
from typing import Any, Callable, Dict, List, Optional, Tuple

from fusion_harness.session_log import SessionEventLog
from fusion_harness.spawn_protocol import SpawnBrief, brief_from_event
from fusion_harness.subagent import SubagentResult, SubagentRunner, SubagentSpec
from fusion_harness.team import TeamDefError, TeamDefinition, TeamMember
from fusion_harness.team_topology import TopologyError, TopologySelector
from fusion_harness.tier_policy import recommend_tier

logger = logging.getLogger(__name__)

TEAM_SPEC_CAP_BYTES = 4096
MEMBER_CONTEXT_CAP_BYTES = 2048

# Issue #101 phase 2: opt-in topology scheduling. Constructor arg wins;
# when absent the env flag arms it (same env-flag convention as
# FUSION_COMPACT_MLX / FUSION_PERMISSION_*). Default (unset) is OFF —
# zero behavior change.
TOPOLOGY_ENV_FLAG = "FUSION_TEAM_TOPOLOGY"
# Sentinel remaining budget when no budget_ref is wired: the selector's
# cost filter cannot reject anything, matching the unwired-budget status quo.
_UNLIMITED_BUDGET = 2**31 - 1

# Issue #134: deterministic duplicate-work detection across members.
# Opt-in via duplicate_threshold (None = off, zero behavior change).
DUP_VALUE_CAP = 120


def _normalize_tool_key(tool: str, args: Any) -> str:
    pairs = []
    for name, value in sorted((args or {}).items()):
        text = str(value)
        if len(text) > DUP_VALUE_CAP:
            text = text[:DUP_VALUE_CAP]
        pairs.append("%s=%s" % (name, text))
    return "%s(%s)" % (tool, ",".join(pairs))


def _topology_enabled(explicit: Optional[bool]) -> bool:
    if explicit is not None:
        return bool(explicit)
    return os.environ.get(TOPOLOGY_ENV_FLAG, "").strip().lower() in ("1", "true", "on")


# Issue #63: per-run event stream event types (tool_* come from session_log).
RUN_STREAM_DIR = "runs"

_REDACT_KEYS = (
    "secret",
    "token",
    "password",
    "passwd",
    "api_key",
    "apikey",
    "authorization",
    "credential",
    "private_key",
)
_REDACT_VALUE_RE = re.compile(
    r"(?i)\b([\w.-]*(?:secret|token|password|passwd|api[_-]?key|credential)[\w.-]*\s*[=:]\s*)(\S+)"
)

# "destructive_gate" (issue #153) is inert mailbox data: typed approval card
# routed to the host-side ApprovalGate/HumanGate queue by the consumer. The
# kernel never resolves it.
MSG_TYPES = ("text", "plan_approval", "shutdown_request", "shutdown_response", "destructive_gate")
_TASK_STATUSES = ("todo", "queued", "in_progress", "blocked", "done", "cancelled")
_TASK_TRANSITIONS = {
    ("todo", "in_progress"),
    ("in_progress", "done"),
    # Issue #866 follow-up: a failed/capped member dispatch returns the task
    # to the pick pool. Without this edge the task wedged in_progress —
    # invisible to _pick_task — and the lead's only escape was a replan that
    # spawned duplicate tasks (observed: t12/t13/t14 ballooning in an old
    # registry).
    ("in_progress", "todo"),
    ("todo", "blocked"),
    ("in_progress", "blocked"),
    ("blocked", "in_progress"),
    ("blocked", "done"),
    # Wakeup rules (issue #65): a fired wakeup returns a blocked task to
    # the lead's pick pool; an `end` timeout cancels it.
    ("blocked", "queued"),
    ("queued", "in_progress"),
    ("blocked", "cancelled"),
}
# Review states (issue #186): opt-in per task. A task declaring
# `requires_independent_review` cannot reach `done` until `review_state`
# is `approved` — recorded by a reviewer whose identity differs from the
# author member. Flat teams (flag off) keep byte-identical behavior.
REVIEW_STATES = ("none", "needs_review", "needs_fix", "approved")
_REVIEW_TRANSITIONS = {
    ("none", "needs_review"),
    ("needs_review", "approved"),
    ("needs_review", "needs_fix"),
    ("needs_fix", "needs_review"),
    # Issue #380 T5: rework loop may resubmit from approved (docstring
    # contract) — without this edge a resubmit after approval raised.
    ("approved", "needs_review"),
}
WAKEUP_CAP_PER_TASK = 8
_WAKEUP_KINDS = ("at", "every")
_WAKEUP_TIMEOUT_ACTIONS = ("wake", "end")

# Issue #428: declared-artifact verification must require a write-class
# tool AND a path-boundary-aware arg match — a read, a mention inside
# unrelated args, or a prefix-sibling path (out/report.md.bak) must NOT
# satisfy the "must be written" contract.
DEFAULT_WRITE_TOOLS = frozenset(
    {
        "write_file",
        "file_write",
        "apply_edit",
        "file_edit",
        "patch_file",
        "save_file",
        "create_file",
        "str_replace_editor",
    }
)


def _artifact_arg_matches(artifact: str, args_text: str) -> bool:
    # Path-boundary-aware match: the artifact must appear in the args as a
    # whole path, not as a prefix of a sibling (out/report.md.bak must not
    # satisfy out/report.md) and not as a bare substring of a longer token.
    artifact = str(artifact)
    if not artifact:
        return False
    start = 0
    while True:
        idx = args_text.find(artifact, start)
        if idx == -1:
            return False
        end = idx + len(artifact)
        before = args_text[idx - 1] if idx > 0 else ""
        after = args_text[end] if end < len(args_text) else ""
        # Boundary chars: the artifact must not be glued to more path or
        # word characters on either side.
        boundary_chars = set("/\\._-")
        if (not before or before not in boundary_chars and not before.isalnum()) and (
            not after or (after not in boundary_chars and not after.isalnum())
        ):
            return True
        start = idx + 1


_LIFECYCLE_EDGES = {
    ("DEFINED", "ACTIVE"),
    ("ACTIVE", "PAUSED"),
    ("PAUSED", "ACTIVE"),
    ("ACTIVE", "DISBANDED"),
    ("PAUSED", "DISBANDED"),
}


class TeamStateError(RuntimeError):
    """Illegal lifecycle or task-board transition."""


class TeamMessageError(ValueError):
    """Malformed mailbox message."""


def _redact(obj: Any) -> Any:
    """Issue #63 redaction: secret-looking values inside commands and tool
    args become `***` before anything is written to the run stream. Two
    passes: sensitive key names redact the whole value; embedded
    `KEY=value` / `KEY: value` patterns inside string values redact the
    value part only."""
    if isinstance(obj, dict):
        out = {}
        for key, value in obj.items():
            if isinstance(key, str) and any(marker in key.lower() for marker in _REDACT_KEYS):
                out[key] = "***"
            else:
                out[key] = _redact(value)
        return out
    if isinstance(obj, list):
        return [_redact(item) for item in obj]
    if isinstance(obj, str):
        return _REDACT_VALUE_RE.sub(lambda m: "%s***" % m.group(1), obj)
    return obj


@dataclass
class TeamTask:
    title: str
    detail: str = ""
    id: str = ""
    assignee: Optional[str] = None
    status: str = "todo"
    blocked_by: List[str] = field(default_factory=list)
    artifact_refs: List[str] = field(default_factory=list)
    episodes: List[str] = field(default_factory=list)
    metadata: Dict[str, Any] = field(default_factory=dict)
    requires_independent_review: bool = False
    review_state: str = "none"
    reviewer: str = ""

    def __post_init__(self) -> None:
        if not self.title or not isinstance(self.title, str):
            raise TeamStateError("task title required")
        if self.status not in _TASK_STATUSES:
            raise TeamStateError("unknown task status: %s" % self.status)
        if self.review_state not in REVIEW_STATES:
            raise TeamStateError(
                "unknown review state: %s (allowed: %s)"
                % (self.review_state, "|".join(REVIEW_STATES))
            )
        if self.requires_independent_review and self.review_state == "none":
            self.review_state = "needs_review"


@dataclass
class TeamMessage:
    type: str
    sender: str
    recipient: str
    body: str = ""
    msg_id: str = ""
    reply_to: str = ""
    mentions: tuple = ()
    attachments: tuple = ()
    audio_ref: str = ""
    transcript: str = ""

    def __post_init__(self) -> None:
        if self.type not in MSG_TYPES:
            raise TeamMessageError("unknown message type: %s" % self.type)
        if not self.sender or not self.recipient:
            raise TeamMessageError("sender and recipient required")
        if self.reply_to and not self.reply_to.startswith("msg_"):
            raise TeamMessageError(
                "reply_to must be empty or a msg_id (msg_...): %s" % self.reply_to
            )
        if any(not isinstance(m, str) or not m for m in self.mentions):
            raise TeamMessageError("mentions must be non-empty member-name strings")
        if any(not isinstance(a, str) or not a for a in self.attachments):
            raise TeamMessageError("attachments must be non-empty artifact-ref strings")


class TeamRuntime:
    _claim_lock = threading.Lock()

    def __init__(
        self,
        definition: TeamDefinition,
        runner: Optional[SubagentRunner] = None,
        bus=None,
        state_dir: str = "",
        clock: Callable[[], float] = None,
        enable_topology_scheduling: Optional[bool] = None,
        topology_selector: Optional[TopologySelector] = None,
        budget_ref=None,
        duplicate_threshold: Optional[int] = None,
        parent_tools=None,
        parent_mode: str = "default",
        write_tools=None,
    ) -> None:
        self.definition = definition
        self.runner = runner or SubagentRunner(bus=bus)
        # Issue #273: dispatcher-side tool surface + permission mode handed
        # to every member run; members narrow it via their tool_allowlist
        # and permission_mode (SubagentRunner.narrow_* never widens).
        self.default_parent_tools = list(parent_tools or [])
        self.default_parent_mode = parent_mode or "default"
        # Issue #428: tools that count as writing a declared artifact.
        self.write_tools = (
            frozenset(write_tools) if write_tools is not None else DEFAULT_WRITE_TOOLS
        )
        self.bus = bus
        self.state_dir = state_dir or os.path.join(".fusion-teams", definition.name)
        self._lifecycle = "DEFINED"
        self._tasks: Dict[str, TeamTask] = {}
        self._task_seq = 0
        self._inboxes: Dict[str, List[Dict[str, Any]]] = {m.name: [] for m in definition.members}
        # Issue #380 T3: one slot per task orphaned sibling runs' queues —
        # active run handles are a LIST per task (registration appends, its
        # own finally removes exactly its queue).
        self._supplement_queues: Dict[str, List[Any]] = {}
        # Issue #380 T3: in-flight attempt numbers per task so overlapping
        # runs never share a run-stream file.
        self._active_attempts: Dict[str, set] = {}
        # Issue dahai80/fusion-agent-studio#859: lifetime token spend per
        # member name, enforced against TeamMember.budget_tokens.
        self._member_spent: Dict[str, int] = {}
        # Issue #101 phase 2: selector proposes the per-step send set, the
        # wired budget (same duck type LLMFunnel consumes) disposes. OFF by
        # default — broadcast behavior is unchanged when disabled.
        self.enable_topology_scheduling = _topology_enabled(enable_topology_scheduling)
        self.topology_selector = topology_selector
        self.budget_ref = budget_ref
        if self.enable_topology_scheduling:
            if self.topology_selector is None:
                self.topology_selector = TopologySelector()
            logger.info(
                "topology scheduling enabled team=%s bank=%s",
                definition.name,
                ",".join(sorted(self.topology_selector.bank)),
            )
        import time as _time

        self._clock = clock or _time.time
        # Issue #134: duplicate-work detection. None = off; an int N >= 2
        # arms emission when N distinct members make the same normalized
        # tool call within the same phase (task). Purely observational.
        if duplicate_threshold is not None and duplicate_threshold < 2:
            raise ValueError("duplicate_threshold must be None or >= 2")
        self.duplicate_threshold = duplicate_threshold
        self._tool_dupes: Dict[str, Dict[str, Dict[str, Any]]] = {}
        self._dup_emitted: set = set()

    # ---------- lifecycle ----------

    @property
    def lifecycle(self) -> str:
        return self._lifecycle

    def _transition(self, target: str) -> None:
        if (self._lifecycle, target) not in _LIFECYCLE_EDGES:
            raise TeamStateError(
                "illegal lifecycle transition %s -> %s" % (self._lifecycle, target)
            )
        self._lifecycle = target
        self._emit("team.lifecycle", {"state": target})
        logger.info("team %s lifecycle -> %s", self.definition.name, target)

    def activate(self) -> None:
        self._transition("ACTIVE")

    def pause(self) -> None:
        self._transition("PAUSED")

    def resume(self) -> None:
        self._transition("ACTIVE")

    def disband(self, cleanup_inboxes: bool = True) -> None:
        self._transition("DISBANDED")
        if cleanup_inboxes:
            for name in list(self._inboxes):
                path = self._inbox_path(name)
                try:
                    if os.path.exists(path):
                        os.remove(path)
                except OSError as exc:
                    logger.warning("inbox cleanup failed member=%s err=%s", name, exc)
        logger.info("team %s disbanded", self.definition.name)

    def _require_active(self) -> None:
        if self._lifecycle != "ACTIVE":
            raise TeamStateError("team not ACTIVE (state=%s)" % self._lifecycle)

    def member_spend(self) -> Dict[str, int]:
        """Read-only view of the lifetime per-member token spend ledger
        (issue dahai80/fusion-agent-studio#859, charged on every run_member
        exit path). Public accessor so hosts (e.g. the agent-studio teams
        dispatcher) can render spend bars and budget gates from the same
        ledger the pre-dispatch gate enforces, instead of keeping a second
        ledger that drifts — see fusion-agent-studio issue #878."""
        return dict(self._member_spent)

    # ---------- task board ----------

    def add_task(self, task: TeamTask) -> str:
        self._require_active()
        self._task_seq += 1
        task.id = task.id or "%s-t%d" % (self.definition.name, self._task_seq)
        if task.id in self._tasks:
            raise TeamStateError("duplicate task id: %s" % task.id)
        self._tasks[task.id] = task
        self._emit("team.task.added", {"task_id": task.id, "title": task.title})
        return task.id

    def transition_task(
        self, task_id: str, target: str, blocked_by: List[str] = None, reason: str = ""
    ) -> None:
        self._require_active()
        task = self._require_task(task_id)
        if (task.status, target) not in _TASK_TRANSITIONS:
            raise TeamStateError(
                "illegal task transition %s -> %s (task=%s)" % (task.status, target, task_id)
            )
        if target == "blocked" and not (blocked_by or task.blocked_by):
            raise TeamStateError("blocked requires non-empty blocked_by (task=%s)" % task_id)
        if (
            target == "done"
            and task.requires_independent_review
            and task.review_state != "approved"
        ):
            raise TeamStateError(
                "task=%s requires independent review before done "
                "(review_state=%s, reason=review_not_approved)" % (task_id, task.review_state)
            )
        task.status = target
        # Issue #380 T1: a task returned to the pick pool must not keep its
        # stale assignee — claim_task gates on assignee is not None, so the
        # #866 escape edge otherwise wedges the task forever (unclaimable
        # even by its previous claimant).
        if target == "todo" and task.assignee is not None:
            logger.info("task reset to todo clears assignee task=%s old=%s", task_id, task.assignee)
            task.assignee = None
        if blocked_by is not None:
            task.blocked_by = list(blocked_by)
        if reason:
            task.metadata["cancel_reason"] = reason
        self._emit("team.task.status", {"task_id": task_id, "status": target})

    def claim_task(self, task_id: str, member_name: str) -> bool:
        """Atomic compare-and-set claim: exactly one concurrent claimant wins."""
        self._require_active()
        task = self._require_task(task_id)
        self.definition.member(member_name)
        with self._claim_lock:
            if task.assignee is not None:
                logger.info("task claim lost task=%s claimant=%s", task_id, member_name)
                return False
            task.assignee = member_name
        self._emit("team.task.claimed", {"task_id": task_id, "member": member_name})
        return True

    def submit_for_review(self, task_id: str) -> None:
        """Move the task's review_state to needs_review (issue #186).
        Independent of task.status — a rework loop may resubmit from any
        non-terminal status."""
        self._require_active()
        task = self._require_task(task_id)
        if (task.review_state, "needs_review") not in _REVIEW_TRANSITIONS:
            raise TeamStateError(
                "illegal review transition %s -> needs_review (task=%s)"
                % (task.review_state, task_id)
            )
        task.review_state = "needs_review"
        self._emit("team.task.review", {"task_id": task_id, "review_state": "needs_review"})

    def record_review(self, task_id: str, reviewer: str, verdict: str) -> None:
        """Record a reviewer verdict (approved | needs_fix) with provenance.
        When the task declares `requires_independent_review`, the kernel
        fails closed on a self-review: reviewer == assignee raises
        TeamStateError with reason reviewer_independence_violation — a
        self-review is never distinguishable downstream, so it must never
        land."""
        self._require_active()
        task = self._require_task(task_id)
        if not reviewer:
            raise TeamStateError("reviewer identity required (task=%s)" % task_id)
        if verdict not in ("approved", "needs_fix"):
            raise TeamStateError(
                "unknown review verdict: %s (allowed: approved|needs_fix)" % verdict
            )
        self.definition.member(reviewer)
        author = task.assignee or ""
        independent = reviewer != author
        if task.requires_independent_review and not independent:
            raise TeamStateError(
                "reviewer independence violated (task=%s reviewer=%s author=%s, "
                "reason=reviewer_independence_violation)" % (task_id, reviewer, author)
            )
        if (
            task.review_state,
            "approved" if verdict == "approved" else "needs_fix",
        ) not in _REVIEW_TRANSITIONS:
            raise TeamStateError(
                "illegal review transition %s -> %s (task=%s)"
                % (task.review_state, verdict, task_id)
            )
        task.review_state = verdict
        task.reviewer = reviewer
        results = task.metadata.setdefault("results", [])
        results.append(
            {
                "type": "review",
                "reviewer": reviewer,
                "author": author,
                "verdict": verdict,
                "independent": independent,
            }
        )
        self._emit(
            "team.task.review",
            {
                "task_id": task_id,
                "review_state": verdict,
                "reviewer": reviewer,
                "author": author,
                "independent": independent,
            },
        )

    def task(self, task_id: str) -> TeamTask:
        return self._require_task(task_id)

    def _require_task(self, task_id: str) -> TeamTask:
        task = self._tasks.get(task_id)
        if task is None:
            raise TeamStateError("unknown task: %s" % task_id)
        self._prune_expired_wakeups(task)
        return task

    def _prune_expired_wakeups(self, task: TeamTask) -> None:
        """Lazy prune (issue #65): expired rules drop on task read — no
        separate sweeper, no new retention policy."""
        rules = task.metadata.get("wakeups")
        if not rules:
            return
        now = self._clock()
        kept = [r for r in rules if r.get("expires_at") is None or r["expires_at"] > now]
        if len(kept) != len(rules):
            logger.info("wakeups pruned task=%s removed=%d", task.id, len(rules) - len(kept))
            task.metadata["wakeups"][:] = kept

    # ---------- member execution ----------

    def _runs_dir(self, task_id: str) -> str:
        return os.path.join(self.state_dir, RUN_STREAM_DIR, task_id)

    def _next_attempt(self, task_id: str) -> int:
        try:
            names = os.listdir(self._runs_dir(task_id))
        except OSError:
            return 1
        attempts = []
        for name in names:
            if name.endswith(".jsonl") and name[:-6].isdigit():
                attempts.append(int(name[:-6]))
        return (max(attempts) + 1) if attempts else 1

    def _open_run_stream(self, task_id: str, attempt: int) -> Optional[SessionEventLog]:
        """Issue #63: one JSONL per run at <state_dir>/runs/<task_id>/<attempt>.jsonl.
        The stream's session_id is the attempt number (the JSONL filename
        convention of SessionEventLog); task_id/member/team ride every
        event payload. A stream that cannot be opened never fails the run."""
        try:
            os.makedirs(self._runs_dir(task_id), exist_ok=True)
            return SessionEventLog(session_id=str(attempt), log_dir=self._runs_dir(task_id))
        except OSError as exc:
            logger.warning("run stream open failed task=%s err=%s", task_id, exc)
            return None

    def _usage_snapshot(self, session: "Any") -> Dict[str, int]:
        """run_finished usage straight from the funnel ledger (tolerance 0
        against funnels totals — no re-aggregation). Delegates to the
        session's own snapshot (issue #188): ledger balance when wired,
        aggregate counter otherwise."""
        try:
            return session.usage_snapshot()
        except AttributeError:
            return {"total_tokens": int(getattr(session, "tokens_spent", 0))}

    @staticmethod
    def _truncate_utf8(text: str, cap: int) -> str:
        data = text.encode("utf-8")[:cap]
        return data.decode("utf-8", errors="ignore")

    def _assemble_member_prompt(self, member: TeamMember, objective: str) -> str:
        """Issue #61: resident per-member context assembly. Members are
        in-process runs with no cwd and no AGENTS.md load, so the lead's
        brief objective is their entire per-round context. Prepend the
        team spec (SPEC.md, re-read every dispatch so edits apply without
        restart) and the member's resident context field. Sections the
        member cannot act on are omitted, never errored — a member whose
        allowlist lacks file_read still gets the injected text."""
        sections = []
        spec_path = os.path.abspath(os.path.join(self.state_dir, "SPEC.md"))
        try:
            with open(spec_path, "r", encoding="utf-8") as fh:
                spec_text = fh.read()
        except OSError:
            spec_text = ""
        if spec_text.strip():
            sections.append(
                "[team spec]\n%s\n(spec path: %s)"
                % (self._truncate_utf8(spec_text, TEAM_SPEC_CAP_BYTES), spec_path)
            )
            logger.info("team spec injected member=%s path=%s", member.name, spec_path)
        if member.context.strip():
            sections.append(
                "[member context]\n%s"
                % self._truncate_utf8(member.context, MEMBER_CONTEXT_CAP_BYTES)
            )
            logger.info("member context injected member=%s", member.name)
        if not sections:
            return objective
        return "\n\n".join(sections) + "\n\n" + objective

    async def run_member(
        self,
        member: TeamMember,
        task_id: str,
        brief: SpawnBrief,
        agent_fn,
        depth: int = 1,
        parent_tools=None,
        parent_mode: Optional[str] = None,
    ) -> SubagentResult:
        """Enforce the brief contract, stack member constraints (can only
        tighten), run through SubagentRunner; the result summary lands on
        the task board, never directly on the parent. `depth` is the
        caller's global orchestration depth; team-internal max_depth stacks
        on top and the combined total must stay <= 3."""
        self._require_active()
        full_brief = brief if isinstance(brief, SpawnBrief) else brief_from_event(brief)
        if depth < 1 or depth + self.definition.max_depth > 3:
            raise TeamStateError(
                "orchestration depth overflow: caller depth %d + team max_depth %d exceeds 3"
                % (depth, self.definition.max_depth)
            )
        # Issue dahai80/fusion-agent-studio#859: enforce the member's token
        # budget across ALL dispatches, not per run — a member that burned its
        # allowance on earlier tasks must not silently overspend on the next.
        spent = self._member_spent.get(member.name, 0)
        if spent >= member.budget_tokens:
            return SubagentResult(
                subagent_id="",
                name=member.name,
                status="failed",
                summary="",
                error=(
                    "member %s budget exhausted: spent %d of %d tokens across dispatches"
                    % (member.name, spent, member.budget_tokens)
                ),
            )
        budget = min(member.budget_tokens, full_brief.token_budget)
        prompt = self._assemble_member_prompt(member, full_brief.objective)
        # Issue #142: tier resolution precedence — explicit member tier >
        # phase-level brief hint > deterministic policy default. The hint
        # lands in spec.metadata; the consumer resolves it to a model.
        if member.model_tier:
            tier, tier_source = member.model_tier, "explicit"
        elif getattr(full_brief, "model_tier", ""):
            tier, tier_source = full_brief.model_tier, "brief"
        else:
            tier, tier_source = recommend_tier("member_execution"), "policy"
        metadata = {
            "task_id": task_id,
            "output_format": full_brief.output_format,
            "boundaries": full_brief.boundaries,
            "team": self.definition.name,
        }
        if tier:
            metadata["model_tier"] = tier
            self._emit(
                "tier_recommendation",
                {
                    "member": member.name,
                    "task_id": task_id,
                    "tier": tier,
                    "source": tier_source,
                    "reason": (
                        "member-level tier hint"
                        if tier_source == "explicit"
                        else "phase-level brief tier hint"
                        if tier_source == "brief"
                        else "deterministic policy default for member_execution"
                    ),
                },
            )
            logger.info("tier resolved member=%s tier=%s source=%s", member.name, tier, tier_source)
        if getattr(member, "privacy", ""):
            # Privacy routing constraint (biz pipeline): carried verbatim in
            # spec.metadata; consumers own enforcement.
            metadata["privacy"] = member.privacy
        spec = SubagentSpec(
            name=member.name,
            prompt=prompt,
            tool_allowlist=list(member.tool_allowlist),
            permission_mode=member.permission_mode,
            budget_tokens=budget,
            # Issue dahai80/fusion-agent-studio#858: member-defined turn cap —
            # the 20-turn default starves research/benchmark tasks mid-work.
            max_turns=int(getattr(member, "max_turns", 0) or 20),
            # Issue dahai80/fusion-agent-studio#862: member compaction window —
            # without it members re-send their entire (growing) history every
            # turn; measured 98.7% of a 1M-token member burn was re-sent prompt.
            auto_compact_window=int(getattr(member, "auto_compact_window", 0) or 0),
            metadata=metadata,
        )
        attempt = self._next_attempt(task_id)
        active = self._active_attempts.setdefault(task_id, set())
        while attempt in active:
            attempt += 1
        active.add(attempt)
        stream = self._open_run_stream(task_id, attempt)
        base_payload = {
            "task_id": task_id,
            "member": member.name,
            "team": self.definition.name,
            "attempt": attempt,
        }
        if stream is not None:
            stream.append("run_started", dict(base_payload))
            stream.append("prompt", {**base_payload, "text": prompt})
        self._emit("team.member.started", {"member": member.name, "task_id": task_id})

        tool_trace: List[tuple] = []

        def _sink(event_type: str, payload: dict) -> None:
            if stream is not None:
                stream.append(event_type, {**base_payload, **_redact(payload)})
            if event_type == "tool_call":
                # Issue #273: keep (tool, args) so declared output artifacts
                # can be verified against actual write-class tool activity.
                # Issue #428: store the tool separately from the args text
                # so the artifact check can require a write-class tool.
                tool_trace.append(
                    (
                        str(payload.get("tool", "")),
                        str(payload.get("args", payload.get("input", ""))),
                    )
                )
            if self.duplicate_threshold is not None and event_type == "tool_call":
                self._record_tool_call(task_id, member.name, payload)

        captured: Dict[str, Any] = {}

        async def _wrapped(spec, session):
            captured["session"] = session
            return await agent_fn(spec, session)

        import asyncio

        steer_queue: asyncio.Queue = asyncio.Queue()
        self._supplement_queues.setdefault(task_id, []).append(steer_queue)
        # Issue #273: effective tool surface + mode for this run — per-call
        # override wins, else the dispatcher-level defaults from __init__.
        effective_tools = list(
            parent_tools if parent_tools is not None else self.default_parent_tools
        )
        effective_mode = parent_mode or self.default_parent_mode
        try:
            result = await self.runner.run(
                spec,
                _wrapped,
                event_sink=_sink,
                steer_queue=steer_queue,
                parent_tools=effective_tools,
                parent_mode=effective_mode,
            )
        finally:
            # Remove exactly this run's queue; siblings stay steerable.
            queues = self._supplement_queues.get(task_id)
            if queues is not None:
                try:
                    queues.remove(steer_queue)
                except ValueError:
                    pass
                if not queues:
                    self._supplement_queues.pop(task_id, None)
            self._active_attempts.get(task_id, set()).discard(attempt)
        if stream is not None:
            session = captured.get("session")
            stream.append(
                "final",
                {
                    **base_payload,
                    "status": result.status,
                    "summary": result.summary[:500],
                    "error": result.error,
                },
            )
            stream.append(
                "run_finished",
                {
                    **base_payload,
                    "status": result.status,
                    "usage": self._usage_snapshot(session)
                    if session is not None
                    else {"total_tokens": result.tokens_spent},
                },
            )
            stream.close()
        # Issue #273: artifact contract — a member that declares output
        # artifacts must have written them via a tool call. A "completed"
        # run with no tool activity touching any declared artifact is
        # downgraded to failed: prose answers are not products. Opt-in only
        # (empty output_artifacts keeps legacy behavior).
        if member.output_artifacts and result.status == "completed":
            write_args = [args for (tool, args) in tool_trace if tool in self.write_tools]
            write_text = "\n".join(write_args)
            missing = [
                a for a in member.output_artifacts if not _artifact_arg_matches(a, write_text)
            ]
            if missing:
                logger.warning(
                    "member %s task %s completed without writing artifacts %s",
                    member.name,
                    task_id,
                    missing,
                )
                result = SubagentResult(
                    subagent_id=result.subagent_id,
                    name=result.name,
                    status="failed",
                    summary=result.summary,
                    turns=result.turns,
                    tokens_spent=result.tokens_spent,
                    error="declared output artifacts not written by any tool call: %s"
                    % ", ".join(missing),
                    usage=result.usage,
                )
        task = self._require_task(task_id)
        results = task.metadata.setdefault("results", [])
        results.append(
            {
                "member": member.name,
                "status": result.status,
                "summary": result.summary[:500],
                "tokens": result.tokens_spent,
                "usage": dict(result.usage),
            }
        )
        # Issue dahai80/fusion-agent-studio#859: accumulate the member's
        # lifetime spend so the pre-dispatch gate above can enforce the
        # registered budget across all of the member's runs.
        self._member_spent[member.name] = self._member_spent.get(member.name, 0) + max(
            0, int(result.tokens_spent or 0)
        )
        self._emit(
            "team.member.finished",
            {"member": member.name, "task_id": task_id, "status": result.status},
        )
        return result

    def _record_tool_call(self, task_id: str, member: str, payload: dict) -> None:
        """Issue #134: fold one observed tool_call into the duplicate-work
        counters. Deterministic normalization (tool + sorted arg pairs,
        values truncated to DUP_VALUE_CAP); emission is observational and
        once per (phase, key) — a detection error never breaks the sink."""
        try:
            tool = str(payload.get("tool", ""))
            if not tool:
                return
            args = payload.get("args", payload.get("input"))
            key = _normalize_tool_key(tool, args)
            phase = self._tool_dupes.setdefault(task_id, {})
            entry = phase.setdefault(key, {"count": 0, "members": []})
            entry["count"] += 1
            if member not in entry["members"]:
                entry["members"].append(member)
            if (
                len(entry["members"]) >= self.duplicate_threshold
                and (
                    task_id,
                    key,
                )
                not in self._dup_emitted
            ):
                self._dup_emitted.add((task_id, key))
                self._emit(
                    "team_duplicate_work",
                    {
                        "task_id": task_id,
                        "key": key,
                        "members": list(entry["members"]),
                        "count": entry["count"],
                    },
                )
                logger.warning(
                    "duplicate work detected team=%s task=%s members=%s key=%s",
                    self.definition.name,
                    task_id,
                    ",".join(entry["members"]),
                    key[:200],
                )
        except Exception as exc:
            logger.warning("duplicate-work detection failed task=%s: %s", task_id, exc)

    def duplicate_work_stats(self, task_id: str = "") -> Dict[str, Any]:
        """Issue #134: observed duplicate-work counters keyed by phase
        (task_id), then normalized tool key. Empty task_id aggregates all
        phases. Exposed for stats/scorecard surfaces; read-only."""
        phases = {task_id: self._tool_dupes.get(task_id, {})} if task_id else self._tool_dupes
        return {
            phase: {
                key: {"count": e["count"], "members": list(e["members"])} for key, e in keys.items()
            }
            for phase, keys in phases.items()
        }

    # ---------- mid-run steering (issue #64) ----------

    def steer_member(self, task_id: str, content: str, origin: str = "operator") -> bool:
        """Queue a supplement note for a running member. The daemon-side
        RPC (agent-studio #748) feeds this; harness applies whatever
        arrives — no harness-side cap (daemon owns the 3-per-run cap).
        Returns False when no run is active for the task. Injection into
        the member's context happens only at AgentGraph node boundaries,
        via SubagentSession.drain_steers()."""
        if not isinstance(content, str) or not content.strip():
            raise ValueError("steer content required")
        if origin not in ("operator", "lead"):
            raise ValueError("steer origin must be 'operator' or 'lead'")
        queues = self._supplement_queues.get(task_id)
        if not queues:
            logger.info("steer dropped: no active run task=%s", task_id)
            return False
        prefix = "lead note" if origin == "lead" else "operator note"
        # Issue #380 T3: deliver to the oldest active run (first come,
        # first steered); sibling runs stay steerable on later calls.
        queues[0].put_nowait("[steer] %s: %s" % (prefix, content.strip()))
        logger.info("steer queued task=%s origin=%s", task_id, origin)
        return True

    # ---------- task wakeup rules (issue #65) ----------

    def _armed_wakeups(self, task: TeamTask, now: float) -> List[Dict[str, Any]]:
        rules = [r for r in task.metadata.get("wakeups", []) if not r.get("fired")]
        return [r for r in rules if r.get("expires_at") is None or r["expires_at"] > now]

    def add_wakeup(self, task_id: str, rule: Dict[str, Any]) -> Dict[str, Any]:
        """Store a task-level wakeup rule in task.metadata["wakeups"].
        v1 validates kind/at/every/expires semantics; `on_event` conditions
        are explicitly phase 2 and rejected here. Cap: 8 armed rules per
        task, enforced at this runtime boundary."""
        self._require_active()
        task = self._require_task(task_id)
        if not isinstance(rule, dict):
            raise TeamStateError("wakeup rule must be a dict")
        if "on_event" in rule:
            raise TeamStateError("on_event wakeup conditions are phase 2 (v1 rejects them)")
        kind = rule.get("kind")
        if kind not in _WAKEUP_KINDS:
            raise TeamStateError("wakeup kind must be 'at' or 'every': %r" % (kind,))
        if kind == "at" and not isinstance(rule.get("at"), (int, float)):
            raise TeamStateError("wakeup kind 'at' requires a numeric 'at' epoch")
        if kind == "every" and (
            not isinstance(rule.get("every"), (int, float)) or rule["every"] <= 0
        ):
            raise TeamStateError("wakeup kind 'every' requires a positive numeric 'every'")
        action = rule.get("on_timeout", "wake")
        if action not in _WAKEUP_TIMEOUT_ACTIONS:
            raise TeamStateError("on_timeout must be 'wake' or 'end': %r" % (action,))
        expires_at = rule.get("expires_at")
        if expires_at is not None and not isinstance(expires_at, (int, float)):
            raise TeamStateError("expires_at must be numeric or absent")
        now = self._clock()
        if len(self._armed_wakeups(task, now)) >= WAKEUP_CAP_PER_TASK:
            raise TeamStateError(
                "wakeup cap reached: %d armed rules per task (task=%s)"
                % (WAKEUP_CAP_PER_TASK, task_id)
            )
        seq = task.metadata.setdefault("wakeup_seq", 0) + 1
        task.metadata["wakeup_seq"] = seq
        stored = {
            "wake_id": "wk_%d" % seq,
            "kind": kind,
            "on_timeout": action,
            "expires_at": expires_at,
            "created": now,
            "fired": False,
            "last_fired": None,
        }
        if kind == "at":
            stored["at"] = float(rule["at"])
        else:
            stored["every"] = float(rule["every"])
        task.metadata.setdefault("wakeups", []).append(stored)
        logger.info("wakeup added task=%s id=%s kind=%s", task_id, stored["wake_id"], kind)
        self._emit(
            "team.wakeup.added", {"task_id": task_id, "wake_id": stored["wake_id"], "kind": kind}
        )
        return dict(stored)

    def check_wakeups(self, task_id: str, now: float = None) -> List[Dict[str, Any]]:
        """Fire due wakeups for a task: an `at` rule fires exactly once; an
        `every` rule refires on its interval. `wake` action moves a blocked
        task back to queued (the lead's pick pool); `end` action cancels
        with reason wakeup_timeout. Returns the fired-event list."""
        self._require_active()
        task = self._require_task(task_id)
        now = self._clock() if now is None else now
        fired = []
        for rule in list(task.metadata.get("wakeups", [])):
            if rule.get("fired") or not self._wakeup_due(rule, now):
                continue
            action = rule.get("on_timeout", "wake")
            if action == "end" and task.status == "blocked":
                self.transition_task(task_id, "cancelled", reason="wakeup_timeout")
            elif action == "wake" and task.status == "blocked":
                self.transition_task(task_id, "queued")
            if rule["kind"] == "at":
                rule["fired"] = True
            rule["last_fired"] = now
            fired.append({"wake_id": rule["wake_id"], "action": action})
            logger.info(
                "wakeup fired task=%s id=%s action=%s status=%s",
                task_id,
                rule["wake_id"],
                action,
                task.status,
            )
        if fired:
            self._emit("team.wakeup.fired", {"task_id": task_id, "fired": fired})
        return fired

    @staticmethod
    def _wakeup_due(rule: Dict[str, Any], now: float) -> bool:
        if rule.get("expires_at") is not None and rule["expires_at"] <= now:
            return False
        if rule["kind"] == "at":
            return now >= rule["at"]
        anchor = rule.get("last_fired") if rule.get("last_fired") is not None else rule["created"]
        return now >= anchor + rule["every"]

    # ---------- mailbox ----------

    def _inbox_path(self, member_name: str) -> str:
        return os.path.join(self.state_dir, "inboxes", "%s.json" % member_name)

    def _require_member(self, name: str) -> None:
        try:
            self.definition.member(name)
        except TeamDefError as exc:
            raise TeamStateError(str(exc))

    def _require_sender(self, name: str) -> None:
        # Issue #422: the lead runtime identity ("lead") is a legitimate
        # sender for console/operator-injected messages but is never a
        # registered member; accept the reserved alias as sender only.
        if name == "lead":
            return
        self._require_member(name)

    def send(self, msg: TeamMessage) -> Dict[str, Any]:
        """Delivered only when the inbox file write succeeds. Returns
        {"delivered": bool, "msg_id": str} — msg_id is generated here and
        stored in the inbox record."""
        self._require_sender(msg.sender)
        self._require_member(msg.recipient)
        # Issue #380 T4: a disbanded team's inboxes are cleaned up — sending
        # after disband must not report delivered and recreate the files.
        if self._lifecycle == "DISBANDED":
            raise TeamStateError("team DISBANDED — send rejected (issue #380)")
        for name in msg.mentions:
            self._require_member(name)
        if not msg.msg_id:
            msg.msg_id = "msg_%s" % uuid.uuid4().hex[:8]
        record = json.loads(json.dumps(asdict(msg), ensure_ascii=False))
        inbox = self._inboxes[msg.recipient]
        inbox.append(record)
        if not self._persist_inbox(msg.recipient):
            # Issue #428: remove exactly the record we appended, not the
            # last record — a concurrent sender may have appended after us.
            try:
                inbox.remove(record)
            except ValueError:
                pass
            logger.error("mailbox delivery failed recipient=%s", msg.recipient)
            return {"delivered": False, "msg_id": msg.msg_id}
        self._emit(
            "team.msg.sent",
            {"from": msg.sender, "to": msg.recipient, "type": msg.type, "msg_id": msg.msg_id},
        )
        return {"delivered": True, "msg_id": msg.msg_id}

    def broadcast(self, sender: str, body: str, type_: str = "text", mentions: tuple = ()) -> int:
        """One delivery per member (sender excluded). Mentions validated
        against the member list up front — unknown mention rejects the whole
        broadcast before anything is queued. With topology scheduling
        enabled (issue #101 phase 2) the selector proposes the per-step
        send set first; every actual send still crosses the wired budget
        gate (the selector proposes, the funnel disposes)."""
        self._require_sender(sender)
        for name in mentions:
            self._require_member(name)
        recipients = [m.name for m in self.definition.members if m.name != sender]
        step = None
        if self.enable_topology_scheduling:
            recipients, step = self._topology_step(sender, body, recipients)
        delivered = 0
        for name in recipients:
            if step is not None and not self._send_budget_allows():
                step["skipped"].append((sender, name))
                logger.warning("topology send denied by budget gate recipient=%s", name)
                continue
            outcome = self.send(
                TeamMessage(type=type_, sender=sender, recipient=name, body=body, mentions=mentions)
            )
            if outcome["delivered"]:
                delivered += 1
                if step is not None:
                    step["sends"][(sender, name)] = step["est_tokens"]
                    self.topology_selector.record_send((sender, name), step["est_tokens"])
            elif step is not None:
                step["skipped"].append((sender, name))
        if step is not None:
            self.topology_selector.record_step(step["topology"], step["sends"], step["skipped"])
        return delivered

    @staticmethod
    def _estimate_tokens(body: str) -> int:
        return max(1, len(body.encode("utf-8")) // 4)

    def _remaining_budget(self) -> int:
        """Step budget seen by the selector: lead budget minus what the
        wired funnel budget has already spent (0 spent when unwired)."""
        if self.budget_ref is None:
            return _UNLIMITED_BUDGET
        spent = int(getattr(self.budget_ref, "spent_tokens", 0) or 0)
        return max(0, self.definition.lead_budget_tokens - spent)

    def _send_budget_allows(self) -> bool:
        """Funnel disposal on each proposed send: the same budget object
        the LLMFunnel gates with gets the final word — an exhausted budget
        denies the send even though the selector proposed it."""
        if self.budget_ref is None:
            return True
        try:
            return not bool(self.budget_ref.is_exceeded())
        except TypeError:
            return not bool(self.budget_ref.is_exceeded(""))

    def _topology_step(
        self, sender: str, body: str, recipients: List[str]
    ) -> Tuple[List[str], Optional[Dict[str, Any]]]:
        """Consult the selector for this step's send set. Failure mode
        (stated per issue #101 phase 2): a TopologyError falls back to the
        default full broadcast with a loud error log — chosen over
        propagation so a scheduling fault cannot stall team delivery; the
        fallback is never silent."""
        roles = {m.name: m.role for m in self.definition.members}
        remaining = self._remaining_budget()
        try:
            topology, edges = self.topology_selector.select(roles, remaining)
        except TopologyError as exc:
            logger.error("topology selector failed (%s); default broadcast fallback", exc)
            return recipients, None
        proposed = {dst for src, dst in edges if src == sender}
        allowed = [name for name in recipients if name in proposed]
        skipped = [(sender, name) for name in recipients if name not in proposed]
        logger.info(
            "topology step sender=%s topology=%s proposed=%d filtered=%d budget=%d",
            sender,
            topology,
            len(allowed),
            len(skipped),
            remaining,
        )
        return allowed, {
            "topology": topology,
            "est_tokens": self._estimate_tokens(body),
            "sends": {},
            "skipped": skipped,
        }

    def inbox(self, member_name: str) -> List[Dict[str, Any]]:
        self.definition.member(member_name)
        return list(self._inboxes[member_name])

    def _persist_inbox(self, member_name: str) -> bool:
        path = self._inbox_path(member_name)
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            tmp = path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(self._inboxes[member_name], fh)
            os.replace(tmp, path)
            return True
        except OSError as exc:
            logger.warning("inbox persist failed member=%s err=%s", member_name, exc)
            return False

    # ---------- persistence ----------

    def save_state(self, path: str) -> None:
        state = {
            "definition": {
                "name": self.definition.name,
                "namespace_key": self.definition.namespace_key,
                "lead_budget_tokens": self.definition.lead_budget_tokens,
            },
            "lifecycle": self._lifecycle,
            "task_seq": self._task_seq,
            "tasks": {tid: asdict(t) for tid, t in self._tasks.items()},
            "inboxes": self._inboxes,
            # Issue #380 T2: the lifetime spend ledger is budget enforcement
            # state — a save/load round trip must not reset it to 0.
            "member_spent": dict(self._member_spent),
        }
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(state, fh, sort_keys=True)
        logger.info("team state saved path=%s tasks=%d", path, len(self._tasks))

    def load_state(self, path: str) -> None:
        with open(path, "r", encoding="utf-8") as fh:
            state = json.load(fh)
        if state["definition"]["name"] != self.definition.name:
            raise TeamStateError("state file belongs to team %s" % state["definition"]["name"])
        self._lifecycle = state["lifecycle"]
        self._task_seq = state["task_seq"]
        self._tasks = {tid: TeamTask(**data) for tid, data in state["tasks"].items()}
        self._inboxes = {m: list(v) for m, v in state["inboxes"].items()}
        # Issue #380 T2: older state files predate the ledger — default {}.
        self._member_spent = {str(k): int(v) for k, v in (state.get("member_spent") or {}).items()}
        logger.info("team state loaded path=%s tasks=%d", path, len(self._tasks))

    def _emit(self, event: str, payload: Dict[str, Any]) -> None:
        if self.bus is None:
            return
        try:
            self.bus.emit("team", event, payload, session_id=self.definition.name)
        except Exception as exc:
            logger.warning("team lifecycle emit failed: %s", exc)


__all__ = [
    "TeamRuntime",
    "TeamTask",
    "TeamMessage",
    "TeamStateError",
    "TeamMessageError",
    "MSG_TYPES",
]
