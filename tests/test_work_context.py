"""Work-item context propagation tests (issue #264, plan §2/§7)."""

import logging
from types import SimpleNamespace

from fusion_harness.funnels import LifecycleBus, LLMFunnel
from fusion_harness.work_context import (
    ContextualBudget,
    WorkContext,
    WorkContextError,
    bind,
    context_fields,
    fan_out,
    retry_context,
)

logging.getLogger().setLevel(logging.CRITICAL)


def _ctx(work_ctx=None, session="s1"):
    ns = SimpleNamespace(session_id=session)
    return bind(ns, work_ctx)


def test_context_round_trip_persists_with_job():
    wc = WorkContext(work_item_id="A17", attempt_id="a3", arm="B")
    rec = wc.to_record()
    assert rec == {"work_item_id": "A17", "attempt_id": "a3", "arm": "B"}
    wc2 = WorkContext.from_record(rec)
    assert wc2 == wc


def test_work_item_id_required():
    import pytest

    with pytest.raises(WorkContextError):
        WorkContext(work_item_id="")
    with pytest.raises(WorkContextError):
        WorkContext.from_record({"attempt_id": "a1"})


def test_fan_out_shares_item_distinct_attempts():
    wc = WorkContext(work_item_id="A17", attempt_id="a3", arm="B")
    kids = fan_out(_ctx(wc), 4)
    assert len(kids) == 4
    assert {k.work_item_id for k in kids} == {"A17"}
    assert len({k.attempt_id for k in kids}) == 4
    assert all(k.arm == "B" for k in kids)


def test_retry_keeps_work_item_new_attempt():
    wc = WorkContext(work_item_id="A17", attempt_id="a3")
    r1 = retry_context(_ctx(wc))
    r2 = retry_context(_ctx(wc))
    assert r1.work_item_id == "A17" and r2.work_item_id == "A17"
    assert r1.attempt_id != r2.attempt_id != "a3"
    # queue-recovery path: record round-trip still attaches to same item
    recovered = WorkContext.from_record(wc.to_record())
    assert recovered.work_item_id == "A17"


def test_absence_stays_absent():
    assert context_fields(_ctx(None)) == {}
    assert fan_out(_ctx(None), 3) == []
    assert retry_context(_ctx(None)) is None
    assert context_fields(None) == {}
    partial = WorkContext(work_item_id="A17")
    assert context_fields(_ctx(partial)) == {"work_item_id": "A17"}


def test_funnels_events_carry_context():
    wc = WorkContext(work_item_id="A17", attempt_id="a3", arm="B")
    bus = LifecycleBus()
    funnel = LLMFunnel(lifecycle_bus=bus, budget_ref=None)
    seen = []
    bus.subscribe(lambda e: seen.append(e))
    funnel.post_llm(
        _ctx(wc),
        node_label="n1",
        model="m",
        usage={"prompt_tokens": 10, "completion_tokens": 5},
        content="ok",
    )
    ev = [e for e in seen if e.event == "llm_after"][-1]
    assert ev.payload["work_item_id"] == "A17"
    assert ev.payload["attempt_id"] == "a3"
    assert ev.payload["arm"] == "B"


def test_funnels_events_without_context_have_no_keys():
    bus = LifecycleBus()
    funnel = LLMFunnel(lifecycle_bus=bus, budget_ref=None)
    seen = []
    bus.subscribe(lambda e: seen.append(e))
    funnel.post_llm(
        _ctx(None),
        node_label="n1",
        model="m",
        usage={"prompt_tokens": 1, "completion_tokens": 1},
        content="x",
    )
    ev = [e for e in seen if e.event == "llm_after"][-1]
    assert "work_item_id" not in ev.payload
    assert "attempt_id" not in ev.payload


class _InnerBudget:
    def __init__(self):
        self.calls = []
        self.spent_tokens = 0

    def record_usage(self, prompt_tokens, completion_tokens, graph_id=""):
        self.calls.append((prompt_tokens, completion_tokens, graph_id))
        self.spent_tokens += prompt_tokens + completion_tokens


def test_contextual_budget_parallel_subcalls_share_item():
    wc = WorkContext(work_item_id="A17", attempt_id="a3", arm="B")
    kids = fan_out(_ctx(wc), 3)
    inner = _InnerBudget()
    for k in kids:
        ContextualBudget(inner, k).record_usage(10, 5, graph_id="g1")
    assert len(inner.calls) == 3
    assert inner.spent_tokens == 45
    assert inner.calls[0][2] == "g1"


def test_contextual_budget_records_attributable_lines():
    wc = WorkContext(work_item_id="A17", attempt_id="a3", arm="B")
    inner = _InnerBudget()
    b = ContextualBudget(inner, wc)
    b.record_usage(100, 40)
    assert b.usage_records == [
        {
            "work_item_id": "A17",
            "attempt_id": "a3",
            "arm": "B",
            "prompt_tokens": 100,
            "completion_tokens": 40,
        }
    ]
    assert inner.calls == [(100, 40, "")]


def test_fanout_subcalls_bill_through_own_wrappers():
    wc = WorkContext(work_item_id="W1", attempt_id="a0", arm="")
    kids = fan_out(_ctx(wc), 2)
    inner = _InnerBudget()
    attributed = []
    for k in kids:
        wb = ContextualBudget(inner, k)
        wb.record_usage(7, 3)
        attributed.extend(wb.usage_records)
    items = {r["work_item_id"] for r in attributed}
    attempts = {r["attempt_id"] for r in attributed}
    assert items == {"W1"}
    assert len(attempts) == 2
