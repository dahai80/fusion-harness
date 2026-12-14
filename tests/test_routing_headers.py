"""Issue #297 tests: tier-routing header contract — escalation state
reset/blocking semantics, header building, receipt observation, and the
budget-warn reaction."""

import json

import pytest

from fusion_harness.routing_headers import (
    BudgetWarnReaction,
    HEADER_BUDGET_STATE,
    HEADER_DEADLINE,
    HEADER_ESCALATION,
    HEADER_ROUTE_RECEIPT,
    HEADER_TASK_CONTEXT,
    HEADER_TIER,
    RoutingContractError,
    TierRoutingState,
    build_headers,
    observe_receipt,
    react_to_budget_warn,
)


def test_build_headers_contains_contract_fields():
    state = TierRoutingState(attempt_idx=3, consecutive_failures=2, last_error_code="timeout")
    headers = build_headers(state, "task-42", deadline_ms=1500, tier_hint="advisor")
    assert headers[HEADER_TASK_CONTEXT] == "task-42"
    assert headers[HEADER_TIER] == "advisor"
    assert headers[HEADER_DEADLINE] == "1500"
    esc = json.loads(headers[HEADER_ESCALATION])
    assert esc["attempt_idx"] == 3
    assert esc["consecutive_failures"] == 2
    assert esc["last_error_code"] == "timeout"


def test_no_deadline_header_when_absent():
    headers = build_headers(TierRoutingState(), "t1")
    assert HEADER_DEADLINE not in headers


def test_failure_then_success_resets_counter():
    state = TierRoutingState()
    state.record_failure("format_violation")
    state.record_failure("same_file_non_convergence")
    assert state.consecutive_failures == 2
    state.record_success()
    assert state.consecutive_failures == 0, "success resets the escalation counter"
    assert state.last_error_code == ""


def test_permission_denial_blocks_escalation_not_counts():
    state = TierRoutingState()
    state.record_failure("permission_denied:write:/etc")
    assert state.consecutive_failures == 0, "guard denials never enter the escalation channel"
    assert state.escalation_blocked is True
    headers = build_headers(state, "t1")
    assert json.loads(headers[HEADER_ESCALATION])["escalation_blocked"] is True
    # A later retryable failure clears the block and counts.
    state.record_failure("transport_timeout")
    assert state.consecutive_failures == 1 and state.escalation_blocked is False


def test_invalid_inputs_raise():
    with pytest.raises(RoutingContractError):
        build_headers(TierRoutingState(), "")
    with pytest.raises(RoutingContractError):
        build_headers(TierRoutingState(), "t1", tier_hint="yolo")
    with pytest.raises(RoutingContractError):
        react_to_budget_warn(0)
    with pytest.raises(RoutingContractError):
        react_to_budget_warn(1000, window_factor=1.5)


def test_observe_receipt_budget_warn():
    quiet = observe_receipt({HEADER_BUDGET_STATE: "ok"})
    assert quiet == {"route_receipt": "", "budget_warn": False}
    warned = observe_receipt({HEADER_ROUTE_RECEIPT: "advisor", HEADER_BUDGET_STATE: "warn"})
    assert warned["budget_warn"] is True and warned["route_receipt"] == "advisor"


def test_react_to_budget_warn_tightens_and_stops_best_of_n():
    reaction = react_to_budget_warn(20000, best_of_n=4)
    assert isinstance(reaction, BudgetWarnReaction)
    assert reaction.context_window == 10000, "window halved by default"
    assert reaction.best_of_n == 1, "Best-of-N sampling stops on budget warn"
