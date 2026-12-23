"""KV-cache discipline layer (issue #29, P7).

KV-cache hit rate is the top production cost/latency metric for agent
workloads (Manus engineering blog 2025-07-18: input:output ~100:1, 10x
cached-vs-uncached price gap). Three kernel guards:

- Stable prefix: harness prompt builders must produce byte-identical
  prefixes across turns — no volatile content (timestamps, request ids)
  before cacheable content. `assert_stable_prefix` flags violations.
- Append-only context: context mutation prefers appends; rewrites happen
  only at explicit compaction boundaries. `check_append_only` verifies.
- Mask, don't remove: mid-task tool availability changes are expressed as
  masking flags on an UNCHANGED schema list, never by add/remove — dynamic
  tool-list mutation invalidates the KV prefix and induces schema
  violations.
"""

import json
import logging
from typing import Any, Dict, List, Sequence

logger = logging.getLogger(__name__)


def assert_stable_prefix(turn_prompts: Sequence[str]) -> List[int]:
    """Return indexes of turns whose prompt does not extend the first
    turn's prefix byte-identically (empty list = all stable)."""
    if not turn_prompts:
        return []
    first = turn_prompts[0]
    unstable = [
        i
        for i, prompt in enumerate(turn_prompts)
        if not prompt.startswith(first[: len(prompt)]) or len(prompt) < len(first)
    ]
    if unstable:
        logger.warning("unstable prompt prefix detected turns=%s", unstable)
    return unstable


def check_append_only(
    before: List[Dict[str, Any]], after: List[Dict[str, Any]], compaction: bool = False
) -> bool:
    """True when `after` is `before` + appended messages. Rewrites are only
    permitted when compaction=True (explicit compaction boundary)."""
    if len(after) < len(before):
        if compaction:
            logger.info("context shrink allowed at compaction boundary")
            return True
        logger.warning("context shrank outside compaction boundary")
        return False
    prefix_ok = all(before[i] == after[i] for i in range(len(before)))
    if not prefix_ok:
        logger.warning("context prefix mutated outside compaction boundary")
    return prefix_ok


def mask_tools(tools: List[Dict[str, Any]], available: Sequence[str]) -> List[Dict[str, Any]]:
    """Express tool availability as a mask on an unchanged list: order and
    length are preserved; unavailable tools get x-fusion-masked=true
    instead of being removed. Note: the mask flag itself changes the
    serialized tool bytes, so an availability flip still re-prefills the
    KV cache from that tool's position — a smaller break than removal,
    not zero."""
    available_set = set(available)
    masked = []
    for tool in tools:
        entry = dict(tool)
        name = entry.get("name") or entry.get("function", {}).get("name") or ""
        entry["x-fusion-masked"] = name not in available_set
        masked.append(entry)
    removed = sum(1 for t in masked if t["x-fusion-masked"])
    logger.info("tool mask applied total=%d masked=%d", len(masked), removed)
    return masked


class ToolAvailabilityState:
    """State-machine driven availability: transitions are explicit steps,
    masking is derived — the tool list itself is never mutated."""

    def __init__(self, tools: List[Dict[str, Any]], initial: Sequence[str]) -> None:
        self._tools = tools
        self._available = set(initial)
        self._history: List[set] = [set(initial)]

    def transition(self, available: Sequence[str]) -> None:
        self._available = set(available)
        self._history.append(set(available))
        logger.info(
            "tool availability transitioned available=%d history=%d",
            len(self._available),
            len(self._history),
        )

    def masked(self) -> List[Dict[str, Any]]:
        return mask_tools(self._tools, self._available)

    @property
    def available(self) -> set:
        return set(self._available)


