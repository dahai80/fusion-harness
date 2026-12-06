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
    length are preserved (KV prefix stays valid); unavailable tools get
    x-fusion-masked=true instead of being removed."""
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
            parts.append("%s=%s" % (name, tool.get("schema_json", "")))
        for msg in req.get("history") or []:
            parts.append("%s:%s" % (msg.get("role", ""), msg.get("content", "")))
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


__all__ = [
    "assert_stable_prefix",
    "check_append_only",
    "mask_tools",
    "prefix_regression_report",
    "ToolAvailabilityState",
]
