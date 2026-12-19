"""Cleanup-ownership contract per resource lifetime class (issue #239,
arXiv 2612.04803).

The paper's operation-level contract study found: all 6 creates cancelled
after backend acceptance but before ID delivery RETAINED containers
beyond 30 seconds — cancellation does not imply reclamation when the
canceller never learned the resource ID. Finite-lifetime targets were
reclaimed by expiry; manual-lifetime targets needed administrative
removal. Also: faster acquisition can coexist with greater reserved
capacity (rollout speedup != full-cycle speedup) — full-cycle accounting
belongs here, not in acquisition paths.

Kernel mechanism (deterministic, zero model calls):
- `LIFETIME_CLASSES` — the table every harness-created resource class is
  classified into: `finite` (expires on its own; expiry IS the
  reclamation owner), `manual` (no expiry; SOMEONE must be named —
  harness reclaim or a recorded handoff), `default` (harness-owned; the
  registry reclaims on cancel).
- `ResourceRegistry.register(id, lifetime_class, expiry_at=None)` —
  every created resource gets a row BEFORE its ID can be known to the
  canceller (id-unknown path supported via `cancel_pending(label)`).
- `cancel(id)` / `cancel_pending(label)` — every cancellation path
  returns an explicit `OwnershipDecision`: who reclaims, when, or the
  recorded handoff. A cancellation with NO owner raises — silence is the
  paper's failure mode.
"""

import logging
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)

LIFETIME_CLASSES = ("finite", "manual", "default")

FINITE = "finite"
MANUAL = "manual"
DEFAULT = "default"


class LifetimeError(ValueError):
    """Unknown lifetime class or ownerless cancellation — loud, never silent."""


@dataclass
class ResourceRecord:
    resource_id: str
    lifetime_class: str
    created_at: float
    expiry_at: Optional[float] = None
    pending_label: str = ""
    reclaimed: bool = False
    handoff: str = ""
    advisory_cancelled: bool = False

    def __post_init__(self) -> None:
        if self.lifetime_class not in LIFETIME_CLASSES:
            raise LifetimeError(
                "lifetime class must be one of %s: %r" % (LIFETIME_CLASSES, self.lifetime_class)
            )
        if self.lifetime_class == FINITE and self.expiry_at is None:
            raise LifetimeError("finite resources need expiry_at (expiry is the reclamation owner)")


@dataclass
class OwnershipDecision:
    resource_id: str
    owner: str  # "expiry" | "registry" | "handoff"
    reclaimed_now: bool
    detail: str

    def to_record(self) -> Dict[str, Any]:
        return {
            "resource_id": self.resource_id,
            "owner": self.owner,
            "reclaimed_now": self.reclaimed_now,
            "detail": self.detail,
        }


