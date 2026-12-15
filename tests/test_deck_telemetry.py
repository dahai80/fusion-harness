"""Issue #307 tests: deck-run telemetry — schema sanitization, HMAC signer
(replay window), spool (backoff schedule, poison discard), client (never
raises, disabled by default, re-sign on flush), collector projections."""

import json
import time

import pytest

from fusion_harness.telemetry_schema import (
    KNOWN_DEGRADATION_PREFIXES,
    DeckRunTelemetry,
    SanitizedRuntimeProfile,
    TelemetrySchemaError,
    sanitize_degradation_flags,
    sanitize_diagnostic_counts,
    sanitize_job_id,
)
from fusion_harness.telemetry_signer import (
    HEADER_IDEMPOTENCY,
    HEADER_NONCE,
    HEADER_SIGNATURE,
    HEADER_TIMESTAMP,
    SignatureError,
    sign_request,
    verify_request,
)
from fusion_harness.telemetry_spool import TelemetrySpool
from fusion_harness.telemetry_client import BenchTelemetryClient, DeckRunTelemetryCollector

PATH = "/v1/telemetry/deck-runs"


def test_sanitize_job_id_irreversible_and_stable():
    h1 = sanitize_job_id("job-123")
    h2 = sanitize_job_id("job-123")
    assert h1 == h2 and len(h1) == 16
    assert "job-123" not in h1
    with pytest.raises(TelemetrySchemaError):
        sanitize_job_id("")


def test_sanitize_degradation_strips_slide_suffix_and_unknown():
    flags = ["L1_DOWNGRADE:slide-7", "DEGRADED_PARTIAL_RESEARCH", "TOTALLY_UNKNOWN:x"]
    out = sanitize_degradation_flags(flags)
    assert out == ["L1_DOWNGRADE", "DEGRADED_PARTIAL_RESEARCH"]
    assert all(f in KNOWN_DEGRADATION_PREFIXES for f in out)


def test_sanitize_diagnostics_and_profile_projection():
    counts = {"E_RENDER_OVERLAP": 2, "raw message": 1, "W_LOW_DENSITY": 3}
    assert sanitize_diagnostic_counts(counts) == {"E_RENDER_OVERLAP": 2, "W_LOW_DENSITY": 3}
    profile = SanitizedRuntimeProfile.from_environment(
        {
            "route_mode": "deep_research",
            "page_count": 8,
            "hostname": "h",
            "disk_path": "/x",
            "username": "u",
        }
    )
    assert profile.route_mode == "deep_research" and profile.page_count == 8
    assert not any(v in ("h", "/x", "u") for v in profile.to_dict().values())


def test_signer_roundtrip_and_replay_window():
    body = {"event_id": "e1", "n": 1}
    headers = sign_request("POST", PATH, body, "key-1", "secret-1")
    assert verify_request("POST", PATH, body, headers, "secret-1")
    # Timestamp outside max_skew_sec -> reject.
    stale = sign_request("POST", PATH, body, "key-1", "secret-1", timestamp=int(time.time()) - 301)
    assert not verify_request("POST", PATH, body, stale, "secret-1")
    # Tampered body -> reject; wrong secret -> reject.
    assert not verify_request("POST", PATH, {"event_id": "e1", "n": 2}, headers, "secret-1")
    assert not verify_request("POST", PATH, body, headers, "wrong-secret")
    # Fresh nonce every signing — no cached header reuse.
    again = sign_request("POST", PATH, body, "key-1", "secret-1")
    assert again[HEADER_NONCE] != headers[HEADER_NONCE]
    assert again[HEADER_TIMESTAMP] >= headers[HEADER_TIMESTAMP]


def test_signer_malformed_headers_raise_loud():
    with pytest.raises(SignatureError):
        verify_request("POST", PATH, {}, {}, "s")
    with pytest.raises(SignatureError):
        verify_request(
            "POST",
            PATH,
            {},
            {HEADER_TIMESTAMP: "x", HEADER_SIGNATURE: "v1=abc", HEADER_NONCE: "n"},
            "s",
        )


