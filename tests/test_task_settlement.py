import json
import sqlite3
from pathlib import Path
from types import SimpleNamespace

import pytest

from fusion_harness.funnels import LLMFunnel
from fusion_harness.post_llm_push import PostLlmDispatcher, PostLlmEvent
from fusion_harness.service import HarnessService
from fusion_harness.sidecar import BudgetStub
from fusion_harness.telemetry_spool import TelemetrySpool
from fusion_harness.uds_ingest import UdsIngestServer
from fusion_harness.usage_query import UsageLedger
from fusion_harness.work_context import WorkContext, bind, fan_out, retry_context


@pytest.fixture
def settlement():
    path = Path(__file__).resolve().parents[1] / "fixtures/rfc012/task-settlement-v1.json"
    return json.loads(path.read_text(encoding="utf-8"))


def test_job_roundtrip_and_child_attempts(settlement):
    job = {key: value for key, value in settlement["task_identity"].items() if key != "request_id"}
    job["arm"] = "fixture-arm"
    ctx = bind(SimpleNamespace(), WorkContext.from_record(job))
    assert ctx.work_context.to_record() == job
    children = fan_out(ctx, 2) + [retry_context(ctx)]
    assert len({child.attempt_id for child in children} | {job["attempt_id"]}) == 4
    for child in children:
        assert child.to_record() == {**job, "attempt_id": child.attempt_id}


@pytest.mark.parametrize("with_budget", [False, True], ids=["no-budget", "budget"])
def test_funnel_and_sqlite_roundtrip(settlement, tmp_path, with_budget):
    identity = settlement["task_identity"]
    work = WorkContext.from_record({k: v for k, v in identity.items() if k != "request_id"})
    ctx = bind(
        SimpleNamespace(
            graph_id="legacy-graph-7",
            request_id=settlement["request_id"],
            **{k: v for k, v in settlement["trace_context"].items() if k != "work_item_id"},
        ),
        work,
    )
    path = str(tmp_path / "usage.db")
    ledger = UsageLedger(path)
    responses = []
    legacy = []
    budget = BudgetStub() if with_budget else None

    def settlement_sink(event):
        responses.append(event.to_payload())
        ledger.record_post_llm(event, tenant_id="tenant-19")

    LLMFunnel(
        budget_ref=budget,
        provider="fixture-provider",
        post_llm_dispatcher=SimpleNamespace(dispatch=legacy.append),
        settlement_sink=settlement_sink,
    ).post_llm(
        ctx,
        model="fixture-model",
        usage={"prompt_tokens": 10, "prompt_cached": 3, "completion_tokens": 2},
    )
    assert responses == [settlement]
    assert legacy == [], "the same call must not be billed on both paths"
    ledger.close()
    ledger = UsageLedger(path)
    rows = ledger.query(tenant_id="tenant-19", session_id="session-37", trace_id="trace-47")["rows"]
    assert rows[0]["task_identity"] == identity
    assert ledger.query(session_id="work-item-13")["rows"] == []
    assert ledger.record_post_llm(responses[0], tenant_id="tenant-19") is False
    ledger.close()


@pytest.mark.parametrize("with_budget", [False, True], ids=["no-budget", "budget"])
def test_anthropic_cache_usage_settles_to_sqlite(settlement, tmp_path, with_budget):
    work = WorkContext.from_record(settlement["task_identity"])
    ctx = bind(SimpleNamespace(request_id=settlement["request_id"]), work)
    budget = BudgetStub() if with_budget else None
    ledger = UsageLedger(str(tmp_path / "usage.db"))
    payloads = []

    def settle(event):
        assert ledger.record_post_llm(event, tenant_id="tenant-19")
        payloads.append(event.to_payload())

    try:
        LLMFunnel(budget_ref=budget, settlement_sink=settle).post_llm(
            ctx,
            model="fixture-model",
            usage={
                "input_tokens": 100,
                "cache_read_input_tokens": 80,
                "cache_creation_input_tokens": 20,
                "output_tokens": 50,
            },
        )
        [row] = ledger.query(tenant_id="tenant-19")["rows"]
        assert (row["tokens_in"], row["tokens_out"]) == (120, 50)
        [payload] = payloads
        assert (payload["raw_tokens"], payload["cached_tokens"]) == (250, 80)
        assert (payload["prompt_total"], payload["metered_tokens"]) == (200, 170)
        if budget is not None:
            assert budget.spent_tokens == 170
    finally:
        ledger.close()


