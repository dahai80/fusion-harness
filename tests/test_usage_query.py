"""Issue #335 tests: usage.query read-only RPC — ledger, filters, aggregation,
tenant isolation."""

import pytest

from fusion_harness.usage_query import UsageLedger, UsageQueryError


def _event(request_id, model, metered, cached, work_item="W1", dispatch="d1"):
    return {
        "request_id": request_id,
        "provider": "mlx",
        "model": model,
        "metered_tokens": metered,
        "raw_tokens": metered + 100,
        "cached_tokens": cached,
        "generation_duration_ms": 100,
        "trace_context": {"work_item_id": work_item, "dispatch_id": dispatch},
    }


def test_record_and_query_totals():
    ledger = UsageLedger()
    ledger.record_post_llm(_event("r1", "qwen", 1000, 100), cost_usd=0.01)
    ledger.record_post_llm(_event("r2", "qwen", 2000, 200), cost_usd=0.02)
    out = ledger.query()
    assert out["total"]["tokens_in"] == (900 + 1800), "uncached tokens summed"
    assert out["total"]["cost_usd"] == 0.03
    assert len(out["rows"]) == 2


def test_filter_by_session_and_trace():
    ledger = UsageLedger()
    ledger.record_post_llm(_event("r1", "m", 100, 0, work_item="W1", dispatch="d1"))
    ledger.record_post_llm(_event("r2", "m", 200, 0, work_item="W2", dispatch="d2"))
    assert len(ledger.query(session_id="W1")["rows"]) == 1
    assert len(ledger.query(trace_id="d2")["rows"]) == 1
    assert len(ledger.query(session_id="W1", trace_id="d2")["rows"]) == 0


def test_tenant_isolation():
    ledger = UsageLedger()
    ledger.record_post_llm(_event("r1", "m", 100, 0), tenant_id="tenant-A")
    ledger.record_post_llm(_event("r2", "m", 200, 0), tenant_id="tenant-B")
    a = ledger.query(tenant_id="tenant-A")
    assert len(a["rows"]) == 1 and a["rows"][0]["model"] == "m"
    assert ledger.query(tenant_id="tenant-C")["rows"] == [], "no cross-tenant leak"


def test_since_until_window():
    ledger = UsageLedger()
    ledger.record_post_llm(_event("r1", "m", 100, 0))
    now = ledger._memory[0].timestamp
    assert len(ledger.query(since=now - 1, until=now + 1)["rows"]) == 1
    assert ledger.query(since=now + 10)["rows"] == []


def test_hour_aggregation():
    ledger = UsageLedger()
    ledger.record_post_llm(_event("r1", "m", 100, 0))
    ledger.record_post_llm(_event("r2", "m", 200, 0))
    out = ledger.query(granularity="hour")
    assert len(out["rows"]) == 1, "same hour bucket aggregated"
    assert out["rows"][0]["tokens_in"] == 300


def test_granularity_validation():
    ledger = UsageLedger()
    with pytest.raises(UsageQueryError):
        ledger.query(granularity="week")


def test_sqlite_persistence_roundtrip():
    import tempfile

    path = tempfile.mkdtemp() + "/usage.db"
    ledger = UsageLedger(path)
    ledger.record_post_llm(_event("r1", "m", 500, 50), cost_usd=0.005, tenant_id="t1")
    ledger.close()
    ledger2 = UsageLedger(path)
    out = ledger2.query(tenant_id="t1")
    assert len(out["rows"]) == 1 and out["total"]["tokens_in"] == 450
    ledger2.close()