@dataclass
class ResourceRegistry:
    now_fn: Any = field(default=time.time)
    _resources: Dict[str, ResourceRecord] = field(default_factory=dict)
    _pending: Dict[str, ResourceRecord] = field(default_factory=dict)

    def register(
        self,
        lifetime_class: str,
        resource_id: str = "",
        expiry_at: Optional[float] = None,
        pending_label: str = "",
    ) -> ResourceRecord:
        """Register a created resource. `pending_label` covers the
        id-unknown trap: the create is accepted by the backend but the ID
        is not yet delivered to the canceller."""
        rid = resource_id or ("pending:%s" % uuid.uuid4().hex[:12])
        rec = ResourceRecord(
            resource_id=rid,
            lifetime_class=lifetime_class,
            created_at=self.now_fn(),
            expiry_at=expiry_at,
            pending_label=pending_label or ("" if resource_id else "unlabeled"),
        )
        if pending_label and not resource_id:
            existing = self._pending.get(pending_label)
            if existing is not None and not existing.reclaimed:
                raise LifetimeError(
                    "duplicate live pending_label %r: first create %s is still pending — "
                    "resolve or cancel it before reusing the label"
                    % (pending_label, existing.resource_id)
                )
            self._pending[pending_label] = rec
        self._resources[rid] = rec
        logger.info(
            "resource registered id=%s class=%s pending=%s",
            rid,
            lifetime_class,
            bool(pending_label),
        )
        return rec

    def resolve_pending(self, pending_label: str, resource_id: str) -> ResourceRecord:
        """ID delivery: bind a pending create to its delivered ID."""
        rec = self._pending.pop(pending_label, None)
        if rec is None:
            raise LifetimeError("no pending create labeled %r" % pending_label)
        del self._resources[rec.resource_id]
        rec.resource_id = resource_id
        rec.pending_label = ""
        self._resources[resource_id] = rec
        logger.info("pending create resolved label=%s id=%s", pending_label, resource_id)
        return rec

    def cancel(self, resource_id: str, handoff_to: str = "") -> OwnershipDecision:
        """Cancel with a known ID. Returns the ownership decision — or
        raises when no owner exists (manual class without handoff)."""
        rec = self._resources.get(resource_id)
        if rec is None or rec.reclaimed:
            raise LifetimeError("cancel of unknown or reclaimed resource %r" % resource_id)
        return self._settle(rec, handoff_to)

    def cancel_pending(self, pending_label: str, handoff_to: str = "") -> OwnershipDecision:
        """The paper's exact trap: cancel AFTER backend acceptance but
        BEFORE ID delivery. The registry owns the row regardless —
        reclamation still happens (finite: by expiry; manual: recorded
        administrative handoff required; default: reclaimed now)."""
        rec = self._pending.get(pending_label)
        if rec is None:
            raise LifetimeError("no pending create labeled %r" % pending_label)
        decision = self._settle(rec, handoff_to)
        self._pending.pop(pending_label, None)
        return decision

    def _settle(self, rec: ResourceRecord, handoff_to: str) -> OwnershipDecision:
        if rec.lifetime_class == FINITE:
            # Advisory cancel (#395): expiry is the reclamation owner, so the
            # cancel must not fabricate a terminal transition. Mark advisory
            # and let sweep_expired() perform the actual reclamation.
            now = self.now_fn()
            already_expired = rec.expiry_at is not None and now >= rec.expiry_at
            if already_expired:
                rec.reclaimed = True
            rec.advisory_cancelled = True
            d = OwnershipDecision(
                rec.resource_id,
                "expiry",
                already_expired,
                "finite resource: expiry at %s reclaims; cancel is advisory" % (rec.expiry_at,),
            )
        elif handoff_to:
            rec.reclaimed = True
            rec.handoff = handoff_to
            d = OwnershipDecision(
                rec.resource_id, "handoff", False, "ownership handed to %s" % handoff_to
            )
        elif rec.lifetime_class == MANUAL:
            raise LifetimeError(
                "manual-lifetime resource %s cancelled with no owner: name a "
                "handoff or reclaim explicitly" % rec.resource_id
            )
        else:
            rec.reclaimed = True
            d = OwnershipDecision(
                rec.resource_id, "registry", True, "default class: registry reclaims now"
            )
        logger.info(
            "cancel settled id=%s owner=%s reclaimed_now=%s",
            d.resource_id,
            d.owner,
            d.reclaimed_now,
        )
        return d

    def sweep_expired(self) -> List[str]:
        """Expiry reclamation pass for finite resources (the class that
        reclaimed the paper's stranded containers)."""
        now = self.now_fn()
        reclaimed = []
        for rec in self._resources.values():
            if (
                rec.lifetime_class == FINITE
                and not rec.reclaimed
                and rec.expiry_at is not None
                and now >= rec.expiry_at
            ):
                rec.reclaimed = True
                reclaimed.append(rec.resource_id)
        if reclaimed:
            logger.info("expiry sweep reclaimed=%d", len(reclaimed))
        return reclaimed


__all__ = [
    "LIFETIME_CLASSES",
    "LifetimeError",
    "OwnershipDecision",
    "ResourceRecord",
    "ResourceRegistry",
]