def test_explicit_sink_mints_distinct_call_ids_and_leaves_unbound_calls_legacy(settlement):
    work = WorkContext.from_record(settlement["task_identity"])
    versioned = []
    legacy = []
    funnel = LLMFunnel(
        settlement_sink=lambda event: versioned.append(event.to_payload()),
        post_llm_dispatcher=SimpleNamespace(
            dispatch=lambda event: legacy.append(event.to_payload())
        ),
    )
    ctx = bind(SimpleNamespace(turn_id="one-turn"), work)
    for _ in range(2):
        funnel.post_llm(ctx, model="m", usage={"prompt_tokens": 2})
    funnel.post_llm(SimpleNamespace(), model="m", usage={"prompt_tokens": 2})
    assert len({p["request_id"] for p in versioned}) == 2
    assert all(p["task_identity"]["request_id"] == p["request_id"] for p in versioned)
    assert len(legacy) == 1 and "schema" not in legacy[0]


def test_trusted_sink_failure_is_visible_without_fallback(settlement):
    work = WorkContext.from_record(settlement["task_identity"])
    ctx = bind(SimpleNamespace(request_id=settlement["request_id"]), work)
    attempted = []
    dispatched = []

    def fail_write(event):
        attempted.append(event.request_id)
        raise sqlite3.OperationalError("usage ledger unavailable")

    funnel = LLMFunnel(
        settlement_sink=fail_write,
        post_llm_dispatcher=SimpleNamespace(dispatch=dispatched.append),
    )
    with pytest.raises(sqlite3.OperationalError, match="usage ledger unavailable"):
        funnel.post_llm(ctx, model="m", usage={"prompt_tokens": 2})
    assert attempted == [settlement["request_id"]]
    assert dispatched == []
    assert funnel.meter()["calls"] == 1


@pytest.mark.parametrize("available", [False, True])
def test_bound_funnel_preserves_legacy_delivery_and_spooling(
    settlement, tmp_path, monkeypatch, available
):
    class ObservedDispatcher(PostLlmDispatcher):
        def dispatch(self, event):
            calls.append(event.to_payload())
            result = super().dispatch(event)
            results.append(result)
            return result

    calls = []
    results = []
    sent = []

    def send(endpoint, payload, timeout):
        if not available:
            raise ConnectionRefusedError("subscriber unavailable")
        sent.append(payload)

    monkeypatch.setattr("fusion_harness.post_llm_push._uds_send", send)
    spool = TelemetrySpool(str(tmp_path / "spool.db"))
    dispatcher = ObservedDispatcher(spool=spool)
    dispatcher.subscribe("legacy.sock")
    work = WorkContext.from_record(settlement["task_identity"])
    trace = settlement["trace_context"]
    ctx = bind(
        SimpleNamespace(
            graph_id=trace["work_item_id"],
            request_id=settlement["request_id"],
            **{k: v for k, v in trace.items() if k != "work_item_id"},
        ),
        work,
    )
    try:
        LLMFunnel(provider="fixture-provider", post_llm_dispatcher=dispatcher).post_llm(
            ctx,
            model="fixture-model",
            usage={"prompt_tokens": 10, "prompt_cached": 3, "completion_tokens": 2},
        )
        legacy = {k: v for k, v in settlement.items() if k not in {"schema", "task_identity"}}
        assert calls == [legacy]
        if available:
            assert sent == [legacy]
            assert results == [{"pushed": ["legacy.sock"], "spooled": False}]
            assert spool.size() == 0
        else:
            assert sent == []
            assert results == [{"pushed": [], "spooled": True}]
            assert [json.loads(body) for _, body in spool.due()] == [
                {"event": legacy, "delivered": []}
            ]
    finally:
        spool.close()


