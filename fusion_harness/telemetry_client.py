"""Opt-in deck-run telemetry client (issue #307).

Failure-isolated, zero-intrusion: `emit()` NEVER raises and never blocks
delivery — failures land in the bounded offline spool instantly. Transport
classification: 2xx ok; 429 retryable (Retry-After, default 60s); >=500 or
408 retryable; other 4xx permanent (drop); timeout/transport retryable.
A successful send triggers a background spool flush (max_batch=20) re-signed
with fresh timestamp/nonce. Client stays DISABLED until FUSION_BENCH_URL +
key material are configured.

Pure stdlib (urllib + threading for the fire-and-forget flush).
"""

import logging
import threading
import urllib.error
import urllib.request
from typing import Any, Dict, Optional, Tuple

from fusion_harness.telemetry_signer import HEADER_IDEMPOTENCY, sign_request
from fusion_harness.telemetry_spool import TelemetrySpool

logger = logging.getLogger(__name__)

DEFAULT_PATH = "/v1/telemetry/deck-runs"
DEFAULT_TIMEOUT_SEC = 3.0
DEFAULT_RETRY_AFTER = 60.0
FLUSH_BATCH = 20


class BenchTelemetryClient:
    def __init__(
        self,
        base_url: str = "",
        key_id: str = "",
        secret: str = "",
        spool: Optional[TelemetrySpool] = None,
        path: str = DEFAULT_PATH,
        timeout_sec: float = DEFAULT_TIMEOUT_SEC,
    ) -> None:
        self.enabled = bool(base_url and key_id and secret)
        self.base_url = base_url.rstrip("/")
        self.key_id = key_id
        self.secret = secret
        self.path = path
        self.timeout_sec = timeout_sec
        self.spool = spool
        if not self.enabled:
            logger.info("telemetry client disabled: FUSION_BENCH_URL/key not configured")

    def _post(self, url: str, headers: Dict[str, str], body: bytes) -> Tuple[int, Optional[float]]:
        """One HTTP POST. Returns (status, retry_after_sec). Raises only for
        unreachable/timeout — classified by the caller."""
        req = urllib.request.Request(url, data=body, headers=headers, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=self.timeout_sec) as resp:
                retry_after = resp.headers.get("Retry-After")
                return resp.status, float(retry_after) if retry_after else None
        except urllib.error.HTTPError as exc:
            retry_after = exc.headers.get("Retry-After") if exc.headers else None
            return exc.code, float(retry_after) if retry_after else None

    def _classify(self, status: int) -> str:
        if 200 <= status < 300:
            return "ok"
        if status == 429:
            return "retryable"
        if status >= 500 or status == 408:
            return "retryable"
        return "permanent"

    def emit(self, event_id: str, body: Any) -> str:
        """Send one event. Never raises, never blocks delivery: any failure
        lands in the spool. Returns 'sent' | 'spooled' | 'dropped' | 'disabled'."""
        if not self.enabled:
            return "disabled"
        from fusion_harness.telemetry_signer import canonical_body

        body_bytes = canonical_body(body)
        headers = sign_request("POST", self.path, body_bytes, self.key_id, self.secret)
        headers[HEADER_IDEMPOTENCY] = event_id
        try:
            status, retry_after = self._post(self.base_url + self.path, headers, body_bytes)
        except Exception as exc:  # noqa: BLE001 - emit is failure-isolated by contract
            logger.warning("telemetry emit %s transport failure: %s", event_id, exc)
            return self._spool(event_id, body_bytes)
        verdict = self._classify(status)
        if verdict == "ok":
            self._maybe_flush()
            return "sent"
        if verdict == "retryable":
            if status == 429 and retry_after is None:
                retry_after = DEFAULT_RETRY_AFTER
            return self._spool(event_id, body_bytes, retry_after)
        logger.warning("telemetry emit %s permanently rejected (%d); dropped", event_id, status)
        return "dropped"

    def _spool(self, event_id: str, body_bytes: bytes, retry_after: Optional[float] = None) -> str:
        if self.spool is None:
            logger.warning("telemetry emit %s failed with no spool configured; dropped", event_id)
            return "dropped"
        self.spool.push(event_id, body_bytes)
        if retry_after is not None:
            self.spool.nack(event_id, retry_after)  # schedule honoring Retry-After
        return "spooled"

    def _maybe_flush(self) -> None:
        if self.spool is None or not self.spool.size():
            return
        thread = threading.Thread(target=self.flush_spool, daemon=True)
        thread.start()

    def flush_spool(self, max_batch: int = FLUSH_BATCH) -> int:
        """Flush spooled events; each is RE-SIGNED with a fresh timestamp and
        nonce — cached signatures are never reused. Returns count sent."""
        if not self.enabled or self.spool is None:
            return 0
        sent = 0
        for event_id, body_bytes in self.spool.due()[:max_batch]:
            headers = sign_request("POST", self.path, body_bytes, self.key_id, self.secret)
            headers[HEADER_IDEMPOTENCY] = event_id
            try:
                status, retry_after = self._post(self.base_url + self.path, headers, body_bytes)
            except Exception as exc:  # noqa: BLE001 - flush is failure-isolated
                logger.warning("spool flush %s transport failure: %s", event_id, exc)
                self.spool.nack(event_id)
                continue
            verdict = self._classify(status)
            if verdict == "ok":
                self.spool.ack(event_id)
                sent += 1
            elif verdict == "retryable":
                if status == 429 and retry_after is None:
                    retry_after = DEFAULT_RETRY_AFTER
                self.spool.nack(event_id, retry_after)
            else:
                logger.warning(
                    "spool event %s permanently rejected (%d); dropped", event_id, status
                )
                self.spool.ack(event_id)
        return sent


