"""Work-item context propagation (issue #264, plan architecture/task-efficiency-1207.md §2/§7).

Task-efficiency accounting unit is a user-requested, independently
acceptable work item — not a session, trace, or HTTP request. Retries,
rework, and model fallbacks all bill to the SAME `work_item_id`; parallel
fan-out sub-calls share the work item but keep distinct `attempt_id`
step identity. History without a business ID goes to the `unattributed`
bucket — context is never fabricated or reconstructed from text
similarity.

Kernel mechanism (deterministic, stdlib-only):
- `WorkContext` keeps the legacy work-item triple and optionally a
  task.identity.v1 job record. Only trusted dispatch binds it; tenant
  comes from authenticated identity, never from external trace headers.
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
from dataclasses import dataclass, replace
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)


class WorkContextError(ValueError):
    """Invalid work context — e.g. missing work_item_id (the one field
    that makes accounting attributable)."""


TASK_IDENTITY_SCHEMA = "task.identity.v1"
_REQUIRED_JOB_IDS = ("task_id", "work_item_id", "attempt_id")
_EXTRA_JOB_IDS = (
    "task_id",
    "organization_id",
    "tenant_id",
    "workspace_id",
    "project_id",
    "agent_id",
    "session_id",
    "idempotency_key",
    "trace_id",
)


def _read_task_identity(record: Any, *, settlement: bool = False) -> Dict[str, str]:
    if not isinstance(record, dict) or record.get("schema") != TASK_IDENTITY_SCHEMA:
        raise WorkContextError("expected task.identity.v1 object")
    required = (*_REQUIRED_JOB_IDS, "request_id") if settlement else _REQUIRED_JOB_IDS
    identity = {"schema": TASK_IDENTITY_SCHEMA}
    for key in dict.fromkeys((*required, *_EXTRA_JOB_IDS)):
        if key not in record and key not in required:
            continue
        value = record.get(key)
        if not isinstance(value, str) or not value.strip() or value != value.strip():
            raise WorkContextError(f"{key} must be a nonempty identity string")
        identity[key] = value
    return identity


@dataclass
class WorkContext:
    work_item_id: str
    attempt_id: str = ""
    arm: str = ""
    task_id: str = ""
    organization_id: str = ""
    tenant_id: str = ""
    workspace_id: str = ""
    project_id: str = ""
    agent_id: str = ""
    session_id: str = ""
    idempotency_key: str = ""
    trace_id: str = ""

    def __post_init__(self) -> None:
        if not str(self.work_item_id or "").strip():
            raise WorkContextError("work_item_id is required (accounting unit identity)")
        if any(getattr(self, key) != "" for key in _EXTRA_JOB_IDS):
            _read_task_identity(self.to_record())
        self.work_item_id = str(self.work_item_id)
        self.attempt_id = str(self.attempt_id or "")
        self.arm = str(self.arm or "")

    def to_record(self) -> Dict[str, str]:
        rec = {"work_item_id": self.work_item_id}
        if self.attempt_id:
            rec["attempt_id"] = self.attempt_id
        if self.arm:
            rec["arm"] = self.arm
        extra = {key: getattr(self, key) for key in _EXTRA_JOB_IDS if getattr(self, key) != ""}
        if extra:
            rec.update(schema=TASK_IDENTITY_SCHEMA, **extra)
        return rec

    @classmethod
    def from_record(cls, record: Dict[str, Any]) -> "WorkContext":
        if "schema" in record:
            identity = _read_task_identity(record)
            identity.pop("schema")
            return cls(**identity, arm=str(record.get("arm") or ""))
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
    return work_ctx.to_record()


def fan_out(ctx: Any, count: int) -> List[WorkContext]:
    """Aggregation across parallel sub-calls: every child keeps the same
    `work_item_id` and gets a distinct `attempt_id` (step identity)."""
    work_ctx = getattr(ctx, "work_context", None) if ctx is not None else None
    if work_ctx is None:
        return []
    base = work_ctx.attempt_id or "a0"
    return [replace(work_ctx, attempt_id="%s-f%d" % (base, i)) for i in range(max(0, int(count)))]


def retry_context(ctx: Any) -> Optional[WorkContext]:
    """Retry/rework/model-fallback identity: SAME work_item_id, fresh
    attempt_id — a retry after queue recovery re-attaches to the same
    work item via `from_record(to_record())` on the job."""
    work_ctx = getattr(ctx, "work_context", None) if ctx is not None else None
    if work_ctx is None:
        return None
    return replace(work_ctx, attempt_id="retry-%s" % uuid.uuid4().hex[:8])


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
