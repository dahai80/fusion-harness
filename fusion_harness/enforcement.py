"""RFC-012 stage 2a: enforce compaction and circuit boundaries (issue #280).

Runtime behavior replacing the stage 1b record-only mode. Pure stdlib,
deterministic decisions — the policy transition proposal logic stays in
`budget_settlement.propose_policy_transition`; this module EXECUTES it:

- Tool output guard: a single tool return above 2,000 tokens keeps head
  and tail plus the key error stack, folds the middle, and RE-COUNTS
  tokens after truncation; when head/tail + stack still exceed the cap
  it hard-cuts with the token counter. Callers spill the raw output
  locally (tool_spill) with restricted permissions and retention.
- Soft compact at the profile trigger (keep system prompt, last 3 turns,
  files/conclusions/todos) — delegated to the wired Compactor; hard evict
  old thinking and stale tool results at 90% of the context window after
  compaction.
- Decision order (runtime): budget/turn limit or 3rd repeated error
  without an effective diff -> CIRCUIT_BREAK; 85% or 2nd repeated error
  -> DEGRADE; 70% or waste > 25% -> WARN_COMPACT (compact once per
  window). The 20% waste threshold is a report alert only.
- CIRCUIT_BREAK stops BEFORE the next model call, preserves partial
  results, and NEVER auto-escalates to cloud to bypass the cap.
"""

import logging
import re
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Tuple

from fusion_harness.budget_settlement import TurnWasteTracker, propose_policy_transition
from fusion_harness.tokens import HeuristicTokenCounter, TokenCounter

logger = logging.getLogger(__name__)

TOOL_OUTPUT_TOKEN_CAP = 2000
FOLD_MARKER = "\n[... %d tokens folded ...]\n"
_TRACEBACK_HEADER = "Traceback (most recent call last):"
_ERROR_LINE_RE = re.compile(
    r"^(\s*)(?:[A-Za-z_][\w\.]*(?:Error|Exception|Warning)\b|Error:|FATAL:)(.*)$", re.MULTILINE
)


def _extract_error_stack(text: str) -> str:
    """Deterministic line walk (no nested quantifiers — ReDoS-safe): from a
    Traceback header, collect indented frame lines; a following non-indented
    error line is kept as the key error line."""
    idx = text.find(_TRACEBACK_HEADER)
    if idx == -1:
        err = _ERROR_LINE_RE.search(text)
        return err.group(0).strip() if err else ""
    lines = text[idx:].split("\n")
    block = [lines[0]]
    for line in lines[1:]:
        if line.startswith((" ", "\t")):
            block.append(line)
        else:
            if _ERROR_LINE_RE.match(line):
                block.append(line)
            break
    return "\n".join(block).rstrip()


@dataclass
class GuardedToolOutput:
    text: str
    original_tokens: int
    kept_tokens: int
    folded: bool
    stack_kept: bool
    hard_cut: bool
    spill_ref: str = ""


def guard_tool_output_with_spill(
    text: str,
    spill: Any = None,
    run_id: str = "",
    tool_name: str = "",
    counter: Optional[TokenCounter] = None,
    cap_tokens: int = TOOL_OUTPUT_TOKEN_CAP,
) -> GuardedToolOutput:
    """Guard + spill integration (#290): the raw oversized output is spilled
    WHOLE to the local artifact store (restricted permissions, retention —
    issue #280 scope), then the in-context copy is guarded to the token
    cap. The handle keeps the raw content reachable without re-entering
    context; `spill=None` degrades to plain guarding."""
    guarded = guard_tool_output(text, counter, cap_tokens)
    if spill is not None:
        result = spill.maybe_spill(run_id, tool_name, text)
        if result.get("spilled"):
            guarded.spill_ref = result["ref"]
            logger.info(
                "guarded output spilled run=%s tool=%s ref=%s", run_id, tool_name, guarded.spill_ref
            )
    return guarded


HARD_EVICT_UTILIZATION = 0.90
# issue #385: matches the 70% WARN_COMPACT trigger in
# budget_settlement.propose_policy_transition — utilization below this after
# a compaction marks a fresh window.
WARN_COMPACT_UTILIZATION = 0.70