class DeckRunTelemetryCollector:
    """Stage durations + first-pass flags + finalize() projection. Pure
    bookkeeping — zero I/O; hand the finalized event to the client."""

    def __init__(self, event_id: str, job_id: str, route_mode: str, page_count: int) -> None:
        from fusion_harness.telemetry_schema import (
            DeckRunTelemetry,
            SanitizedRuntimeProfile,
            sanitize_job_id,
        )

        self._schema = DeckRunTelemetry
        self._sanitize_job_id = sanitize_job_id
        self.event = DeckRunTelemetry(
            event_id=event_id,
            job_id_hash=sanitize_job_id(job_id),
            route_mode=route_mode,
            outcome="RUNNING",
            profile=SanitizedRuntimeProfile(route_mode=route_mode, page_count=page_count).to_dict(),
        )
        self._retry_counts: Dict[str, int] = {}

    def record_stage_duration(self, stage: str, duration_ms: float) -> None:
        self.event.stage_durations_ms[stage] = round(float(duration_ms), 2)

    def record_gate_pass(self, gate: str, retry_count: int) -> None:
        """first_pass_* recorded only when retry_count == 0."""
        self._retry_counts[gate] = retry_count
        if retry_count == 0 and gate in ("research", "static", "visual"):
            setattr(self.event, "first_pass_%s" % gate, True)

    def set_outcome(
        self,
        outcome: str,
        delivered_revision: str = "",
        final_revision: str = "",
        total_patch_calls: int = 0,
    ) -> None:
        self.event.outcome = outcome
        self.event.delivered_revision = delivered_revision
        self.event.final_revision = final_revision
        self.event.total_patch_calls = total_patch_calls
        self.event.hwm_rolled_back = bool(
            outcome == "DELIVERED"
            and delivered_revision
            and final_revision
            and delivered_revision != final_revision
        )
        self.event.first_pass_overall = bool(
            outcome == "DELIVERED"
            and total_patch_calls == 0
            and self.event.first_pass_static
            and self.event.first_pass_visual
        )

    def set_scores(self, research: float, static: float, visual: float, composite: float) -> None:
        self.event.gate_scores = {
            "research": round(research, 4),
            "static": round(static, 4),
            "visual": round(visual, 4),
            "composite": round(composite, 4),
        }

    def set_usage(self, total_tokens: int) -> None:
        page_count = int(self.event.profile.get("page_count", 0))
        self.event.tokens_per_slide = round(total_tokens / page_count, 1) if page_count else 0.0

    def record_degradations(self, flags) -> None:
        from fusion_harness.telemetry_schema import sanitize_degradation_flags

        self.event.degradation_flags = sanitize_degradation_flags(list(flags))

    def record_diagnostic_counts(self, counts: Dict[str, int]) -> None:
        from fusion_harness.telemetry_schema import sanitize_diagnostic_counts

        self.event.diagnostic_counts = sanitize_diagnostic_counts(counts)

    def finalize(self) -> Any:
        from fusion_harness.telemetry_schema import validate_event

        validate_event(self.event)
        return self.event