def test_spool_backoff_schedule_and_poison_discard():
    import tempfile

    spool = TelemetrySpool(tempfile.mkdtemp() + "/spool.db", max_attempts=3)
    spool.push("e1", {"a": 1})
    assert spool.due() and spool.size() == 1
    t0 = time.time()
    discarded = spool.nack("e1")  # attempt 1 -> ~30s
    row = spool.conn.execute(
        "SELECT attempts, next_retry_at FROM telemetry_spool WHERE event_id='e1'"
    ).fetchone()
    assert row[0] == 1 and row[1] >= t0 + 29, "first backoff ~30s"
    assert not discarded
    spool.nack("e1")  # attempt 2 -> ~60s
    row = spool.conn.execute("SELECT attempts FROM telemetry_spool WHERE event_id='e1'").fetchone()
    assert row[0] == 2
    assert spool.nack("e1") is True, "attempt 3 discards the poison pill"
    assert spool.size() == 0
    spool.close()


def test_spool_retry_after_and_capacity():
    import tempfile

    spool = TelemetrySpool(tempfile.mkdtemp() + "/spool.db", max_events=2)
    spool.push("e1", {"n": 1})
    spool.push("e2", {"n": 2})
    spool.push("e3", {"n": 3})
    assert spool.size() == 2, "capacity drops oldest"
    ids = [e for e, _ in spool.due()]
    assert "e1" not in ids, "oldest event dropped first"
    spool.nack("e2", retry_after_sec=120)
    assert [e for e, _ in spool.due()] == ["e3"], "Retry-After defers the event"
    spool.close()


def test_client_disabled_by_default_and_emit_never_raises():
    client = BenchTelemetryClient()
    assert client.enabled is False
    assert client.emit("e1", {"x": 1}) == "disabled"
    # Enabled but unreachable: emit must not raise, must spool.
    import tempfile

    spool = TelemetrySpool(tempfile.mkdtemp() + "/spool.db")
    dead = BenchTelemetryClient("http://127.0.0.1:1", "k", "s", spool=spool, timeout_sec=0.3)
    assert dead.emit("e9", {"y": 2}) == "spooled"
    assert spool.size() == 1
    spool.close()


def test_client_classifies_and_re_signs_on_flush():
    import tempfile

    seen = []

    class FakeClient(BenchTelemetryClient):
        def _post(self, url, headers, body):
            seen.append((url, dict(headers), bytes(body)))
            return 200, None

    spool = TelemetrySpool(tempfile.mkdtemp() + "/spool.db")
    spool.push("evt-1", {"z": 1})
    client = FakeClient("http://bench.test", "kid", "sec", spool=spool)
    assert client.flush_spool() == 1
    assert spool.size() == 0
    url, headers, body = seen[0]
    assert url.endswith(PATH) and headers[HEADER_IDEMPOTENCY] == "evt-1"
    assert verify_request("POST", PATH, body, headers, "sec"), (
        "flushed request carries a fresh valid signature"
    )


def test_client_transport_classification():
    client = BenchTelemetryClient("http://b", "k", "s")
    assert client._classify(200) == "ok" and client._classify(204) == "ok"
    assert client._classify(429) == "retryable"
    assert client._classify(500) == "retryable" and client._classify(408) == "retryable"
    assert client._classify(400) == "permanent" and client._classify(404) == "permanent"


def test_collector_projections():
    collector = DeckRunTelemetryCollector("evt-42", "raw-job-9", "deep_research", 10)
    collector.record_stage_duration("research", 1234.5)
    collector.record_gate_pass("static", 0)
    collector.record_gate_pass("visual", 2)
    collector.record_gate_pass("research", 0)
    collector.record_degradations(["L3_MARGINAL_GAIN_STOP:slide-3", "unknown-flag"])
    collector.record_diagnostic_counts({"W_LOW_DENSITY": 4})
    collector.set_scores(0.9, 0.85, 0.88, 0.865)
    collector.set_usage(20000)
    collector.set_outcome(
        "DELIVERED", delivered_revision="r2", final_revision="r3", total_patch_calls=4
    )
    event = collector.finalize()
    assert isinstance(event, DeckRunTelemetry)
    assert event.first_pass_static and event.first_pass_research
    assert not event.first_pass_visual, "retry_count > 0 -> not first pass"
    assert event.first_pass_overall is False, "patch calls happened"
    assert event.hwm_rolled_back is True, "delivered revision != final revision"
    assert event.tokens_per_slide == 2000.0
    assert event.degradation_flags == ["L3_MARGINAL_GAIN_STOP"]
    assert event.job_id_hash != "raw-job-9" and len(event.job_id_hash) == 16
    clean = json.loads(event.to_json())
    assert "raw-job-9" not in json.dumps(clean) and "slide-3" not in json.dumps(clean)