def hard_evict_at_90(
    messages: List[Dict[str, Any]],
    context_window: int,
    counter: Optional[TokenCounter] = None,
    keep_recent_messages: int = 6,
) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    """Issue #280 scope (wired in #290): after compaction, when the window
    utilization is still >= 90%, HARD-EVICT old thinking and stale tool
    results from earlier turns. System prompts and the most recent turns
    are always kept. Deterministic; returns (messages, stats)."""
    counter = counter or HeuristicTokenCounter()
    if not messages or context_window <= 0:
        return messages, {"evicted": 0}
    from fusion_harness.tokens import count_messages

    used = count_messages(messages, counter)
    if used < HARD_EVICT_UTILIZATION * context_window:
        return messages, {"evicted": 0, "used": used}
    system = [m for m in messages if m.get("role") == "system"]
    rest = [m for m in messages if m.get("role") != "system"]
    evicted = 0
    out: List[Dict[str, Any]] = []
    for m in rest[:-keep_recent_messages] if keep_recent_messages > 0 else rest:
        if m.get("role") == "tool":
            out.append({**m, "content": "[evicted: stale tool result]"})
            evicted += 1
        elif m.get("reasoning_content") or m.get("thinking"):
            out.append({k: v for k, v in m.items() if k not in ("reasoning_content", "thinking")})
            evicted += 1
        else:
            out.append(m)
    new_messages = system + out + rest[-keep_recent_messages:]
    stats = {
        "evicted": evicted,
        "used_before": used,
        "used_after": count_messages(new_messages, counter),
        "threshold": HARD_EVICT_UTILIZATION * context_window,
    }
    logger.info("hard evict at 90%%: %s", stats)
    return new_messages, stats


def _fit_text(text: str, budget_tokens: int, counter: TokenCounter, from_start: bool) -> str:
    """Longest prefix (or suffix) of text within budget_tokens."""
    if budget_tokens <= 0:
        return ""
    chars = text if from_start else text[::-1]
    lo, hi = 0, len(chars)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if counter.count_text(chars[:mid]) <= budget_tokens:
            lo = mid
        else:
            hi = mid - 1
    out = chars[:lo]
    return out if from_start else out[::-1]