@pytest.mark.parametrize("spooling", [False, True])
def test_legacy_dispatcher_never_sends_or_spools_declared_settlement(
    settlement, tmp_path, monkeypatch, spooling
):
    sent = []
    monkeypatch.setattr(
        "fusion_harness.post_llm_push._uds_send",
        lambda endpoint, payload, timeout: sent.append(payload),
    )
    spool = TelemetrySpool(str(tmp_path / "spool.db")) if spooling else None
    dispatcher = PostLlmDispatcher(spool=spool)
    dispatcher.subscribe("legacy.sock")
    event = PostLlmEvent(**{k: v for k, v in settlement.items() if k != "schema"})
    result = dispatcher.dispatch(event)
    assert sent == []
    assert result == {"pushed": [], "spooled": False, "blocked": "authenticated_sink_required"}
    if spool is not None:
        assert spool.size() == 0
        spool.close()


@pytest.mark.parametrize("shape", ["raw", "envelope", "previously_delivered", "damaged_envelope"])
def test_legacy_dispatcher_does_not_replay_preexisting_declared_settlement(
    settlement, tmp_path, monkeypatch, shape
):
    sent = []
    monkeypatch.setattr(
        "fusion_harness.post_llm_push._uds_send",
        lambda endpoint, payload, timeout: sent.append(payload),
    )
    spool = TelemetrySpool(str(tmp_path / "spool.db"))
    delivered = {"envelope": [], "previously_delivered": ["legacy.sock"], "damaged_envelope": None}
    queued = settlement if shape == "raw" else {"event": settlement, "delivered": delivered[shape]}
    spool.push("versioned-pending", json.dumps(queued).encode())
    legacy = {"request_id": "legacy-request", "model": "m", "metered_tokens": 7}
    spool.push("legacy-pending", json.dumps(legacy).encode())
    dispatcher = PostLlmDispatcher(spool=spool)
    dispatcher.subscribe("legacy.sock")
    try:
        assert dispatcher.replay(max_batch=1) == 1
        assert sent == [legacy]
        assert [key for key, _ in spool.due()] == ["versioned-pending"]
        assert dispatcher.replay() == 0
    finally:
        spool.close()


@pytest.mark.parametrize("persistent", [False, True])
def test_tenant_scope_exact_replay_and_conflict(settlement, tmp_path, persistent):
    ledger = UsageLedger(str(tmp_path / "usage.db") if persistent else "")
    assert ledger.record_post_llm(settlement, tenant_id="tenant-19")
    other = {
        **settlement,
        "task_identity": {**settlement["task_identity"], "tenant_id": "tenant-b"},
    }
    assert ledger.record_post_llm(other, tenant_id="tenant-b")
    assert ledger.record_post_llm(settlement, tenant_id="tenant-19") is False
    for change in ("task_id", "attempt_id", "idempotency_key", "trace_id"):
        conflict = {**settlement, "task_identity": {**settlement["task_identity"], change: "other"}}
        with pytest.raises(ValueError, match="conflicting settlement"):
            ledger.record_post_llm(conflict, tenant_id="tenant-19")
    with pytest.raises(ValueError, match="conflicting settlement"):
        ledger.record_post_llm({**settlement, "raw_tokens": 13}, tenant_id="tenant-19")
    assert len(ledger.query(tenant_id="tenant-19")["rows"]) == 1
    assert len(ledger.query(tenant_id="tenant-b")["rows"]) == 1
    ledger.close()


@pytest.mark.parametrize("key", ["task_id", "request_id", "attempt_id"])
def test_declared_settlement_rejects_missing_identity(settlement, key):
    del settlement["task_identity"][key]
    ledger = UsageLedger()
    with pytest.raises(ValueError, match=key):
        ledger.record_post_llm(settlement, tenant_id="tenant-19")
    assert ledger.query()["rows"] == []


