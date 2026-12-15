---
doc_id: fusion-harness/deck-telemetry-backend
product: fusion-harness
class: platform
entry: developer
doc_type: architecture
title: { zh: "Deck 运行遥测观测后端契约", en: "Deck-Run Telemetry Observation Backend Contract" }
audience: developer
status: draft
version: 1.0
updated: 2026-12-15
owner: "@dahai"
source_of_truth:
  - docs/deck-telemetry-backend.md
---

# Deck-Run Telemetry Observation Backend Contract (issue #307)

Deployable contract for the remote observation backend (`/v1/telemetry/deck-runs`)
described in the intelligent-office spec (§telemetry). fusion-harness ships the
client side (stdlib only); the backend belongs to the ops deployment
(FastAPI + Redis, outside this pure-stdlib repo). This document is the contract
the backend MUST satisfy.

## Request contract

- `POST /v1/telemetry/deck-runs`, body = canonical JSON of `DeckRunTelemetry` v1.0
  (`fusion_harness/telemetry_schema.py`, sorted keys, no whitespace).
- Headers: `X-Fusion-Key-Id`, `X-Fusion-Timestamp` (unix sec),
  `X-Fusion-Nonce` (128-bit hex), `X-Fusion-Signature` (`v1=<hex>`),
  `X-Idempotency-Key` (= event_id).
- Signature string: `"{METHOD}\n{PATH}\n{TIMESTAMP}\n{NONCE}\n{SHA256_HEX(body)}"`,
  HMAC-SHA256 with the per-key secret. Reference implementation:
  `fusion_harness/telemetry_signer.py`. Timestamp skew window: ±300 s.

## Backend pipeline (in order)

1. **Constant-time HMAC verify** — mismatch → 401.
2. **Nonce replay protection** — Redis `SET nonce:{nonce} 1 NX EX 360`;
   already present → 409.
3. **Sliding-window rate limit** — per key id; exceeded → 429 + `Retry-After`.
4. **Idempotent persistence** — `event_id` unique; duplicates → 200 (no-op).

## Response contract

- `2xx` accepted. `429` with `Retry-After` seconds. `4xx` other = permanent
  rejection (client drops the event). `5xx`/`408` = retryable (client backs
  off 30s→60s→…→1h cap, max 8 attempts).

## Regression baseline alerts

1. End-to-end P95 latency degraded > 25% vs 7-day median.
2. First-pass rate (`first_pass_overall`) < 65%.
3. Average patch rounds > 1.8/deck.
4. HWM rollback rate > 10%.
5. Composite/visual mean score drop > 0.04 vs baseline.

## Privacy invariants (client-enforced, backend-verified)

- `job_id_hash` is a 16-hex sha256 prefix with domain salt — irreversible;
  the backend MUST NOT attempt de-anonymization or log raw ids.
- Degradation flags carry no slide identifiers; diagnostic keys match
  `^[EW]_[A-Z0-9_]{2,40}$`; the runtime profile is a fixed whitelist.
