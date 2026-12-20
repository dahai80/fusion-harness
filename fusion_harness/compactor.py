# Canonical kernel module lives here; agent_runtime imports via shim (#357).
from __future__ import annotations

import asyncio
import logging
import os
import re
from dataclasses import dataclass, field
from typing import Any

from fusion_harness.tokens import HeuristicTokenCounter, TokenCounter, count_messages

logger = logging.getLogger(__name__)

# Issue #88: refusal-prone phrasings observed on compaction prompts (Goose
# v1.58.1/v1.60.1 — models read summarization framing as a policy-bound
# "distillation" request). Matched case-insensitively against the summary
# output; a hit routes to the reworded-retry branch.
_REFUSAL_PATTERNS = [
    re.compile(r"\bi (?:can'?t|cannot|won'?t|will not|am unable|'m unable)\b"),
    re.compile(r"\bunable to (?:comply|assist|help|summar|process)\b"),
    re.compile(r"\bcannot (?:assist|help|comply|summar)"),
    re.compile(r"\bagainst my (?:guidelines|policies|principles)\b"),
    re.compile(r"\bi (?:must )?(?:decline|refuse)\b"),
    re.compile(r"\bnot (?:able|allowed) to (?:assist|help|summar)\b"),
]

_RETENTION_HEADER = "[Retention List]"
_PINNED_GOAL_HEADER = "[Pinned task goal]"
_CLEARED_STUB_PREFIX = "[tool result cleared:"
# Compaction provenance (arXiv 2611.32194): a compactor-written summary is
# attacker-influenced text — quotations of the user, documents and injected
# content read as the speaker's own words downstream. Every summary message
# the compactor emits carries this unforgeable provenance field so
# authorization layers can treat it as data, never as user intent.
PROVENANCE_KEY = "provenance"
PROVENANCE_COMPACTION_SUMMARY = "compaction-summary"


def _tagged_summary(summary: str) -> dict:
    return {
        "role": "system",
        "content": summary,
        PROVENANCE_KEY: PROVENANCE_COMPACTION_SUMMARY,
    }


# Source-guard scoring (arXiv 2610.20927): a summary line is "supported" when
# enough of its content tokens also occur in the history being summarized.
# Identifier-style words (len>=3) plus CJK 2-gram shingles form the token
# space; 0.5 support is generous for grounded paraphrases, while a line the
# model invented (no paths, no identifiers, no quoted facts) scores near 0.
_SOURCE_GUARD_MIN_SUPPORT = 0.5
_SOURCE_WORD_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]{2,}")
_SOURCE_CJK_RE = re.compile(r"[一-鿿]+")
# arXiv 2608.11242 (CONPACT): compactors retain only 17% of user-issued side
# constraints and the loss is silent. Keyword matching ("constraint") misses
# imperative phrasing, so user-message imperatives are captured into the
# verbatim constraints bucket as well. English + Chinese imperative markers.
_SC_IMPERATIVE_RE = re.compile(
    r"\b(?:must(?:n'?t| not)?|should(?:n'?t| not)?|never|always|do not|don'?t|"
    r"cannot|forbidden|required)\b|(?:必须|不要|不得|禁止|永远|一定要|请勿)",
    re.IGNORECASE,
)


@dataclass
class RetentionList:
    todos: list[str] = field(default_factory=list)
    interfaces: list[str] = field(default_factory=list)
    constraints: list[str] = field(default_factory=list)
    active_tasks: list[str] = field(default_factory=list)

    @classmethod
    def from_messages(cls, messages: list[dict], max_per_section: int = 20) -> RetentionList:
        rl = cls()
        for m in messages:
            content = m.get("content") or ""
            if not isinstance(content, str):
                content = str(content)
            for raw in content.splitlines():
                line = raw.strip()
                if not line or len(line) > 200:
                    continue
                if "TODO" in line or "待办" in line:
                    rl._add(rl.todos, line, max_per_section)
                if re.match(r"^\s*(async def |def |class )\w+", line) or "接口" in line:
                    rl._add(rl.interfaces, line, max_per_section)
                if "constraint" in line.lower() or "约束" in line:
                    rl._add(rl.constraints, line, max_per_section)
                # CONPACT: user imperative rules are side constraints even
                # without the keyword — keep them verbatim.
                if m.get("role") == "user" and _SC_IMPERATIVE_RE.search(line):
                    rl._add(rl.constraints, line, max_per_section)
                if line.startswith("[segment file="):
                    rl._add(rl.constraints, line, max_per_section)
                if "pending" in line.lower() or "in_progress" in line or "进行中" in line:
                    rl._add(rl.active_tasks, line, max_per_section)
        logger.info(
            "retention extracted todos=%d interfaces=%d constraints=%d tasks=%d",
            len(rl.todos),
            len(rl.interfaces),
            len(rl.constraints),
            len(rl.active_tasks),
        )
        return rl

    def _add(self, bucket: list[str], item: str, cap: int) -> None:
        if len(bucket) < cap and item not in bucket:
            bucket.append(item)

    def non_empty(self) -> bool:
        return bool(self.todos or self.interfaces or self.constraints or self.active_tasks)

    def render(self) -> str:
        lines = [f"{_RETENTION_HEADER} (kept verbatim across compaction)"]
        if self.todos:
            lines.append("TODOs: " + "; ".join(self.todos))
        if self.interfaces:
            lines.append("Interfaces: " + "; ".join(self.interfaces))
        if self.constraints:
            lines.append("Constraints: " + "; ".join(self.constraints))
        if self.active_tasks:
            lines.append("Active tasks: " + "; ".join(self.active_tasks))
        return "\n".join(lines)


