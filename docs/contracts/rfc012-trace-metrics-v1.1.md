---
doc_id: fusion-harness/architecture/rfc012-metrics
product: fusion-harness
class: platform
entry: developer
doc_type: architecture
title: { zh: "RFC-012 阶段 0 · 用量/结果/cohort 契约", en: "RFC-012 Stage 0 Usage/Outcome/Cohort Contract" }
audience: developer
status: draft
version: 1.1
updated: 2026-12-08
owner: "@dahai"
source_of_truth:
  - docs/contracts/rfc012-trace-metrics-v1.1.md
---

# RFC-012 Stage 0 · Trace usage / outcome / cohort contract `TraceRecord.metrics@1.1`

Status: frozen contract (owner approval 2026-12-08). Reference implementation:
`fusion_harness/trace_metrics.py` (pure stdlib). Versioned fixtures:
`fixtures/rfc012/metrics-v1.1.json` with an independent validator
(`python3 -m fusion_harness.trace_metrics <fixture.json>` — exit 0 = contract
holds). Consumers: fusion-harness (stage 1b), fusion-mlx (stage 1a),
fusion-ops (stage 1c), fusion-eval (stage 3a), fusion-gateway (routing
receipts). Each consumer asserts the fixture with its own implementation;
the numbers below are the shared source of truth.

## 1. Metric definitions (design.md 口径裁决)

Effective compute is the RFC-012 denominator, not the PRD example's:

- `U = prompt_total - prompt_cached` (uncached input)
- `O` = visible output tokens; `R` = reasoning tokens. When the provider
  bundles reasoning into completion, split first
  (`R = completion_reasoning`, `O = completion_total - R`).
- `E = U + R + O` (effective compute — the hard budget unit)
- `L = prompt_total + R + O` (ledger volume)
- Tool input is a subset of prompt. Record `tool_tokens` for the bloat
  ratio (`bloat = Σtool/Σprompt`) but NEVER add it to E or L.
- Ratios divide aggregate totals, never averages of per-turn ratios:
  `cache = Σcached/Σprompt`, `waste = Σwasted_E/ΣE`,
  `thinking = ΣR/ΣO`. Zero denominator renders as unknown (`null`),
  never 0.
- No GPU wall-clock available → the field is `null` ("缺测"), never an
  end-to-end latency substitute. USD paid and local opportunity cost are
  separate columns; they are never summed into one "bill".

Worked example (from design.md): input 10,000, cached 8,000, reasoning
300, visible output 200 → `U=2,000`, `E=2,500`, `L=10,500`. E is NOT 10,500.

## 2. Settlement identity and idempotency

One settlement per `(tenant, work_item_id, attempt_id, turn_id, request_id)`.

- Replay of the same delivery (same identity tuple) is a no-op: totals
  unchanged. Duplicate delivery is expected at-least-once transport
  behavior, not an error.
- Every NEW model request gets a fresh `request_id` — including failed
  ones. A failed request with partial usage is billed at its known lower
  bound.
- Usage that cannot be correlated (missing tenant or work item identity)
  lands in the `unattributed` bucket. It is never guessed onto a task,
  never dropped, never counted as free.
- Streaming settles on the final frame. Cancel / timeout / crash keeps
  the known lower bound with `status: "incomplete"` — never 0, never
  guessed-complete.
- Legacy traces (pre-1.1) read missing numeric fields as `null` and
  surface `coverage` (fraction of settlements with full fields). Missing
  evidence blocks promotion decisions downstream — it is never imputed.

## 3. Budget naming (versioned)

`max_compute_tokens` replaces the ambiguous `max_uncached_tokens` as the
hard-cap field name (unit: E). Readers accept the legacy name only by
mapping it to U-budget explicitly marked `budget_semantics: "uncached"`.
Policy transitions (WARN_COMPACT / DEGRADE / CIRCUIT_BREAK) are emitted
as records only in stage 1b; enforcement is stage 2a.

## 4. Cross-entry attribution (consumer-facing summary)

Console→worker dispatch carries the parent `work_item_id` with
`entry: "fusion-console"` and executor role (`brain` / `worker`). Parent
totals are the sum of unique gateway requests across roles — console-side
aggregates are views, never added on top. Worker failure + retry keeps
both attempts; the parent resolves at most once after final verification.

## 5. Fixture contract

`fixtures/rfc012/metrics-v1.1.json` pins: `schema_version`, metric cases
(bundled/split reasoning, cache hits), legacy trace, cancellation with
lower bound, duplicate delivery, new-request-after-failure, tool-token
subset, two tenants with the same task name, unattributable usage. Each
case carries `expected` per-tenant totals. The validator recomputes every
expected number from raw usage via the formulas in §1 — an implementation
that disagrees with any expected value fails the fixture.
