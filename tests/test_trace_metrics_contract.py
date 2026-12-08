# RFC-012 stage 0 contract tests (issue #278): the fixture is the shared
# truth for harness/gateway/ops/eval — these tests pin the reference
# implementation to it and cover the identity/idempotency rules directly.

import json
from pathlib import Path

import pytest

from fusion_harness.trace_metrics import (
    SCHEMA_VERSION,
    STATUS_INCOMPLETE,
    SettlementLedger,
    settle_usage,
    validate_fixture,
)

FIXTURE = Path(__file__).resolve().parent.parent / "fixtures" / "rfc012" / "metrics-v1.1.json"


def test_fixture_validates():
    errors = validate_fixture(str(FIXTURE))
    assert errors == []


def test_settled_metrics_carry_schema_version():
    settled = settle_usage(
        {
            "prompt_total": 100,
            "prompt_cached": 0,
            "completion_total": 10,
            "completion_reasoning": 0,
            "status": "complete",
        }
    )
    assert settled["schema_version"] == SCHEMA_VERSION
    assert settled["effective_compute"] == 110


def test_cached_above_prompt_rejected():
    with pytest.raises(ValueError):
        settle_usage({"prompt_total": 10, "prompt_cached": 20})


def test_reasoning_above_completion_rejected():
    with pytest.raises(ValueError):
        settle_usage({"prompt_total": 10, "completion_total": 5, "completion_reasoning": 9})


def test_replay_is_idempotent_across_ledger_instances():
    record = {
        "tenant": "acme",
        "work_item_id": "WI-1",
        "attempt_id": "a",
        "turn_id": "t",
        "request_id": "r",
        "prompt_total": 100,
        "prompt_cached": 0,
        "completion_total": 10,
        "completion_reasoning": 0,
        "status": "complete",
    }
    first = SettlementLedger()
    assert first.add(record) is True
    assert first.add(record) is False
    assert len(first) == 1
    replay = SettlementLedger()
    replay.add(record)
    assert replay.totals()["effective_compute"] == first.totals()["effective_compute"]


def test_incomplete_never_zero():
    settled = settle_usage(
        {
            "tenant": "acme",
            "work_item_id": "WI-2",
            "prompt_total": 400,
            "prompt_cached": 0,
            "completion_total": 120,
            "status": STATUS_INCOMPLETE,
        }
    )
    assert settled["status"] == STATUS_INCOMPLETE
    assert settled["effective_compute"] == 400


def test_tool_tokens_never_added_to_compute():
    settled = settle_usage(
        {
            "prompt_total": 10000,
            "prompt_cached": 8000,
            "completion_total": 500,
            "completion_reasoning": 300,
            "tool_tokens": 2500,
            "status": "complete",
        }
    )
    assert settled["effective_compute"] == 2500
    assert settled["tool_input_added"] is False


def test_ledger_rejects_negative_tokens_as_null():
    settled = settle_usage({"prompt_total": -5, "completion_total": 10})
    assert settled["prompt_total"] is None


def test_fixture_covers_all_contract_cases():
    doc = json.loads(FIXTURE.read_text(encoding="utf-8"))
    names = {c["name"] for c in doc["cases"]}
    assert "reasoning_bundled_worked_example" in names
    assert "legacy_trace_missing_fields" in names
    assert "cancelled_keeps_lower_bound" in names
    assert "duplicate_delivery_replayed" in names
    assert "retry_new_request_ids_billed" in names
    assert "unattributable_usage" in names