def test_declared_settlement_needs_authoritative_tenant(settlement):
    ledger = UsageLedger()
    with pytest.raises(ValueError, match="authoritative tenant"):
        ledger.record_post_llm(settlement)
    with pytest.raises(ValueError, match="tenant mismatch"):
        ledger.record_post_llm(settlement, tenant_id="wrong-tenant")
    assert ledger.query()["rows"] == []


@pytest.mark.parametrize("persistent", [False, True])
@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("completion_tokens", -5),
        ("cached_tokens", -1),
        ("generation_duration_ms", -3),
        ("prompt_total", "10"),
        ("metered_tokens", True),
        ("raw_tokens", 12.5),
        ("model", ""),
        ("abort", "false"),
    ],
)
def test_raw_versioned_usage_rejected_before_writing(
    settlement, tmp_path, persistent, field, value
):
    path = str(tmp_path / "usage.db") if persistent else ""
    ledger = UsageLedger(path)
    try:
        with pytest.raises(ValueError, match=field):
            ledger.record_post_llm({**settlement, field: value}, tenant_id="tenant-19")
        assert ledger.query()["rows"] == []
        assert ledger.record_post_llm(settlement, tenant_id="tenant-19")
    finally:
        ledger.close()


@pytest.mark.parametrize("cost_usd", ["unknown", -0.01, float("inf"), True])
def test_invalid_settlement_cost_cannot_poison_ledger(settlement, tmp_path, cost_usd):
    ledger = UsageLedger(str(tmp_path / "usage.db"))
    try:
        with pytest.raises(ValueError, match="cost_usd"):
            ledger.record_post_llm(settlement, cost_usd=cost_usd, tenant_id="tenant-19")
        assert ledger.query()["rows"] == []
        assert ledger.record_post_llm(settlement, cost_usd=0.01, tenant_id="tenant-19")
        assert ledger.query()["total"]["cost_usd"] == 0.01
    finally:
        ledger.close()


@pytest.mark.parametrize("service_type", [HarnessService, UdsIngestServer])
def test_socket_rejects_declared_identity_without_authenticated_origin(settlement, service_type):
    ledger = UsageLedger()
    service = service_type(socket_path="unused.sock", ledger=ledger)
    dispatch = getattr(service, "dispatch_line", None) or service._dispatch_line
    reply = dispatch(json.dumps({"method": "post_llm", "id": 1, "params": settlement}).encode())
    assert not reply.get("ok", False)
    assert "authoritative tenant" in str(reply["error"])
    assert ledger.query()["rows"] == []


@pytest.mark.parametrize("service_type", [HarnessService, UdsIngestServer])
def test_socket_cannot_read_declared_settlement_without_authenticated_origin(
    settlement, service_type
):
    ledger = UsageLedger()
    assert ledger.record_post_llm(settlement, tenant_id="tenant-19")
    service = service_type(socket_path="unused.sock", ledger=ledger)
    dispatch = getattr(service, "dispatch_line", None) or service._dispatch_line
    request = {"method": "usage.query", "id": 1, "params": {"tenant_id": "tenant-19"}}
    reply = dispatch(json.dumps(request).encode())
    assert reply["result"]["rows"] == []
    assert reply["result"]["total"] == {"tokens_in": 0, "tokens_out": 0, "cost_usd": 0}


@pytest.mark.parametrize("service_type", [HarnessService, UdsIngestServer])
def test_legacy_ingest_does_not_treat_payload_tenant_as_authoritative(service_type):
    ledger = UsageLedger()
    service = service_type(socket_path="unused.sock", ledger=ledger)
    dispatch = getattr(service, "dispatch_line", None) or service._dispatch_line
    event = {
        "event_id": "legacy-id",
        "tenant_id": "claimed-tenant",
        "organization_id": "claimed-org",
        "model": "legacy-model",
        "trace_context": {"work_item_id": "legacy-session", "dispatch_id": "legacy-trace"},
    }
    reply = dispatch(json.dumps({"method": "post_llm", "params": event}).encode())
    assert reply["ok"] and not reply["deduped"]
    event["tenant_id"] = "another-claim"
    replay = dispatch(json.dumps({"method": "post_llm", "params": event}).encode())
    assert replay["deduped"]
    if isinstance(service, UdsIngestServer):
        assert service.flush() == 1
    rows = ledger.query(session_id="legacy-session", trace_id="legacy-trace")["rows"]
    assert len(rows) == 1 and "task_identity" not in rows[0]
    assert ledger.query(tenant_id="claimed-tenant")["rows"] == []
    query = {"method": "usage.query", "params": {"tenant_id": "claimed-tenant"}}
    assert len(dispatch(json.dumps(query).encode())["result"]["rows"]) == 1


