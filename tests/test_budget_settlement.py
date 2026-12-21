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
    # Issue #448: settlement must correlate to an active reservation —
    # replay idempotency applies AFTER the first real settlement.
    led.reserve(100, 10, request_id="r1")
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


class TestIssue382:
    def test_project_task_ledger_settlements_keeps_compute(self):
        ledger = TaskBudgetLedger(
            tenant="acme", work_item_id="W1", balance_max_compute_tokens=100000
        )
        ledger.reserve(700, 300, request_id="r1")
        ledger.settle("r1", {"prompt_total": 600, "prompt_cached": 0, "completion_total": 100})
        assert ledger.spent() == 700
        sink = SettlementLedger()
        totals = project_to_settlements(sink, ledger.settlements)
        assert totals["acme"]["effective_compute"] == 700, (
            "stage-0 total equals the task ledger's settled compute"
        )
        settlement = sink.settlements()[0]
        assert settlement["metrics"]["effective_compute"] == 700

    def test_project_carries_attempt_and_turn_ids(self):
        ledger = TaskBudgetLedger(
            tenant="acme", work_item_id="W1", balance_max_compute_tokens=100000
        )
        ledger.reserve(70, 30, request_id="r1")
        ledger.settle(
            "r1",
            {"prompt_total": 60, "prompt_cached": 0, "completion_total": 10},
            attempt_id="a1",
            turn_id="t1",
        )
        sink = SettlementLedger()
        project_to_settlements(sink, ledger.settlements)
        assert sink.settlements()[0]["key"]["attempt_id"] == "a1"
        assert sink.settlements()[0]["key"]["turn_id"] == "t1"

    def test_same_turn_errors_do_not_circuit_break(self):
        tracker = TurnWasteTracker()
        for _ in range(3):
            count = tracker.record_error("W1", "turn-1", "timeout")
        assert count == 1, "3 identical failures in ONE turn = 1 repeated error"
        tracker.record_error("W1", "turn-2", "timeout")
        assert tracker.repeated_errors("W1", "timeout") == 2
        rec = propose_policy_transition(0.0, repeated_error_count=count, has_effective_diff=False)
        assert rec is None or rec["policy_transition"] != "CIRCUIT_BREAK"

    def test_format_failure_true_once_per_turn_any_kind(self):
        tracker = TurnWasteTracker()
        assert tracker.record_format_failure("W1", "turn-1", "protocol") is True
        assert tracker.record_format_failure("W1", "turn-1", "format") is False, (
            "counted ONCE per turn regardless of kind"
        )
        assert tracker.record_format_failure("W1", "turn-2", "protocol") is True


class TestIssue448:
    def test_duplicate_active_request_id_rejected_before_increment(self):
        from fusion_harness.budget_settlement import ContractError

        led = TaskBudgetLedger("t1", "W1", balance_max_compute_tokens=1000)
        led.reserve(100, 100, request_id="request-a")
        led.reserve(100, 100, request_id="request-b")
        reserved_before = led.totals()["reserved_tokens"]
        # The duplicate hold FITS the remaining balance — rejection must come
        # from the identity check, not BalanceExceeded.
        with pytest.raises(ContractError):
            led.reserve(100, 100, request_id="request-a")
        assert led.totals()["reserved_tokens"] == reserved_before
        assert sorted(led.active_holds()) == ["request-a", "request-b"]

    def test_no_orphaned_hold_after_duplicate_rejection(self):
        from fusion_harness.budget_settlement import ContractError

        led = TaskBudgetLedger("t1", "W1", balance_max_compute_tokens=1000)
        led.reserve(0, 300, request_id="request-a")
        led.reserve(0, 300, request_id="request-b")
        with pytest.raises(ContractError):
            led.reserve(0, 300, request_id="request-a")
        led.settle("request-a", {"prompt_total": 300, "prompt_cached": 0, "completion_total": 0})
        led.settle("request-b", {"prompt_total": 300, "prompt_cached": 0, "completion_total": 0})
        assert led.totals()["reserved_tokens"] == 0
        assert led.spent() == 600
        assert led.available() == 400
        assert led.active_holds() == []

    def test_unreserved_settlement_rejected(self):
        from fusion_harness.budget_settlement import ContractError

        led = TaskBudgetLedger("t1", "W1", balance_max_compute_tokens=1000)
        with pytest.raises(ContractError):
            led.settle(
                "never-reserved", {"prompt_total": 300, "prompt_cached": 0, "completion_total": 0}
            )
        assert led.spent() == 0
        assert led.available() == 1000
        assert led.settlements == []

    def test_settlement_replay_after_reservation_still_idempotent(self):
        led = TaskBudgetLedger("t1", "W1", balance_max_compute_tokens=10**6)
        led.reserve(100, 10, request_id="r1")
        first_record = led.settle(
            "r1", {"prompt_total": 100, "prompt_cached": 0, "completion_total": 10}
        )
        assert first_record is not None
        first = led.totals()
        for _ in range(3):
            led.settle("r1", {"prompt_total": 100, "prompt_cached": 0, "completion_total": 10})
        assert led.totals() == first
        assert led.spent() == 110

    def test_cancel_then_settle_rejected(self):
        from fusion_harness.budget_settlement import ContractError

        led = TaskBudgetLedger("t1", "W1", balance_max_compute_tokens=1000)
        led.reserve(100, 100, request_id="r1")
        assert led.cancel_reservation("r1") is True
        with pytest.raises(ContractError):
            led.settle("r1", {"prompt_total": 50, "prompt_cached": 0, "completion_total": 0})
        assert led.spent() == 0