@dataclass
class CompactionConfig:
    context_window: int = 32768
    warning_buffer: int = 3000
    error_buffer: int = 2000
    manual_buffer: int = 500
    # Micro-compact level (#micro): tokens past this buffer (but below the
    # warning threshold) run the cheap reclaim stages only — tool-result
    # head/tail truncation + old-round clearing — and skip summarization,
    # retention/anchor injection entirely. Defers the expensive summarize
    # pass; 0 disables the level.
    micro_buffer: int = 8000
    keep_recent_rounds: int = 3
    tool_result_head: int = 200
    tool_result_tail: int = 100
    tool_result_max_lines: int = 50
    retention_max_per_section: int = 20
    token_counter: TokenCounter | None = None
    clear_tool_results: bool = True
    pin_task_goal: bool = True
    cache_advisor: Any = None
    # Issue #122: threshold-triggered compaction policy. Industry practice
    # converges on triggering at ~80-92% of the context window. None (the
    # default) keeps compaction consumer-invoked — no behavior change unless
    # the consumer opts in.
    trigger_ratio: float | None = None
    # Issue #131: optional post-compaction validation hook. Called after
    # compaction with (compacted_messages, original_token_count); may return
    # bool or (bool, verdict_str). Failure (exception or falsy) logs a
    # warning and emits `compaction_validated` — it never gates or reverts
    # the compaction (upgrade, not dependency). None = zero behavior change.
    validator: Any = None
    # Issue #257: compaction summarizer defaults to the deterministic local
    # extractor — a gateway-wired cloud call inside a token-saving mechanism
    # breaks both the cost model and the local-first guarantee. "llm" is an
    # explicit opt-in (or FUSION_COMPACT_LLM=1).
    llm_summarizer: str = "deterministic"
    # Issue #257: hard cap on tokens one compact() may spend on LLM
    # summarization (prompt + completion, heuristic-counted). Exceed ->
    # deterministic fallback for the remainder of the compaction.
    llm_token_budget: int = 2000
    # Issue #190: optional replacement for the hardcoded instruction sentence
    # of the MLX compaction summary prompt. Consumers that run the prompt
    # evolution loop (evolve_prompt + oracle_score, contract section 47) can
    # install a gated, kept prompt here. None (the default) keeps the
    # canonical prompt byte-for-byte — evolution is an opt-in upgrade.
    summary_instructions: str | None = None
    # arXiv 2610.20927 (SJC): 83% of failed post-compaction runs execute an
    # action from a summary entry that no environment output supports. When
    # True (default), LLM summary lines are scored for source support against
    # the history being summarized and unsupported lines are dropped (counted
    # in failure_stats["source_guard_dropped"]). False restores pass-through.
    summary_source_guard: bool = True

    def __post_init__(self) -> None:
        if self.trigger_ratio is not None and not 0.0 < self.trigger_ratio <= 1.0:
            raise ValueError(
                "trigger_ratio must be in (0.0, 1.0] or None: %r" % (self.trigger_ratio,)
            )

    def trigger_threshold(self) -> int | None:
        """Absolute token threshold implied by trigger_ratio; None = off."""
        if self.trigger_ratio is None:
            return None
        return int(self.context_window * self.trigger_ratio)

    def should_auto_compact(self, tokens: int) -> bool:
        """Single policy consult for LLMFunnel/sidecar: True when the token
        count crosses the trigger threshold. Always False while disabled."""
        threshold = self.trigger_threshold()
        if threshold is None:
            return False
        return tokens >= threshold

    def warning_threshold(self) -> int:
        return self.context_window - self.warning_buffer

    def error_threshold(self) -> int:
        return self.context_window - self.error_buffer

    def manual_threshold(self) -> int:
        return self.context_window - self.manual_buffer

    def micro_threshold(self) -> int:
        return self.context_window - self.micro_buffer


ANCHOR_TAG = "[Task anchor"


def build_anchor_block(messages: list[dict], direction: str | None = None) -> str | None:
    """Verbatim task/direction anchor for compaction outputs (issue #236,
    arXiv 2611.38421): a summarizing compactor made agents abandon their
    pre-compaction solution direction; a transparent compaction that
    preserves it continues it significantly more often. The block copies
    the transcript's task statement (first user message) and current
    solution direction BYTE-IDENTICAL — never paraphrased, never
    summarized. `direction` overrides the default (last user message) so
    consumers that know the operative direction explicitly can pin it.
    Returns None when no user content exists (nothing to anchor)."""
    users = [
        str(m.get("content") or "")
        for m in messages
        if m.get("role") == "user" and str(m.get("content") or "").strip()
    ]
    if not users:
        return None
    parts = [ANCHOR_TAG + " — verbatim, never paraphrase]", users[0]]
    tail = str(direction or "").strip() or (users[-1] if len(users) > 1 else "")
    if tail:
        parts.append("[Current direction — verbatim]")
        parts.append(tail)
    return "\n".join(parts)


