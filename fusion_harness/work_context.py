"""Work-item context propagation (issue #264, plan architecture/task-efficiency-1207.md §2/§7).

Task-efficiency accounting unit is a user-requested, independently
acceptable work item — not a session, trace, or HTTP request. Retries,
rework, and model fallbacks all bill to the SAME `work_item_id`; parallel
fan-out sub-calls share the work item but keep distinct `attempt_id`
step identity. History without a business ID goes to the `unattributed`
bucket — context is never fabricated or reconstructed from text
similarity.

Kernel mechanism (deterministic, stdlib-only):
- `WorkContext(work_item_id, attempt_id, arm)` — the trusted-process
  identity triple. Set by dispatch (tenant comes from authenticated
  identity, never from external trace headers).
- `bind(ctx, work_ctx)` / `context_fields(ctx)` — funnels enrich every
  lifecycle event payload with the present fields; absence stays absent
  (no fabricated keys downstream).
- `fan_out(ctx, count)` — same `work_item_id`, distinct `attempt_id` per
  parallel sub-call.
- `retry_context(ctx)` — same `work_item_id`, fresh `attempt_id`: a
  retry after queue recovery still attaches to the same work item.
- `to_record()` / `from_record()` — the persist-with-job form: queue
  dispatch and recovery carry the record across processes; thread-local
  propagation alone is not acceptable.
- `ContextualBudget` — wraps the wired budget object and tags every
  `record_usage` with the bound context, so per-attempt spend is
  attributable without changing the budget protocol.
"""

import logging
import uuid
from dataclasses import dataclass
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)


class WorkContextError(ValueError):
    """Invalid work context — e.g. missing work_item_id (the one field
    that makes accounting attributable)."""


@dataclass
class WorkContext:
    work_item_id: str
    attempt_id: str = ""
    arm: str = ""

    def __post_init__(self) -> None:
        if not str(self.work_item_id or "").strip():
            raise WorkContextError("work_item_id is required (accounting unit identity)")
        self.work_item_id = str(self.work_item_id)
        self.attempt_id = str(self.attempt_id or "")
        self.arm = str(self.arm or "")

    def to_record(self) -> Dict[str, str]:
        """Persist-with-job form: carried in queue dispatch payloads and
        rehydrated on recovery — never thread-local only."""
        rec = {"work_item_id": self.work_item_id}
        if self.attempt_id:
            rec["attempt_id"] = self.attempt_id
        if self.arm:
            rec["arm"] = self.arm
        return rec

    @classmethod
    def from_record(cls, record: Dict[str, Any]) -> "WorkContext":
        return cls(
            work_item_id=str(record.get("work_item_id") or ""),
            attempt_id=str(record.get("attempt_id") or ""),
            arm=str(record.get("arm") or ""),
        )


def bind(ctx: Any, work_ctx: Optional[WorkContext]) -> Any:
    """Attach the work context to a call context (dispatch-side). Absent
    stays absent: binding None leaves no residue."""
    if ctx is not None:
        ctx.work_context = work_ctx
    return ctx


def context_fields(ctx: Any) -> Dict[str, str]:
    """Present-only projection for event payloads / usage records. No
    context or empty fields -> empty dict (never fabricated)."""
    work_ctx = getattr(ctx, "work_context", None)
    if work_ctx is None:
        return {}
    return {
        k: v
        for k, v in {
            "work_item_id": work_ctx.work_item_id,
            "attempt_id": work_ctx.attempt_id,
            "arm": work_ctx.arm,
        }.items()
        if v
    }


def fan_out(ctx: Any, count: int) -> List[WorkContext]:
    """Aggregation across parallel sub-calls: every child keeps the same
    `work_item_id` and gets a distinct `attempt_id` (step identity)."""
    work_ctx = getattr(ctx, "work_context", None) if ctx is not None else None
    if work_ctx is None:
        return []
    base = work_ctx.attempt_id or "a0"
    children = []
    for i in range(max(0, int(count))):
        children.append(
            WorkContext(
                work_item_id=work_ctx.work_item_id,
                attempt_id="%s-f%d" % (base, i),
                arm=work_ctx.arm,
            )
        )
    return children


def retry_context(ctx: Any) -> Optional[WorkContext]:
    """Retry/rework/model-fallback identity: SAME work_item_id, fresh
    attempt_id — a retry after queue recovery re-attaches to the same
    work item via `from_record(to_record())` on the job."""
    work_ctx = getattr(ctx, "work_context", None) if ctx is not None else None
    if work_ctx is None:
        return None
    return WorkContext(
        work_item_id=work_ctx.work_item_id,
        attempt_id="retry-%s" % uuid.uuid4().hex[:8],
        arm=work_ctx.arm,
    )


class ContextualBudget:
    """Budget-protocol wrapper tagging every record_usage with the bound
    work context. The inner budget protocol is unchanged (prompt,
    completion[, graph_id]); usage lines gain the context fields so
    per-attempt spend is attributable."""

    def __init__(self, inner: Any, work_ctx: WorkContext):
        self.inner = inner
        self.work_ctx = work_ctx
        self.usage_records: List[Dict[str, Any]] = []

    def record_usage(self, prompt_tokens: int, completion_tokens: int, **kwargs: Any) -> None:
        rec = {
            **self.work_ctx.to_record(),
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
        }
        self.usage_records.append(rec)
        try:
            self.inner.record_usage(prompt_tokens, completion_tokens, **kwargs)
        except TypeError:
            self.inner.record_usage(prompt_tokens, completion_tokens)
        except Exception as exc:
            logger.warning("work-context budget passthrough failed: %s", exc)
        logger.debug(
            "usage attributed work_item=%s attempt=%s in=%d out=%d",
            self.work_ctx.work_item_id,
            self.work_ctx.attempt_id,
            prompt_tokens,
            completion_tokens,
        )

    def __getattr__(self, name: str) -> Any:
        return getattr(self.inner, name)


__all__ = [
    "ContextualBudget",
    "WorkContext",
    "WorkContextError",
    "bind",
    "context_fields",
    "fan_out",
    "retry_context",
]