def test_buffered_ingest_rejects_conflicting_legacy_replay():
    ledger = UsageLedger()
    service = UdsIngestServer(socket_path="unused.sock", ledger=ledger)
    event = {"request_id": "r1", "model": "m", "metered_tokens": 9}
    assert service.ingest_post_llm(event)["ok"]
    assert service.ingest_post_llm(dict(event))["deduped"]
    assert not service.ingest_post_llm({**event, "metered_tokens": 8})["ok"]
    assert service.flush() == 1
    assert ledger.query()["total"]["tokens_in"] == 9


def test_buffered_ingest_checks_durable_replays_before_acknowledging(tmp_path):
    path = str(tmp_path / "usage.db")
    ledger = UsageLedger(path)
    event = {"request_id": "r1", "model": "m", "metered_tokens": 9}
    assert ledger.record_post_llm(event, tenant_id="")
    ledger.close()
    ledger = UsageLedger(path)
    service = UdsIngestServer(socket_path="unused.sock", ledger=ledger)
    assert not service.ingest_post_llm({**event, "metered_tokens": 8})["ok"]
    assert service.ingest_post_llm(event)["deduped"]
    assert service.flush() == 0
    assert ledger.query()["total"]["tokens_in"] == 9
    ledger.close()


def test_late_buffer_conflict_cannot_poison_replay_acknowledgements():
    ledger = UsageLedger()
    service = UdsIngestServer(socket_path="unused.sock", ledger=ledger)
    settled = {"request_id": "r1", "model": "m", "metered_tokens": 9}
    conflict = {**settled, "metered_tokens": 8}
    assert service.ingest_post_llm(conflict)["ok"]
    assert ledger.record_post_llm(settled, tenant_id="")
    assert service.flush() == 0
    assert not service.ingest_post_llm(conflict)["ok"]
    assert service.ingest_post_llm(settled)["deduped"]


@pytest.mark.parametrize("same_data", [False, True])
def test_batch_trigger_reports_ledger_result_before_reply(monkeypatch, same_data):
    ledger = UsageLedger()
    service = UdsIngestServer(socket_path="unused.sock", ledger=ledger, batch_size=1)
    settled = {"request_id": "r1", "model": "m", "metered_tokens": 9}
    submitted = {**settled, "metered_tokens": 9 if same_data else 8}
    record = ledger.record_post_llm

    def record_after_other_writer(event, **kwargs):
        record(settled, tenant_id="")
        return record(event, **kwargs)

    monkeypatch.setattr(ledger, "record_post_llm", record_after_other_writer)
    reply = service.ingest_post_llm(submitted)
    if same_data:
        assert reply == {"ok": True, "event_id": "r1", "deduped": True}
    else:
        assert reply == {"ok": False, "error": "conflicting settlement replay"}
        assert not service.ingest_post_llm(submitted)["ok"]
    assert service.ingest_post_llm(settled)["deduped"]
    assert ledger.query()["total"]["tokens_in"] == 9


def test_batch_trigger_does_not_acknowledge_a_write_failure(monkeypatch):
    ledger = UsageLedger()
    service = UdsIngestServer(socket_path="unused.sock", ledger=ledger, batch_size=1)
    event = {"request_id": "r1", "model": "m", "metered_tokens": 9}

    def fail_write(*args, **kwargs):
        raise sqlite3.OperationalError("unavailable")

    with monkeypatch.context() as patch:
        patch.setattr(ledger, "record_post_llm", fail_write)
        assert service.ingest_post_llm(event) == {"ok": False, "error": "usage ledger unavailable"}
    assert ledger.query()["rows"] == []
    assert service.flush() == 1
    assert service.ingest_post_llm(event)["deduped"]