class Compactor:
    def __init__(
        self,
        config: CompactionConfig | None = None,
        llm_gateway=None,
        memory_engine=None,
        lifecycle_bus=None,
        hooks=None,
        archive=None,
        budget=None,
    ):
        self.config = config or CompactionConfig()
        self.llm_gateway = llm_gateway
        # Issue #257: optional budget object (record_usage(prompt, completion)
        # protocol, same as LLMFunnel wires) — opted-in LLM compaction spend
        # is metered like every other call.
        self.budget = budget
        self.memory_engine = memory_engine
        self.lifecycle_bus = lifecycle_bus
        self.hooks = hooks
        # Compaction v2 (issue #52): optional immutable base archive —
        # evicted content is appended there and cited by resolvable link;
        # the archive is never mutated by compaction, only appended to.
        self.archive = archive
        # Issue #88: refusal/empty-output telemetry for the LLM compaction
        # path — consumable by the A/B gate as a failure rate.
        self.failure_stats = {
            "llm_calls": 0,
            "refusals": 0,
            "empties": 0,
            "retries": 0,
            "fallbacks": 0,
        }
        self._counter = self.config.token_counter or HeuristicTokenCounter()
        # Issue #257: per-compaction LLM spend, reset at each compact() entry.
        self._compaction_llm_spend = {"in_tokens": 0, "out_tokens": 0}
        self._compaction_mode = "deterministic"
        # Issue #315: agent-authored durable memory — pinned segments that survive
        # all compaction paths. Session-scoped; injected as system segments at
        # the head of the context window before every compaction.
        self._durable_memories: dict[str, str] = {}

    def remember_durable(self, key: str, content: str) -> None:
        """Issue #315: agent marks a piece of context as durable — it survives
        all compaction paths and appears as a system segment in every subsequent
        prompt. Session-scoped; use MemoryBridge for cross-session persistence."""
        self._durable_memories[key] = content
        logger.info("durable memory stored: key=%s len=%d", key, len(content))

    def forget_durable(self, key: str) -> bool:
        """Issue #315: remove a durable memory by key. Returns True if it existed."""
        return self._durable_memories.pop(key, None) is not None

    def durable_memories(self) -> dict[str, str]:
        """Issue #315: introspection — list all durable memories."""
        return dict(self._durable_memories)

    def _durable_system_segments(self) -> list[dict]:
        """Issue #315: durable memories as system segments (survive compaction)."""
        if not self._durable_memories:
            return []
        return [
            {"role": "system", "content": f"[Durable memory: {key}] {content}"}
            for key, content in self._durable_memories.items()
        ]

    def _inject_durable_memories(self, messages: list[dict]) -> list[dict]:
        """Issue #315: inject durable memories at the head of the context window
        (after any existing system messages, before the first user message)."""
        segments = self._durable_system_segments()
        if not segments:
            return messages
        # find the insertion point: after the last system message
        insert_at = 0
        for i, m in enumerate(messages):
            if m.get("role") == "system":
                insert_at = i + 1
            else:
                break
        # skip segments already present (idempotent injection)
        existing = {str(m.get("content") or "") for m in messages if m.get("role") == "system"}
        new_segments = [s for s in segments if s["content"] not in existing]
        if not new_segments:
            return messages
        return messages[:insert_at] + new_segments + messages[insert_at:]

    def _persist_summary(self, summary: str, original_count: int) -> None:
        if self.memory_engine is None or not summary:
            return
        try:
            self.memory_engine.store_summary(
                summary, scope="compaction", original_count=original_count
            )
            logger.info("persisted compaction summary orig_count=%d", original_count)
        except Exception as exc:
            logger.warning("failed to persist compaction summary: %s", exc)

    def estimate_tokens(self, messages: list[dict]) -> int:
        return count_messages(messages, self._counter)

    def summarize_messages(self, messages: list[dict]) -> str:
        # N12: public summarizer for fork summary-resume (deterministic
        # extraction, same path as hard compaction).
        return self._summarize(messages)

    def should_compact(self, messages: list[dict]) -> str:
        tokens = self.estimate_tokens(messages)
        # Issue #359: the manual tier is the most severe (manual_buffer is
        # the smallest), so it must be checked FIRST — checking error
        # before it made "manual" unreachable dead code, since any count
        # reaching manual_threshold had already returned "error".
        if tokens >= self.config.manual_threshold():
            return "manual"
        if tokens >= self.config.error_threshold():
            return "error"
        if tokens >= self.config.warning_threshold():
            return "warning"
        micro_thresh = self.config.micro_threshold()
        if (
            self.config.micro_buffer > 0
            # The level is only meaningful below the warning tier: a buffer
            # at or above the window (or above warning_buffer) would fire on
            # tiny conversations or never at all — treat both as disabled.
            and 0 < micro_thresh < self.config.warning_threshold()
            and tokens >= micro_thresh
        ):
            return "micro"
        return "none"

    async def compact_async(self, messages: list[dict], level: str = "warning") -> list[dict]:
        # A5: summarization runs on the local MLX server when a gateway is
        # wired. The sync pipeline is offloaded to a thread so the event loop
        # stays free; any failure degrades to the deterministic extractor.
        if (
            self.llm_gateway is not None
            and level != "none"
            and self._mlx_enabled()
            and self._llm_opted_in()
        ):
            return await asyncio.to_thread(self._compact_blocking, messages, level)
        return self.compact(messages, level)

    def _llm_opted_in(self) -> bool:
        """Issue #257: LLM summarization runs only on explicit opt-in —
        config llm_summarizer="llm" or FUSION_COMPACT_LLM=1. Default is the
        deterministic local extractor, never a paid gateway call."""
        if self.config.llm_summarizer == "llm":
            return True
        return os.environ.get("FUSION_COMPACT_LLM", "0").strip().lower() in (
            "1",
            "true",
            "yes",
            "on",
        )

    def _llm_budget_exhausted(self) -> bool:
        spend = self._compaction_llm_spend["in_tokens"] + self._compaction_llm_spend["out_tokens"]
        return spend >= self.config.llm_token_budget

    def _meter_llm(self, prompt: str, content: str) -> None:
        in_tok = self._counter.count_text(prompt)
        out_tok = self._counter.count_text(content)
        self._compaction_llm_spend["in_tokens"] += in_tok
        self._compaction_llm_spend["out_tokens"] += out_tok
        if self.budget is not None:
            try:
                self.budget.record_usage(in_tok, out_tok)
            except TypeError:
                logger.warning(
                    "compaction budget protocol mismatch: expected record_usage(prompt, completion)"
                )
            except Exception as exc:
                logger.warning("compaction budget record_usage failed: %s", exc)

    @staticmethod
    def _mlx_enabled() -> bool:
        return os.environ.get("FUSION_COMPACT_MLX", "1").strip().lower() not in (
            "0",
            "false",
            "no",
            "off",
        )

    def _compact_blocking(self, messages: list[dict], level: str) -> list[dict]:
        return self.compact(messages, level, summarize=self._summarize_via_mlx)

    def _summarize_via_mlx(self, messages: list[dict], hard: bool = False) -> str:
        # Issue #88: a model refusal or empty output on the compaction call
        # must never propagate into state. Path: detect -> retry once with a
        # reworded prompt -> degraded deterministic fallback, with the whole
        # branch counted in failure_stats for the A/B gate.
        self.failure_stats["llm_calls"] += 1
        self._compaction_mode = "llm"
        # Issue #429: the retry gate must use a per-call counter, not the
        # lifetime failure_stats["retries"] telemetry counter — otherwise
        # the first successful refusal+retry pins retries==1 forever and
        # every later refusal skips the retry branch for the process
        # lifetime. max_retries is a per-call budget; failure_stats
        # remains lifetime telemetry.
        max_retries = self.failure_stats.get("max_retries", 1)
        call_retries = 0
        try:
            if self._llm_budget_exhausted():
                self.failure_stats["fallbacks"] += 1
                logger.warning("compaction llm token budget exhausted, deterministic fallback")
                return self._summarize(messages, hard)
            prompt = self._summary_prompt(messages, hard)
            content = self._mlx_chat(prompt)
            self._meter_llm(prompt, content)
            reason = self._classify_summary_failure(content)
            if reason and call_retries < max_retries:
                logger.warning("mlx compaction summary %s, retrying with reworded prompt", reason)
                self.failure_stats[reason] += 1
                self.failure_stats["retries"] += 1
                call_retries += 1
                if self._llm_budget_exhausted():
                    self.failure_stats["fallbacks"] += 1
                    logger.warning(
                        "compaction llm token budget exhausted before retry, deterministic fallback"
                    )
                    return self._summarize(messages, hard)
                prompt = self._reworded_summary_prompt(messages, hard)
                content = self._mlx_chat(prompt)
                self._meter_llm(prompt, content)
                reason = self._classify_summary_failure(content)
            if reason:
                self.failure_stats[reason] += 1
                self.failure_stats["fallbacks"] += 1
                self._emit_lifecycle(
                    "compaction_fallback",
                    {"reason": reason, "retried": self.failure_stats["retries"] > 0},
                )
                logger.warning(
                    "mlx compaction summary %s after retry, degraded deterministic fallback",
                    reason,
                )
                return self._summarize(messages, hard)
            logger.info("compaction summary via local mlx chars=%d", len(content))
            guarded = self._source_guard(content, messages)
            return "[Compacted prior context]\n" + guarded
        except Exception as exc:
            self.failure_stats["fallbacks"] += 1
            self._emit_lifecycle(
                "compaction_fallback", {"reason": "exception", "error": str(exc)[:200]}
            )
            logger.warning("mlx compaction summary failed, deterministic fallback: %s", exc)
            return self._summarize(messages, hard)

    @staticmethod
    def _source_tokens(text: str) -> set:
        tokens = {t.lower() for t in _SOURCE_WORD_RE.findall(text)}
        for run in _SOURCE_CJK_RE.findall(text):
            for i in range(len(run) - 1):
                tokens.add(run[i : i + 2])
        return tokens

    def _source_guard(self, content: str, messages: list[dict]) -> str:
        # arXiv 2610.20927 (SJC), training-free: score every summary line for
        # support against the history being summarized; drop lines whose
        # content tokens are mostly absent (the model invented them — the
        # 83% failure mode is an agent executing an unsourced summary entry).
        # Grounded paraphrases keep support well above the 0.5 threshold
        # because file paths, identifiers and quoted facts recur verbatim.
        if not self.config.summary_source_guard or not content.strip():
            return content
        history = " ".join(str(m.get("content") or "") for m in messages if isinstance(m, dict))
        hist = self._source_tokens(history)
        kept = []
        dropped = 0
        for line in content.splitlines():
            tokens = self._source_tokens(line)
            if not tokens:
                kept.append(line)
                continue
            support = len(tokens & hist) / len(tokens)
            if support >= _SOURCE_GUARD_MIN_SUPPORT:
                kept.append(line)
                continue
            dropped += 1
            logger.warning(
                "source-guard dropped summary line (%d tokens unsupported): %s",
                len(tokens),
                line.strip()[:120],
            )
        if dropped:
            self.failure_stats["source_guard_dropped"] = (
                self.failure_stats.get("source_guard_dropped", 0) + dropped
            )
            logger.info("source-guard dropped=%d kept=%d", dropped, len(kept))
        return "\n".join(kept)

    def _mlx_chat(self, prompt: str) -> str:
        resp = asyncio.run(
            self.llm_gateway.chat(
                messages=[{"role": "user", "content": prompt}],
                model="default",
                max_tokens=400,
                temperature=0.2,
            )
        )
        content = getattr(resp, "content", "") or ""
        if not content and isinstance(resp, dict):
            content = resp.get("content", "") or ""
        return str(content).strip()

    @staticmethod
    def _classify_summary_failure(content: str) -> str:
        if not content:
            return "empties"
        # Issue #359: refusal patterns are matched per sentence, and a
        # sentence carrying forward intent ("I can't reproduce the crash
        # ... will re-run CI") is honest self-reporting, not a refusal —
        # flagging it discarded truthful summaries and burned retries.
        # "will not/never" is excluded so negated forward verbs don't
        # whitewash a genuine refusal.
        forward = re.compile(
            r"\b(?:will (?!not |never )|going to|let me|shall(?! not )|"
            r"retr(?:y|ies|ying)|re-?run(?:ning)?|re-?test(?:ing)?|"
            r"(?<!won't )(?<!will not )(?<!not )(?<!never )attempt(?:ing|ed)?|try(?:ing)?)\b"
        )
        for sentence in re.split(r"[.!?\n]+", content.lower()):
            if not sentence:
                continue
            if not any(p.search(sentence) for p in _REFUSAL_PATTERNS):
                continue
            if forward.search(sentence):
                continue
            return "refusals"
        return ""

    def failure_rate(self) -> float:
        calls = self.failure_stats["llm_calls"]
        if calls <= 0:
            return 0.0
        return round(self.failure_stats["fallbacks"] / calls, 6)

    @staticmethod
    def _reworded_summary_prompt(messages: list[dict], hard: bool) -> str:
        # Issue #88: neutral rewording for refusal-prone phrasings — the
        # Goose v1.58.1 failure was the summarization framing itself being
        # read as a distillation request and refused.
        lines = []
        for m in messages[:80]:
            role = m.get("role", "")
            content = m.get("content") or ""
            if not isinstance(content, str):
                content = str(content)
            if content:
                lines.append(f"{role}: {content[:400]}")
        body = "\n".join(lines)[:12000]
        return (
            "The text below is a logged transcript of an automated software "
            "tool. Produce plain technical notes for an internal log file: "
            "list the file paths, interface names, constraints and pending "
            "items that appear in it. Output bullet lines only.\n\n" + body
        )

    def _summary_prompt(self, messages: list[dict], hard: bool) -> str:
        lines = []
        for m in messages[:80]:
            role = m.get("role", "")
            content = m.get("content") or ""
            if not isinstance(content, str):
                content = str(content)
            if content:
                lines.append(f"{role}: {content[:400]}")
        body = "\n".join(lines)[:12000]
        instructions = getattr(self.config, "summary_instructions", None)
        if not instructions:
            instructions = (
                "Summarize this agent conversation for continuation. Keep concrete "
                "decisions, file paths, interfaces, constraints and open TODOs. "
                "Be terse, use bullet lines."
            )
        return instructions + "\n\n" + body

    def compact(
        self,
        messages: list[dict],
        level: str = "warning",
        summarize=None,
        anchor_direction: str | None = None,
    ) -> list[dict]:
        logger.info("compaction phase=1 trigger level=%s", level)
        # Issue #257: gateway-wired sync compact() routes summarization
        # through the refusal-guarded LLM path ONLY on explicit opt-in
        # (config llm_summarizer="llm" / FUSION_COMPACT_LLM=1) — the default
        # is the deterministic local extractor, never a paid call.
        self._compaction_llm_spend = {"in_tokens": 0, "out_tokens": 0}
        if (
            summarize is None
            and self._llm_opted_in()
            and self.llm_gateway is not None
            and self._mlx_enabled()
        ):
            if level in ("none", "micro"):
                logger.debug("compaction level=%s skips llm summarization", level)
            else:
                summarize = self._summarize_via_mlx
        self._compaction_mode = "deterministic"
        payload = {"level": level, "before_msgs": len(messages)}
        if level != "none":
            self._fire_compact_before(payload)
            self._emit_lifecycle("compact_before", payload)
        rl = RetentionList()
        if level not in ("none", "micro"):
            try:
                rl = RetentionList.from_messages(messages, self.config.retention_max_per_section)
            except Exception as exc:
                logger.warning("retention extraction failed: %s", exc)
            logger.info(
                "compaction phase=3 retention extracted todos=%d interfaces=%d constraints=%d tasks=%d",
                len(rl.todos),
                len(rl.interfaces),
                len(rl.constraints),
                len(rl.active_tasks),
            )
        before_tokens = self.estimate_tokens(messages)
        # Issue #359: level="none" is a true no-op — microcompact ran
        # unconditionally below, truncating tool messages even when the
        # caller asked for no compaction (the _clear_old_tool_results gate
        # two lines down already respected level, contradicting this).
        msgs = list(messages) if level == "none" else self._microcompact(list(messages))
        if self.config.clear_tool_results and level != "none":
            cleared = self._clear_old_tool_results(msgs)
            if cleared:
                logger.info("compaction phase=3b tool-result clearing cleared=%d", cleared)
        if self.estimate_tokens(msgs) >= self.config.warning_threshold():
            keep = self.config.keep_recent_rounds
            if self.config.cache_advisor is not None:
                try:
                    suggested = int(self.config.cache_advisor.suggest_keep_rounds(msgs))
                    if suggested > keep:
                        logger.info("cache advisor raises keep_rounds %d -> %d", keep, suggested)
                        keep = suggested
                except Exception as exc:
                    logger.warning("cache advisor failed, using configured keep: %s", exc)
            msgs = self._smart_truncate(msgs, summarize, keep=keep)
        if level == "error" and self.estimate_tokens(msgs) >= self.config.error_threshold():
            msgs = self._hard_compact(msgs, summarize)
        msgs = self._apply_survival_contract(messages, msgs)
        # Issue #315: durable memories survive compaction — injected as system
        # segments at the head of the context window (idempotent)
        msgs = self._inject_durable_memories(msgs)
        logger.info(
            "compaction phase=4 drop before_msgs=%d after_msgs=%d before_tok=%d",
            len(messages),
            len(msgs),
            before_tokens,
        )
        if level not in ("none", "micro") and rl.non_empty():
            msgs = self._inject_retention(msgs, rl)
            logger.info("compaction phase=5 retention injected")
        if level not in ("none", "micro"):
            anchor = build_anchor_block(messages, direction=anchor_direction)
            if anchor is not None and not any(
                str(m.get("content") or "").startswith(ANCHOR_TAG) for m in msgs
            ):
                lead = 0
                while lead < len(msgs) and msgs[lead].get("role") == "system":
                    lead += 1
                msgs = msgs[:lead] + [{"role": "system", "content": anchor}] + msgs[lead:]
                logger.info("compaction anchor injected at=%d chars=%d", lead, len(anchor))
        # Issue #359: measure after retention + anchor injection — measuring
        # earlier under-reported the context actually sent by the size of
        # the injected system blocks.
        after_tokens = self.estimate_tokens(msgs)
        logger.info(
            "compact level=%s before_msgs=%d after_msgs=%d before_tok=%d after_tok=%d",
            level,
            len(messages),
            len(msgs),
            before_tokens,
            after_tokens,
        )
        if level != "none":
            self._emit_lifecycle("compact_after", {**payload, "after_msgs": len(msgs)})
        if self.config.validator is not None:
            ok, verdict = self._run_validator(msgs, before_tokens)
            self._emit_lifecycle(
                "compaction_validated",
                {
                    "ok": ok,
                    "verdict": verdict,
                    "level": level,
                    "before_tokens": before_tokens,
                    "after_tokens": after_tokens,
                },
            )
        logger.info(
            "compaction mode=%s in_tokens=%d out_tokens=%d",
            self._compaction_mode,
            self._compaction_llm_spend["in_tokens"],
            self._compaction_llm_spend["out_tokens"],
        )
        return msgs

    def _fire_compact_before(self, payload: dict) -> None:
        if self.hooks is None:
            return
        try:
            try:
                asyncio.get_running_loop()
            except RuntimeError:
                logger.debug("COMPACT_BEFORE skipped: no running event loop")
                return
            asyncio.ensure_future(self.hooks.fire("COMPACT_BEFORE", payload))
        except Exception as exc:
            logger.warning("COMPACT_BEFORE hook dispatch failed: %s", exc)

    def _run_validator(self, msgs: list[dict], before_tokens: int) -> tuple[bool, str]:
        """Issue #131: run the optional post-compaction validator. Failures
        are observational only — a validator error or falsy verdict never
        gates or reverts the compaction."""
        validator = self.config.validator
        if validator is None:
            return True, ""
        try:
            result = validator(msgs, before_tokens)
            if isinstance(result, tuple):
                ok, verdict = bool(result[0]), str(result[1])
            else:
                ok, verdict = bool(result), ""
        except Exception as exc:
            ok, verdict = False, "validator error: %s" % str(exc)[:200]
            logger.warning("post-compaction validator raised: %s", exc)
        if not ok:
            logger.warning("post-compaction validation failed verdict=%s", verdict)
        else:
            logger.info("post-compaction validation ok verdict=%s", verdict)
        return ok, verdict

    def _emit_lifecycle(self, event: str, payload: dict) -> None:
        if self.lifecycle_bus is None:
            return
        try:
            self.lifecycle_bus.emit("agent", event, payload, session_id="")
        except Exception as exc:
            logger.warning("lifecycle %s emit failed: %s", event, exc)

    def _inject_retention(self, messages: list[dict], rl: RetentionList) -> list[dict]:
        out = [
            m
            for m in messages
            if not (
                m.get("role") == "system"
                and str(m.get("content") or "").startswith(_RETENTION_HEADER)
            )
        ]
        retention_msg = {"role": "system", "content": rl.render()}
        idx = 0
        for i, m in enumerate(out):
            if m.get("role") == "system":
                idx = i + 1
            else:
                break
        logger.info("retention injected at index=%d", idx)
        return out[:idx] + [retention_msg] + out[idx:]

    def reactive_strip(self, messages: list[dict]) -> list[dict]:
        system_msgs, rest = self._partition(messages)
        if len(rest) <= 2:
            stripped = [self._truncate_tool(m) for m in rest]
        else:
            # Issue #359: the cut must respect tool-call pairing — extending
            # the tail over tool results until their assistant(tool_calls)
            # is inside the kept region, otherwise the orphaned tool
            # messages are rejected by most providers with a 400.
            keep = 2
            while keep < len(rest) and rest[-keep].get("role") == "tool":
                keep += 1
            dropped = rest[:-keep]
            keep_tail = rest[-keep:]
            if dropped:
                summary = self._summarize(dropped)
                self._persist_summary(summary, len(dropped))
                stripped = [_tagged_summary(summary)] + [self._truncate_tool(m) for m in keep_tail]
            else:
                stripped = [self._truncate_tool(m) for m in rest]
        logger.info(
            "reactive_strip before_msgs=%d after_msgs=%d before_tok=%d after_tok=%d",
            len(messages),
            len(system_msgs) + len(stripped),
            self.estimate_tokens(messages),
            self.estimate_tokens(system_msgs + stripped),
        )
        return system_msgs + stripped

    def _microcompact(self, messages: list[dict]) -> list[dict]:
        out = []
        for m in messages:
            if m.get("role") == "tool":
                m = self._truncate_tool(m)
            out.append(m)
        return out

    def _clear_old_tool_results(self, messages: list[dict]) -> int:
        """Safest-first compaction stage (plan P1-4): collapse tool results
        in all but the most recent rounds to identity stubs, before any
        summarization runs. Returns number of cleared results."""
        _, rest = self._partition(messages)
        rounds = self._split_rounds(rest)
        keep = self.config.keep_recent_rounds
        if len(rounds) <= keep:
            return 0
        cleared = 0
        for r in rounds[: len(rounds) - keep]:
            for i, m in enumerate(r):
                if m.get("role") != "tool":
                    continue
                content = m.get("content") or ""
                if not isinstance(content, str):
                    content = str(content)
                if content.startswith(_CLEARED_STUB_PREFIX):
                    continue
                call_id = str(m.get("tool_call_id") or "")
                first_line = content.splitlines()[0] if content else ""
                citation = f"; {first_line}" if first_line.startswith("[segment file=") else ""
                link_ref = ""
                if self.archive is not None:
                    try:
                        (link,) = self.archive.append([m])
                        link_ref = f" {link}"
                    except Exception as exc:
                        logger.warning("archive append failed: %s — clearing without link", exc)
                r[i] = {
                    **m,
                    "content": f"{_CLEARED_STUB_PREFIX} id={call_id} bytes={len(content)}{citation}{link_ref}]",
                }
                cleared += 1
        if cleared:
            system, _ = self._partition(messages)
            messages[:] = system + [m for r in rounds for m in r]
            logger.info("tool-result clearing cleared=%d", cleared)
        return cleared

    def _apply_survival_contract(self, before: list[dict], after: list[dict]) -> list[dict]:
        """Survival contract (plan P1-3): pinned segments must survive any
        compaction path. System messages survive verbatim (validated, loudly
        re-inserted if degraded); the first user message is the task goal and
        is re-pinned as a system segment if it was compacted away."""
        before_system = [
            m
            for m in before
            if m.get("role") == "system"
            and not str(m.get("content") or "").startswith(_RETENTION_HEADER)
            and _PINNED_GOAL_HEADER not in str(m.get("content") or "")
        ]
        after_contents = {str(m.get("content") or "") for m in after if m.get("role") == "system"}
        for m in before_system:
            content = str(m.get("content") or "")
            if content and content not in after_contents:
                logger.error(
                    "survival contract violation: pinned system message degraded, re-inserting"
                )
                after.insert(0, dict(m))
        if not self.config.pin_task_goal:
            return after
        goal = next(
            (
                str(m.get("content") or "")
                for m in before
                if m.get("role") == "user" and m.get("content")
            ),
            "",
        )
        if not goal:
            return after
        has_goal = any(goal in str(m.get("content") or "") for m in after)
        if not has_goal:
            stub = {"role": "system", "content": f"{_PINNED_GOAL_HEADER} {goal[:500]}"}
            insert_at = 0
            for i, m in enumerate(after):
                if m.get("role") == "system":
                    insert_at = i + 1
                else:
                    break
            after = after[:insert_at] + [stub] + after[insert_at:]
            logger.info("survival contract: task goal re-pinned at index=%d", insert_at)
        return after

    def survival_manifest(self, messages: list[dict]) -> dict:
        """Report pinned segments for a session (contract introspection)."""
        system = [m for m in messages if m.get("role") == "system"]
        goal = next(
            (
                str(m.get("content") or "")[:120]
                for m in messages
                if m.get("role") == "user" and m.get("content")
            ),
            "",
        )
        return {
            "pinned_system_messages": len(system),
            "task_goal_present": bool(goal),
            "task_goal_preview": goal,
        }

    def _truncate_tool(self, m: dict) -> dict:
        content = m.get("content") or ""
        if not isinstance(content, str):
            content = str(content)
        limit = self.config.tool_result_head + self.config.tool_result_tail
        if len(content) <= limit:
            return m
        head = content[: self.config.tool_result_head]
        tail = content[-self.config.tool_result_tail :]
        dropped = len(content) - len(head) - len(tail)
        logger.debug("truncate_tool dropped=%d", dropped)
        return {**m, "content": f"{head}\n...[truncated {dropped} chars]...\n{tail}"}

    def _smart_truncate(
        self, messages: list[dict], summarize=None, keep: int | None = None
    ) -> list[dict]:
        system_msgs, rest = self._partition(messages)
        rounds = self._split_rounds(rest)
        keep = keep if keep is not None else self.config.keep_recent_rounds
        if len(rounds) <= keep:
            return messages
        dropped = rounds[: len(rounds) - keep]
        kept = rounds[len(rounds) - keep :]
        dropped_msgs = [m for r in dropped for m in r]
        summary = (summarize or self._summarize)(dropped_msgs)
        self._persist_summary(summary, len(dropped_msgs))
        logger.info("smart_truncate dropped_rounds=%d kept_rounds=%d", len(dropped), len(kept))
        return system_msgs + [_tagged_summary(summary)] + [m for r in kept for m in r]

    def _hard_compact(self, messages: list[dict], summarize=None) -> list[dict]:
        system_msgs, rest = self._partition(messages)
        rounds = self._split_rounds(rest)
        if len(rounds) <= 1:
            return messages
        dropped = rounds[: len(rounds) - 1]
        kept = rounds[-1:]
        dropped_msgs = [m for r in dropped for m in r]
        summary = (summarize or self._summarize)(dropped_msgs, hard=True)
        self._persist_summary(summary, len(dropped_msgs))
        logger.info("hard_compact dropped_rounds=%d kept_rounds=%d", len(dropped), len(kept))
        return system_msgs + [_tagged_summary(summary)] + [m for r in kept for m in r]

    def _summarize(self, messages: list[dict], hard: bool = False) -> str:
        user_intents = []
        tool_names = []
        conclusions = []
        for m in messages:
            role = m.get("role")
            content = m.get("content") or ""
            if not isinstance(content, str):
                content = str(content)
            if role == "user" and content:
                user_intents.append(content[:120])
            elif role == "assistant":
                if content:
                    conclusions.append(content[:120])
                for tc in m.get("tool_calls") or []:
                    fn = tc.get("function", {})
                    name = fn.get("name", "")
                    if name and name not in tool_names:
                        tool_names.append(name)
        parts = ["[Compacted prior context]"]
        if user_intents:
            parts.append("User asked: " + " | ".join(user_intents[:5]))
        if tool_names:
            parts.append("Tools used: " + ", ".join(tool_names[:10]))
        if conclusions:
            parts.append("Conclusions: " + " | ".join(conclusions[:5]))
        if hard:
            parts.append("(hard-compact: only most recent round retained)")
        return "\n".join(parts)

    def _partition(self, messages: list[dict]) -> tuple[list[dict], list[dict]]:
        system_msgs = []
        rest = []
        for m in messages:
            if m.get("role") == "system" and not rest:
                system_msgs.append(m)
            else:
                rest.append(m)
        return system_msgs, rest

    def _split_rounds(self, messages: list[dict]) -> list[list[dict]]:
        # A round starts at each user message OR each assistant message that
        # carries tool_calls: agent-loop runs (subagent members, tool loops)
        # contain no user messages after the seed, so user-only splitting
        # produced a single giant round and _smart_truncate became a no-op
        # (nothing dropped, floor grew until compaction churned every call
        # without reducing — issue #866 evidence). Plain assistant replies
        # stay in the current round, so chat conversations split exactly as
        # before. Tool results attach to the preceding assistant turn.
        rounds: list[list[dict]] = []
        current: list[dict] = []
        for m in messages:
            starts_round = m.get("role") == "user" or bool(m.get("tool_calls"))
            if starts_round and current:
                rounds.append(current)
                current = [m]
            else:
                if starts_round:
                    current = [m]
                else:
                    current.append(m)
        if current:
            rounds.append(current)
        return rounds


__all__ = [
    "CompactionConfig",
    "Compactor",
    "RetentionList",
]