def prefix_regression_report(
    turn_requests: Sequence[Dict[str, Any]],
    tool_defs: Sequence[Dict[str, Any]],
    invoked_tools: Sequence[str],
) -> Dict[str, Any]:
    """Meta-test oracle (issue #235, HarnessTax arXiv 2612.05657): replay a
    multi-turn session's provider-bound requests and report cache-tax
    violations. Each request is a dict {system, tools, history} where
    `system` is the system-prompt string, `tools` the ordered tool
    definitions sent that turn, and `history` the retained message list.

    Checks, per turn N > 0:
    - the rendered prefix (system + tool schemas + history) is a strict
      byte-stable prefix-extension of turn N-1's (no mid-sequence edits,
      no reordering — rewriting prompt prefixes invalidates KV-caches,
      git-harness arXiv 2611.40368);
    - tool definitions present in `tool_defs` but never invoked across
      the session are listed as tax candidates (harnesses re-send
      definitions the model never calls).

    Deterministic, pure stdlib, zero model calls. Returns
    {unstable_turns, unstable_reasons, unused_tool_defs, masked_ok}.
    """

    def _render(req: Dict[str, Any]) -> str:
        tools = req.get("tools") or tool_defs
        parts = [str(req.get("system", ""))]
        for tool in tools:
            name = tool.get("name") or tool.get("function", {}).get("name") or ""
            # Issue #357: canonical full-dict serialization instead of the
            # single schema_json lookup — real provider shapes (OpenAI
            # function.parameters, MCP inputSchema) carry the schema in
            # other keys, and a key-shape miss rendered an empty schema so
            # mid-session tool mutations were invisible to the oracle.
            parts.append("%s=%s" % (name, json.dumps(tool, sort_keys=True)))
        for msg in req.get("history") or []:
            # Issue #397: role+content alone is blind to provider-bound
            # fields — tool_calls added/rewritten on an EARLIER assistant
            # message, or reasoning_content edits, change the request bytes
            # without changing the rendered prefix. Serialize the full
            # message canonically (same discipline as #357 for tools).
            parts.append(json.dumps(msg, sort_keys=True, default=str))
        return "\n".join(parts)

    unstable_turns: List[int] = []
    unstable_reasons: List[str] = []
    prev = _render(turn_requests[0]) if turn_requests else ""
    for i, req in enumerate(turn_requests):
        cur = _render(req)
        if i == 0:
            prev = cur
            continue
        if not cur.startswith(prev):
            cut = next(
                (k for k in range(min(len(cur), len(prev))) if cur[k] != prev[k]),
                min(len(cur), len(prev)),
            )
            unstable_turns.append(i)
            unstable_reasons.append(
                "turn %d rewrote prefix at byte %d (prev len %d, cur len %d)"
                % (i, cut, len(prev), len(cur))
            )
            logger.warning("cache prefix regression turn=%d byte=%d", i, cut)
        prev = cur
    invoked = set(invoked_tools)
    unused = [
        (t.get("name") or t.get("function", {}).get("name") or "")
        for t in tool_defs
        if (t.get("name") or t.get("function", {}).get("name") or "") not in invoked
    ]
    if unused:
        logger.info("unused tool definitions (tax candidates): %s", unused)
    return {
        "unstable_turns": unstable_turns,
        "unstable_reasons": unstable_reasons,
        "unused_tool_defs": unused,
        "masked_ok": not unstable_turns,
    }


DEFAULT_CHARS_PER_TOKEN = 4


def estimate_context_tokens(
    messages: Sequence[Dict[str, Any]], chars_per_token: int = DEFAULT_CHARS_PER_TOKEN
) -> int:
    """Deterministic token estimate over message contents (incl. tool-call
    arguments); chars/4 heuristic, no tokenizer dependency."""
    chars = 0
    for msg in messages:
        content = msg.get("content") or ""
        chars += len(content if isinstance(content, str) else str(content))
        for tc in msg.get("tool_calls") or []:
            fn = tc.get("function", {})
            chars += len(str(fn.get("name", ""))) + len(str(fn.get("arguments", "")))
    return chars // chars_per_token if chars_per_token > 0 else chars