def test_requeued_event_rejects_conflicting_retry_before_recovery(monkeypatch):
    ledger = UsageLedger()
    service = UdsIngestServer(socket_path="unused.sock", ledger=ledger)
    event = {"request_id": "r1", "model": "m", "metered_tokens": 9}
    assert service.ingest_post_llm(event)["ok"]

    def fail_write(*args, **kwargs):
        raise sqlite3.OperationalError("unavailable")

    with monkeypatch.context() as patch:
        patch.setattr(ledger, "record_post_llm", fail_write)
        assert service.flush() == 0
        conflict = service.ingest_post_llm({**event, "metered_tokens": 8})
        assert conflict == {"ok": False, "error": "conflicting settlement replay"}
        for _ in range(2):
            exact = service.ingest_post_llm(event)
            assert exact["ok"] and not exact["deduped"]
    assert service.flush() == 1
    assert service.ingest_post_llm(event)["deduped"]
    assert ledger.query()["total"]["tokens_in"] == 9


@pytest.mark.parametrize("service_type", [HarnessService, UdsIngestServer])
def test_migrates_legacy_sqlite_without_rebilling_or_trusting_tenant_label(
    settlement, tmp_path, service_type
):
    path = str(tmp_path / "legacy.db")
    with sqlite3.connect(path) as old:
        old.executescript("""
            CREATE TABLE usage_rows (
                id INTEGER PRIMARY KEY AUTOINCREMENT, timestamp REAL NOT NULL, model TEXT NOT NULL,
                tokens_in INTEGER NOT NULL, tokens_out INTEGER NOT NULL, cost_usd REAL NOT NULL,
                source TEXT NOT NULL, trace_id TEXT NOT NULL, session_id TEXT NOT NULL,
                tenant_id TEXT NOT NULL, raw_tokens INTEGER NOT NULL, cached_tokens INTEGER NOT NULL,
                request_id TEXT NOT NULL
            );
            CREATE UNIQUE INDEX idx_usage_request_id ON usage_rows(request_id) WHERE request_id != '';
            INSERT INTO usage_rows VALUES (
                1, 5, 'fixture-model', 7, 2, 0, 'agent:fixture-worker', 'dispatch-8',
                'legacy-graph-7', 'tenant-19', 12, 3, 'request-41'
            );
        """)
    ledger = UsageLedger(path)
    assert ledger.record_post_llm(settlement, tenant_id="tenant-19")
    ledger.close()
    ledger = UsageLedger(path)
    try:
        legacy = {k: v for k, v in settlement.items() if k not in {"schema", "task_identity"}}
        service = service_type(socket_path="unused.sock", ledger=ledger)
        dispatch = getattr(service, "dispatch_line", None) or service._dispatch_line
        request = {"method": "post_llm", "params": {**legacy, "tenant_id": "different-label"}}
        assert dispatch(json.dumps(request).encode())["deduped"]
        request["params"]["metered_tokens"] = 8
        assert "conflicting settlement" in str(dispatch(json.dumps(request).encode())["error"])
        if isinstance(service, UdsIngestServer):
            assert service.flush() == 0
        assert ledger.record_post_llm(legacy, tenant_id="tenant-19") is False
        assert ledger.record_post_llm(settlement, tenant_id="tenant-19") is False
        rows = ledger.query(tenant_id="tenant-19")["rows"]
        assert [r["task_identity"] for r in rows] == [settlement["task_identity"]]
        query = {"method": "usage.query", "params": {"tenant_id": "tenant-19"}}
        historical = dispatch(json.dumps(query).encode())["result"]["rows"]
        assert [r["timestamp"] for r in historical] == [5]
        assert ledger.query()["total"]["tokens_in"] == 14
    finally:
        ledger.close()