def guard_tool_output(
    text: str,
    counter: Optional[TokenCounter] = None,
    cap_tokens: int = TOOL_OUTPUT_TOKEN_CAP,
) -> GuardedToolOutput:
    """Fold an oversized tool return: head + tail + key error stack, middle
    folded, tokens RE-COUNTED after the cut. Hard-cut with the counter
    when head/tail + stack still exceed the cap."""
    counter = counter or HeuristicTokenCounter()
    text = text or ""
    original_tokens = counter.count_text(text)
    if original_tokens <= cap_tokens:
        return GuardedToolOutput(text, original_tokens, original_tokens, False, False, False)

    stack = _extract_error_stack(text)

    stack_tokens = counter.count_text(stack) if stack else 0
    if stack_tokens >= cap_tokens:
        # The key stack alone exceeds the cap: hard-cut the stack.
        stack = _fit_text(stack, cap_tokens, counter, from_start=True)
        stack_tokens = counter.count_text(stack)
        return GuardedToolOutput(stack, original_tokens, stack_tokens, True, True, True)

    half_budget = max(0, (cap_tokens - stack_tokens - 20) // 2)
    split = len(text) // 2
    head = _fit_text(text[:split], half_budget, counter, from_start=True)
    tail = _fit_text(text[split:], half_budget, counter, from_start=False)
    folded_tokens = max(0, original_tokens - counter.count_text(head) - counter.count_text(tail))
    parts = [head, FOLD_MARKER % folded_tokens]
    if stack:
        parts += [stack + "\n"]
    parts.append(tail)
    out = "".join(parts)
    kept = counter.count_text(out)
    hard_cut = False
    if kept > cap_tokens:
        # Hard-cut with the token counter: walk the string until it fits.
        out = _fit_text(out, cap_tokens, counter, from_start=True)
        kept = counter.count_text(out)
        hard_cut = True
    logger.info(
        "tool output guarded: %d -> %d tokens folded=%s stack=%s hard_cut=%s",
        original_tokens,
        kept,
        folded_tokens > 0,
        bool(stack),
        hard_cut,
    )
    return GuardedToolOutput(out, original_tokens, kept, folded_tokens > 0, bool(stack), hard_cut)


@dataclass
class EnforcementState:
    """Partial results preserved across a circuit break — a break report
    carries the partial diff and a locatable reason, never auto-escalates
    to cloud."""

    broken: bool = False
    reason: str = ""
    partial_results: List[Dict[str, Any]] = field(default_factory=list)
    cloud_escalation_allowed: bool = False  # permanently False by design

    def break_report(self) -> Dict[str, Any]:
        return {
            "broken": self.broken,
            "reason": self.reason,
            "partial_results": list(self.partial_results),
            "cloud_escalation_allowed": self.cloud_escalation_allowed,
        }


class EnforcementEngine:
    """Executes the stage 1b transition proposals as runtime behavior.

    - WARN_COMPACT: invokes the injected compactor hook ONCE per window.
    - DEGRADE: flags the session (consumers route to smaller models etc.).
    - CIRCUIT_BREAK: sets the stop flag — checked BEFORE the next model
      call — and records partial results; cloud escalation is refused by
      construction."""

    def __init__(
        self,
        waste_tracker: Optional[TurnWasteTracker] = None,
        compactor_hook: Optional[Callable[[str], Any]] = None,
        spill: Any = None,
    ) -> None:
        self.waste = waste_tracker or TurnWasteTracker()
        self.compactor_hook = compactor_hook
        self.spill = spill
        self.degraded = False
        self.state = EnforcementState()
        self.transitions: List[Dict[str, Any]] = []
        self._compacted_window = False

    def _maintain_context(
        self,
        work_item_id: str,
        turn_id: str,
        context_utilization: float,
        messages: Optional[List[Dict[str, Any]]],
        context_window: int,
        counter: Optional[TokenCounter],
    ) -> None:
        """Issue #293: auto-run the library-level maintenance helpers inside
        the engine's own entry point — 90% hard evict on the caller's message
        list (mutated in place) and spill retention pruning. Absent args are
        a no-op; nothing here guesses when the data is not provided."""
        if (
            messages is not None
            and context_window > 0
            and context_utilization >= HARD_EVICT_UTILIZATION
        ):
            new_messages, stats = hard_evict_at_90(messages, context_window, counter)
            if stats["evicted"]:
                messages[:] = new_messages
                stats["work_item_id"] = work_item_id
                stats["turn_id"] = turn_id
                self.transitions.append(
                    {
                        "policy_transition": "HARD_EVICT",
                        "work_item_id": work_item_id,
                        "turn_id": turn_id,
                        "stats": stats,
                    }
                )
                logger.info(
                    "enforced HARD_EVICT task=%s turn=%s evicted=%d",
                    work_item_id,
                    turn_id,
                    stats["evicted"],
                )
        if self.spill is not None:
            pruned = self.spill.prune()
            if pruned:
                logger.info(
                    "enforced spill prune task=%s turn=%s pruned=%d", work_item_id, turn_id, pruned
                )

    def mark_window_boundary(self) -> None:
        """issue #385: consumer-side explicit window boundary — call after
        compaction/degradation completes outside observe() so the next window
        can propose WARN_COMPACT again. Automatic re-arm (utilization drop
        below the 70% trigger) covers the in-observe compaction path."""
        self._compacted_window = False

    def observe(
        self,
        work_item_id: str,
        turn_id: str,
        context_utilization: float,
        waste_ratio: float = 0.0,
        limit_hit: bool = False,
        has_effective_diff: bool = True,
        error_signature: str = "",
        messages: Optional[List[Dict[str, Any]]] = None,
        context_window: int = 0,
        counter: Optional[TokenCounter] = None,
    ) -> Optional[Dict[str, Any]]:
        """Record one observation turn, run context maintenance (issue #293:
        90% hard evict + spill prune when wired), and execute the proposed
        transition."""
        self._maintain_context(
            work_item_id, turn_id, context_utilization, messages, context_window, counter
        )
        repeated = (
            self.waste.record_error(work_item_id, turn_id, error_signature)
            if error_signature
            else 0
        )
        if self._compacted_window and context_utilization < WARN_COMPACT_UTILIZATION:
            # issue #385: utilization dropping below the 70% trigger after a
            # WARN_COMPACT is evidence a fresh window opened (compaction ran);
            # re-arm so the new window can be maintained when it grows again.
            self._compacted_window = False
            logger.info(
                "enforcement window re-armed task=%s turn=%s util=%.3f",
                work_item_id,
                turn_id,
                context_utilization,
            )
        proposal = propose_policy_transition(
            context_utilization=context_utilization,
            repeated_error_count=repeated,
            has_effective_diff=has_effective_diff,
            waste_ratio=waste_ratio,
            limit_hit=limit_hit,
            compacted_this_window=self._compacted_window,
        )
        if proposal is None:
            return None
        proposal["work_item_id"] = work_item_id
        proposal["turn_id"] = turn_id
        self.transitions.append(proposal)
        action = proposal["policy_transition"]
        if action == "WARN_COMPACT":
            self._compacted_window = True
            if self.compactor_hook is not None:
                self.compactor_hook("warning")
            logger.info("enforced WARN_COMPACT task=%s turn=%s", work_item_id, turn_id)
        elif action == "DEGRADE":
            self.degraded = True
            logger.warning("enforced DEGRADE task=%s turn=%s", work_item_id, turn_id)
        elif action == "CIRCUIT_BREAK":
            self.state.broken = True
            self.state.reason = proposal["reason"]
            logger.error("enforced CIRCUIT_BREAK task=%s turn=%s", work_item_id, turn_id)
        return proposal

    def preserve_partial(self, result: Dict[str, Any]) -> None:
        self.state.partial_results.append(result)

    def may_call_model(self) -> tuple[bool, str]:
        """Gate checked BEFORE every model call: a circuit break stops
        here, cloud escalation is never offered to bypass the cap."""
        if self.state.broken:
            return False, self.state.reason
        return True, ""

    def request_cloud_escalation(self) -> bool:
        # Stage 2a hard rule: a break never auto-escalates to cloud.
        logger.warning("cloud escalation refused: circuit break is active or cap is binding")
        return False
