"""Dispatch policy layer over the transactional outbox.

The always-on guide's outbox primitive expects a dispatcher that decides
when/how to deliver: rate limiting and merging on top of the retry that
settle() already provides. This module adds exactly those two policies
without touching the outbox core:

- Rate limit (admission control): a drain may make at most
  `max_per_window` deliveries per `window_s`. The budget is counted from
  DURABLE state — done rows whose settle timestamp (updated_at) falls in
  the window — so the limit holds across process restarts with no extra
  table. Claims are capped by the remaining budget, so an exhausted
  budget never strands in-flight leases.
- Merging: effects claimed in one drain are grouped by (node_id, action)
  and handed to `deliver` as one batch per group; batch members are
  settled together with the batch's outcome.

`deliver(batch) -> outcome` maps onto the tri-state settle contract:
"ok" (done), "failed" (requeue with persisted backoff), "unknown"
(external state unverified — requeue). A raised exception is "failed".
"""

from __future__ import annotations

import logging
from collections import OrderedDict
from dataclasses import dataclass
from typing import Callable, Iterable

from fusion_harness.outbox import Effect, OutboxStore

logger = logging.getLogger(__name__)


@dataclass
class DispatchReport:
    batches: int
    delivered: int
    failed: int
    unknown: int


class Dispatcher:
    def __init__(
        self,
        store: OutboxStore,
        *,
        max_per_window: int = 10,
        window_s: float = 60.0,
        backoff_seconds: float = 60.0,
        clock: Callable[[], float] | None = None,
    ):
        if max_per_window < 1:
            raise ValueError("max_per_window must be >= 1")
        if window_s <= 0:
            raise ValueError("window_s must be > 0")
        self.store = store
        self.max_per_window = max_per_window
        self.window_s = window_s
        self.backoff_seconds = backoff_seconds
        self._clock = clock or store._clock

    def drain(
        self,
        deliver: Callable[[Iterable[Effect]], str],
        limit: int = 100,
        now: float | None = None,
    ) -> DispatchReport:
        now = self._clock() if now is None else float(now)
        budget = self.max_per_window - self.store.delivered_since(now - self.window_s)
        report = DispatchReport(batches=0, delivered=0, failed=0, unknown=0)
        if budget <= 0:
            logger.info(
                "dispatch budget exhausted window=%.1fs max=%d", self.window_s, self.max_per_window
            )
            return report

        claimed: list[Effect] = []
        while len(claimed) < min(budget, limit):
            effect = self.store.claim_next()
            if effect is None:
                break
            claimed.append(effect)

        groups: "OrderedDict[tuple[str, str], list[Effect]]" = OrderedDict()
        for effect in claimed:
            groups.setdefault((effect.node_id, effect.action), []).append(effect)

        for (node_id, action), batch in groups.items():
            outcome = "failed"
            try:
                outcome = deliver(batch)
            except Exception:
                logger.exception("deliver failed node=%s action=%s", node_id, action)
                outcome = "failed"
            if outcome not in ("ok", "failed", "unknown"):
                logger.error("deliver returned invalid outcome %r — treating as failed", outcome)
                outcome = "failed"
            for effect in batch:
                if outcome == "ok":
                    self.store.settle(effect.id, outcome="ok", lease_token=effect.lease_token)
                    report.delivered += 1
                else:
                    self.store.settle(
                        effect.id,
                        outcome=outcome,
                        backoff_seconds=self.backoff_seconds,
                        lease_token=effect.lease_token,
                    )
                    if outcome == "failed":
                        report.failed += 1
                    else:
                        report.unknown += 1
            report.batches += 1
            logger.info(
                "batch delivered node=%s action=%s size=%d outcome=%s",
                node_id,
                action,
                len(batch),
                outcome,
            )
        return report
