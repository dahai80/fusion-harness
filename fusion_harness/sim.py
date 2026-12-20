"""Seeded deterministic simulation harness (issue #427).

DST contract: seed + code version fully determine the event trace. All
execution is single-threaded on a virtual clock (SimClock) — no real sleeps —
and all scheduling choices draw from one seeded PRNG, so a failing seed
replays exactly. Faults are scheduled events (SimFault via a seeded fault
rate), not accidents; every task step records a trace event.

Pure stdlib. Scope (issue #427): funnels/permission-engine style logic —
pure in-memory tasks; network/disk stay outside the simulator.
"""

import logging
import random
from dataclasses import dataclass, field
from typing import Callable, List, Optional, Tuple

logger = logging.getLogger(__name__)


class SimFault(Exception):
    """Raised by fault hooks to mark a scheduled (seeded) failure."""


@dataclass
class SimTraceEvent:
    seq: int
    t: float
    task: str
    step: str
    outcome: str  # "ok" | "faulted" | "skipped_horizon"


@dataclass
class SimTaskSpec:
    name: str
    steps: List[Tuple[str, float]]  # (step name, virtual duration)
    on_step: Optional[Callable[[str, str], None]] = None  # (task, step)
    _index: int = field(default=0, repr=False, compare=False)

    @property
    def done(self) -> bool:
        return self._index >= len(self.steps)


class SimClock:
    """Virtual time: events fire in (time, schedule-order) order; now jumps
    to each fired event. advance_to never fires events beyond the target."""

    def __init__(self) -> None:
        self.now = 0.0
        self._events: List[Tuple[float, int, Callable[[], None]]] = []
        self._seq = 0

    def schedule(self, delay: float, callback: Callable[[], None]) -> int:
        self._seq += 1
        self._events.append((self.now + delay, self._seq, callback))
        self._events.sort(key=lambda e: (e[0], e[1]))
        return self._seq

    def advance_to(self, t: float) -> int:
        fired = 0
        while self._events and self._events[0][0] <= t:
            when, _, cb = self._events.pop(0)
            self.now = when
            cb()
            fired += 1
        return fired

    @property
    def pending(self) -> int:
        return len(self._events)


class SimScheduler:
    """Runs submitted task specs to completion (or horizon) by repeatedly
    picking the next task with the seeded PRNG. Single-threaded: a step runs
    to completion before any other task advances; the clock jumps by the
    step's virtual duration."""

    def __init__(
        self,
        seed: int,
        fault_rate: float = 0.0,
        on_fault: Optional[Callable[[str, str], None]] = None,
    ) -> None:
        self.seed = seed
        self.rng = random.Random(seed)
        self.clock = SimClock()
        self.trace: List[SimTraceEvent] = []
        self._ready: List[SimTaskSpec] = []
        self._fault_rate = fault_rate
        self._on_fault = on_fault

    def submit(self, spec: SimTaskSpec) -> None:
        if not spec.steps:
            logger.warning("sim: task %s submitted with no steps", spec.name)
            return
        self._ready.append(spec)

    def _record(self, task: str, step: str, outcome: str) -> None:
        self.trace.append(
            SimTraceEvent(
                seq=len(self.trace) + 1,
                t=self.clock.now,
                task=task,
                step=step,
                outcome=outcome,
            )
        )

    def run(self, horizon: float) -> None:
        while self._ready and self.clock.now < horizon:
            idx = self.rng.randrange(len(self._ready))
            task = self._ready[idx]
            step, duration = task.steps[task._index]
            if self.clock.now + duration > horizon:
                # Picked task cannot finish inside the horizon: stop the run.
                # Remaining tasks (this one included) stay pending.
                logger.info(
                    "sim: horizon %.1f reached with %d task(s) pending",
                    horizon,
                    self.pending,
                )
                break
            if self._fault_rate > 0 and self.rng.random() < self._fault_rate:
                assert self._on_fault is not None, "fault_rate requires on_fault"
                try:
                    self._on_fault(task.name, step)
                except SimFault as exc:
                    logger.warning("sim: task %s step %s faulted: %s", task.name, step, exc)
                    self._record(task.name, step, "faulted")
                    self._ready.pop(idx)
                    continue
            if task.on_step is not None:
                task.on_step(task.name, step)
            step_start = self.clock.now
            self.clock.now += duration
            task._index += 1
            self.trace.append(
                SimTraceEvent(
                    seq=len(self.trace) + 1,
                    t=step_start,
                    task=task.name,
                    step=step,
                    outcome="ok",
                )
            )
            if task.done:
                self._ready.pop(idx)
                logger.info("sim: task %s completed at t=%.1f", task.name, self.clock.now)

    @property
    def pending(self) -> int:
        return sum(1 for t in self._ready if not t.done)