def compaction_placement_report(
    before: List[Dict[str, Any]],
    after: List[Dict[str, Any]],
    chars_per_token: int = DEFAULT_CHARS_PER_TOKEN,
) -> Dict[str, Any]:
    """Cache-aware compaction-placement check (issue #254, arXiv 2610.28577):
    a compaction that rewrites a MIDDLE segment of a cached trajectory
    invalidates the KV cache for every later turn even when content survives —
    token savings get repaid as full recomputation. Suffix-local compaction
    keeps the cached head byte-identical and replaces the tail with fresh
    (non-original) content; only the unavoidable re-prefill of the new tail
    remains.

    Suffix-local iff, after the common message prefix, `after` contains NO
    verbatim original message from the rewritten zone — splicing kept recent
    rounds or retained excerpts after the rewrite point shifts their positions
    and re-poisons their cache exactly like a rewrite, so it is flagged as a
    mid-prefix rewrite with its invalidation cost. Deterministic, pure stdlib.
    Returns placement flags plus the paired cost report: token_savings
    (context-size reduction) alongside invalidation_tokens (original tokens
    whose cached KV is destroyed) and net_savings — the compactor cannot claim
    savings repaid as recompute.
    """
    k = 0
    while k < len(before) and k < len(after) and before[k] == after[k]:
        k += 1
    s = 0
    while (
        s < len(before) - k
        and s < len(after) - k
        and before[len(before) - 1 - s] == after[len(after) - 1 - s]
    ):
        s += 1
    # Issue #471: str(m) is dict-insertion-order sensitive — a verbatim
    # original spliced back with rebuilt key order evaded the check and
    # produced a false cache_ok verdict. Canonical content identity,
    # same discipline as #357/#397 rendering fixes.
    original_tail_keys = {json.dumps(m, sort_keys=True, default=str) for m in before[k:]}
    mid_rewrite = any(
        json.dumps(m, sort_keys=True, default=str) in original_tail_keys for m in after[k:]
    )
    suffix_local = not mid_rewrite
    before_tokens = estimate_context_tokens(before, chars_per_token)
    after_tokens = estimate_context_tokens(after, chars_per_token)
    head_tokens = estimate_context_tokens(before[:k], chars_per_token)
    savings = before_tokens - after_tokens
    invalidation = before_tokens - head_tokens
    report = {
        "prefix_intact_msgs": k,
        "suffix_kept_msgs": s,
        "rewrite_start": k,
        "suffix_local": suffix_local,
        "mid_prefix_rewrite": mid_rewrite,
        "original_tokens": before_tokens,
        "compacted_tokens": after_tokens,
        "token_savings": savings,
        "invalidation_tokens": invalidation,
        "net_savings": savings - invalidation,
        "cache_ok": suffix_local,
    }
    if mid_rewrite:
        logger.warning(
            "mid-prefix compaction rewrite start=%d invalidation=%dtok savings=%dtok",
            k,
            invalidation,
            savings,
        )
    else:
        logger.info(
            "suffix-local compaction start=%d invalidation=%dtok savings=%dtok",
            k,
            invalidation,
            savings,
        )
    return report


class CompactionPlacementTracker:
    """Per-session compaction boundary log (issue #254): records where each
    compaction landed and validates suffix-locality on every placement
    check. A mid-prefix rewrite — any original message spliced after the
    rewrite point — is logged as a warning and flagged in the report, never
    silently repaired."""

    def __init__(self, chars_per_token: int = DEFAULT_CHARS_PER_TOKEN) -> None:
        self._chars_per_token = chars_per_token
        self._boundaries: Dict[str, List[Dict[str, Any]]] = {}

    def record(self, session_id: str, rewrite_start: int, total_msgs: int) -> None:
        self._boundaries.setdefault(session_id, []).append(
            {"rewrite_start": rewrite_start, "total_msgs": total_msgs}
        )
        logger.info(
            "compaction boundary recorded session=%s start=%d total=%d",
            session_id,
            rewrite_start,
            total_msgs,
        )

    def boundaries(self, session_id: str) -> List[Dict[str, Any]]:
        return list(self._boundaries.get(session_id, []))

    def check(
        self, session_id: str, before: List[Dict[str, Any]], after: List[Dict[str, Any]]
    ) -> Dict[str, Any]:
        report = compaction_placement_report(before, after, self._chars_per_token)
        report["session"] = session_id
        report["boundaries"] = self.boundaries(session_id)
        self.record(session_id, report["rewrite_start"], len(before))
        return report


__all__ = [
    "assert_stable_prefix",
    "check_append_only",
    "mask_tools",
    "prefix_regression_report",
    "estimate_context_tokens",
    "compaction_placement_report",
    "CompactionPlacementTracker",
    "DEFAULT_CHARS_PER_TOKEN",
    "ToolAvailabilityState",
]
