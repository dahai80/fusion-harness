"""RFC-012 stage 1b tests (issue #279): task-budget reservation and
settlement, replay idempotency, turn-level waste fields, record-only
policy transitions, cross-entry brain/worker attribution."""

import pytest

from fusion_harness.budget_settlement import (
    BalanceExceeded,
    TaskBudgetLedger,
    TurnWasteTracker,
    propose_policy_transition,
    project_to_settlements,
)
from fusion_harness.efficiency_contract import SettlementLedger


def test_concurrent_branches_never_exceed_balance():
    led = TaskBudgetLedger("t1", "W1", balance_max_compute_tokens=1000)
    led.reserve(300, 100, request_id="r1")
    led.reserve(300, 100, request_id="r2")
    with pytest.raises(BalanceExceeded):
        led.reserve(300, 100, request_id="r3")
    assert led.available() == 200


def test_overbudget_reduced_or_rejected_before_dispatch():
    led = TaskBudgetLedger("t1", "W1", balance_max_compute_tokens=500)
    # 400 input + 200 output > 500 available -> output reduced to 100.
    assert led.plan_request(400, 200) == 100
    # Input alone cannot fit -> reject before dispatch.
    assert led.plan_request(600, 50) is None


def test_settle_releases_unused_difference():
    led = TaskBudgetLedger("t1", "W1", balance_max_compute_tokens=1000)
    led.reserve(300, 200, request_id="r1")
    assert led.available() == 500
    led.settle("r1", {"prompt_total": 250, "prompt_cached": 50, "completion_total": 60})
    # Real E = 200 + 60 = 260 charged; hold 500 released.
    assert led.spent() == 260
    assert led.available() == 740
    assert led.active_holds() == []


def test_failed_attempt_billed_with_actual_compute():
    led = TaskBudgetLedger("t1", "W1", balance_max_compute_tokens=1000)
    led.reserve(100, 100, request_id="r1")
    rec = led.settle(
        "r1",
        {"prompt_total": 120, "prompt_cached": 0, "completion_total": 0},
        status="failed",
    )
    assert rec["status"] == "failed"
    assert rec["metrics"]["effective_compute"] == 120
    assert led.spent() == 120


def test_replay_produces_identical_totals():
    led = TaskBudgetLedger("t1", "W1", balance_max_compute_tokens=10**6)
    led.settle("r1", {"prompt_total": 100, "prompt_cached": 0, "completion_total": 10})
    first = led.totals()
    for _ in range(3):
        led.settle("r1", {"prompt_total": 100, "prompt_cached": 0, "completion_total": 10})
    assert led.totals() == first
    assert led.spent() == 110

    # Replay through the stage 0 projection as well.
    hub = SettlementLedger()
    recs = [
        {
            "tenant": "t1",
            "work_item_id": "W1",
            "attempt_id": "a1",
            "turn_id": "t1",
            "request_id": "r1",
            "usage": {"prompt_total": 100, "prompt_cached": 0, "completion_total": 10},
        }
    ]
    t1 = project_to_settlements(hub, recs + recs + recs)
    assert t1["t1"]["requests"] == 1
    t2 = project_to_settlements(SettlementLedger(), recs)
    assert t1 == t2


def test_cross_entry_roles_parent_total_unique_requests():
    hub = SettlementLedger()
    base = {"work_item_id": "W-parent", "attempt_id": "a1", "usage": {}}
    records = [
        {
            **base,
            "tenant": "t1",
            "turn_id": "t1",
            "request_id": "brain-r1",
            "entry_role": "brain",
            "usage": {"prompt_total": 500, "prompt_cached": 0, "completion_total": 100},
        },
        {
            **base,
            "tenant": "t1",
            "turn_id": "t1",
            "request_id": "worker-r1",
            "executor_role": "worker",
            "usage": {"prompt_total": 800, "prompt_cached": 200, "completion_total": 200},
        },
        # Console-side aggregate of the same two requests: no double count.
        {
            **base,
            "tenant": "t1",
            "turn_id": "t1",
            "request_id": "console-aggregate",
            "usage": {},
        },
    ]
    totals = project_to_settlements(hub, records + records)
    assert totals["t1"]["requests"] == 3
    # Parent total = sum of unique requests: brain E=600, worker E=800, aggregate E=0.
    assert totals["t1"]["effective_compute"] == 1400


def test_waste_tracker_once_per_turn_and_repeats():
    wt = TurnWasteTracker()
    assert wt.record_error("W1", "t1", "json-decode") == 1
    assert wt.record_error("W1", "t2", "json-decode") == 2
    assert wt.repeated_errors("W1", "json-decode") == 2
    # Protocol/format failure counted once per turn even if raised twice.
    assert wt.record_format_failure("W1", "t3", "json") is True
    assert wt.record_format_failure("W1", "t3", "json") is False
    wt.record_compaction("W1", "t4")
    f = wt.fields("W1", "t3", "json-decode")
    assert f == {
        "repeated_error_count": 2,
        "format_failure_this_turn": True,
        "compaction_evidence": False,
    }
    assert wt.fields("W1", "t4")["compaction_evidence"] is True


def test_policy_decision_order_record_only():
    # Decision order: BREAK > DEGRADE > WARN_COMPACT.
    assert propose_policy_transition(0.95, limit_hit=True)["policy_transition"] == "CIRCUIT_BREAK"
    assert (
        propose_policy_transition(0.90, repeated_error_count=3, has_effective_diff=False)[
            "policy_transition"
        ]
        == "CIRCUIT_BREAK"
    )
    assert propose_policy_transition(0.86)["policy_transition"] == "DEGRADE"
    assert propose_policy_transition(0.75)["policy_transition"] == "WARN_COMPACT"
    # WARN_COMPACT fires once per window.
    assert propose_policy_transition(0.75, compacted_this_window=True) is None
    # 20% waste is a report alert only — no runtime action.
    assert propose_policy_transition(0.60, waste_ratio=0.22) is None
    # Records never enforce in stage 1b.
    rec = propose_policy_transition(0.99)
    assert rec["enforced"] is False and rec["stage"] == "1b-record-only"
