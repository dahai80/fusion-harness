"""RFC-012 stage 0 tests (issue #278): frozen metric formulas, the
TraceRecord.metrics@1.1 settlement contract, versioned budget naming, and
machine-assertable totals from the shared versioned fixture."""

import os

import pytest

from fusion_harness.efficiency_contract import (
    METRICS_SCHEMA_VERSION,
    BudgetLimits,
    ContractError,
    SettlementLedger,
    compute_usage_metrics,
    load_fixture,
    migrate_budget_name,
)

FIXTURE = os.path.join(
    os.path.dirname(__file__), "..", "fixtures", "efficiency", "trace_metrics_v1.1.json"
)


def test_metric_formulas_design_example():
    # design.md verdict: 10000 input, 8000 cached, 300 thinking, 200 visible
    # -> E = 2500, NOT 10500 (tool input is a prompt subset, never re-added).
    m = compute_usage_metrics(10000, 8000, 500, reasoning_tokens=300)
    assert m["uncached_input"] == 2000
    assert m["reasoning"] == 300
    assert m["visible_output"] == 200
    assert m["effective_compute"] == 2500
    assert m["ledger_volume"] == 10500


def test_visible_split_precedence_and_bundled_default():
    m = compute_usage_metrics(100, 0, 50, visible_tokens=20)
    assert m["reasoning"] == 30 and m["visible_output"] == 20
    m2 = compute_usage_metrics(100, 0, 50)
    assert m2["reasoning"] == 0 and m2["visible_output"] == 50
    assert m2["effective_compute"] == 150


def test_metric_contradictions_rejected():
    with pytest.raises(ContractError):
        compute_usage_metrics(100, 200, 10)
    with pytest.raises(ContractError):
        compute_usage_metrics(100, 0, 50, reasoning_tokens=51)
    with pytest.raises(ContractError):
        compute_usage_metrics(100, 0, 50, visible_tokens=-1)


def test_settlement_idempotent_under_replay():
    ledger = SettlementLedger()
    rec = {
        "tenant": "t1",
        "work_item_id": "W1",
        "attempt_id": "a1",
        "turn_id": "u1",
        "request_id": "r1",
        "usage": {"prompt_total": 100, "prompt_cached": 0, "completion_total": 10},
    }
    first = ledger.settle(rec)
    again = ledger.settle(dict(rec))
    assert again is first
    assert ledger.replays == 1
    assert len(ledger.settlements()) == 1


def test_new_request_id_billed_even_when_failed():
    ledger = SettlementLedger()
    base = {"tenant": "t1", "work_item_id": "W1", "attempt_id": "a1", "turn_id": "u1"}
    ledger.settle(
        {
            **base,
            "request_id": "r1",
            "usage": {"prompt_total": 10, "prompt_cached": 0, "completion_total": 0},
        }
    )
    failed = ledger.settle(
        {
            **base,
            "request_id": "r2",
            "status": "failed",
            "usage": {"prompt_total": 30, "prompt_cached": 0, "completion_total": 0},
        }
    )
    assert failed["status"] == "failed"
    assert failed["metrics"]["effective_compute"] == 30, "failed attempts are still billed"
    assert ledger.totals()["t1"]["requests"] == 2


def test_incomplete_keeps_lower_bound_never_zero():
    ledger = SettlementLedger()
    s = ledger.settle(
        {
            "tenant": "t1",
            "work_item_id": "W1",
            "attempt_id": "a1",
            "turn_id": "u1",
            "request_id": "r1",
            "status": "incomplete",
            "usage": {"prompt_total": 120, "prompt_cached": 20, "completion_total": 5},
        }
    )
    assert s["status"] == "incomplete"
    assert s["metrics"]["effective_compute"] == 105


def test_unattributable_stays_unattributed():
    ledger = SettlementLedger()
    assert ledger.settle({"work_item_id": "W1", "request_id": "r1", "usage": {}}) is None
    assert ledger.settle({"tenant": "t1", "request_id": "r2", "usage": {}}) is None
    assert len(ledger.unattributed) == 2
    assert ledger.totals() == {}


def test_tenant_isolation_same_named_tasks():
    ledger = SettlementLedger()
    for tenant in ("a", "b"):
        ledger.settle(
            {
                "tenant": tenant,
                "work_item_id": "T-100",
                "attempt_id": "a1",
                "turn_id": "t1",
                "request_id": "r1",
                "usage": {"prompt_total": 100, "prompt_cached": 0, "completion_total": 10},
            }
        )
    totals = ledger.totals()
    assert set(totals) == {"a", "b"}, "same-named work items must not merge across tenants"
    assert totals["a"]["requests"] == 1 and totals["b"]["requests"] == 1


def test_budget_naming_migration():
    migrated = migrate_budget_name({"max_uncached_tokens": 4000, "max_turns": 5})
    assert migrated == {"max_compute_tokens": 4000, "max_turns": 5}
    assert BudgetLimits(**migrated).max_compute_tokens == 4000


def test_budget_limits_validation():
    with pytest.raises(ContractError):
        BudgetLimits(max_compute_tokens=-1)


def test_fixture_version_guard(tmp_path):
    bad = tmp_path / "bad.json"
    bad.write_text('{"version": "1.0", "records": []}')
    with pytest.raises(ContractError):
        load_fixture(str(bad))


def test_shared_fixture_machine_assertions():
    fixture = load_fixture(os.path.abspath(FIXTURE))
    assert fixture["version"] == METRICS_SCHEMA_VERSION
    ledger = SettlementLedger()
    for rec in fixture["records"]:
        ledger.settle(rec)
    for rec in fixture["duplicate_deliveries"]:
        ledger.settle(rec)
    expected = fixture["expected"]
    # Duplicate delivery changed nothing; unattributable kept out of totals.
    assert ledger.totals() == expected["totals"]
    assert ledger.coverage() == expected["coverage"]
    # The design-example record asserts the U/O/R/E/L split end to end.
    r1 = next(s for s in ledger.settlements() if s["key"]["request_id"] == "r1")
    assert r1["metrics"]["effective_compute"] == 2500
    assert r1["metrics"]["ledger_volume"] == 10500
