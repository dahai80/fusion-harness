"""Tests for fusion_harness.sim (issue #427): seeded deterministic
simulation harness. Single-threaded virtual-clock execution; seed + code
version must fully determine the event trace."""

from fusion_harness.sim import (
    SimClock,
    SimFault,
    SimScheduler,
    SimTaskSpec,
)


def _make_tasks(names, steps):
    return [SimTaskSpec(name=n, steps=list(steps)) for n in names]


def test_same_seed_produces_identical_trace():
    def build():
        sched = SimScheduler(seed=42)
        for t in _make_tasks(["a", "b", "c"], [("work", 1.0), ("work", 2.0)]):
            sched.submit(t)
        sched.run(horizon=100.0)
        return sched.trace

    assert build() == build()


def test_different_seed_may_diverge():
    traces = []
    for seed in (1, 2):
        sched = SimScheduler(seed=seed)
        for t in _make_tasks(["a", "b", "c", "d", "e"], [("work", 1.0)] * 6):
            sched.submit(t)
        sched.run(horizon=100.0)
        traces.append([(e.task, e.step, e.seq) for e in sched.trace])
    assert traces[0] != traces[1]


def test_fault_injection_runs_failure_handler_and_records_class():
    failures = []

    def on_fault(task, step):
        failures.append((task, step))
        raise SimFault("hook_error")

    sched = SimScheduler(seed=7, fault_rate=1.0, on_fault=on_fault)
    sched.submit(SimTaskSpec(name="solo", steps=[("s1", 1.0), ("s2", 1.0)]))
    sched.run(horizon=100.0)

    outcomes = {e.step: e.outcome for e in sched.trace if e.task == "solo"}
    assert "faulted" in outcomes.values()
    assert failures, "on_fault callback never invoked"


def test_virtual_clock_never_sleeps_and_is_exact():
    sched = SimScheduler(seed=5)
    sched.submit(SimTaskSpec(name="t", steps=[("a", 3.0), ("b", 4.0)]))
    sched.run(horizon=100.0)
    times = [e.t for e in sched.trace]
    assert times == [0.0, 3.0]
    assert sched.clock.now == 7.0


def test_horizon_stops_pending_steps():
    sched = SimScheduler(seed=5)
    sched.submit(SimTaskSpec(name="t", steps=[("a", 3.0), ("b", 4.0)]))
    sched.run(horizon=5.0)
    steps = [e.step for e in sched.trace]
    assert steps == ["a"]
    assert sched.pending == 1


def test_simclock_advances_only_to_next_event():
    clock = SimClock()
    seen = []
    clock.schedule(2.0, lambda: seen.append(clock.now))
    clock.schedule(5.0, lambda: seen.append(clock.now))
    clock.advance_to(3.0)
    assert seen == [2.0]
    assert clock.now == 2.0
    clock.advance_to(9.0)
    assert seen == [2.0, 5.0]
    assert clock.now == 5.0
