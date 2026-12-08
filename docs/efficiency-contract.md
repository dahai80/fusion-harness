---
doc_id: fusion-harness/efficiency-contract
product: fusion-harness
class: platform
entry: developer
doc_type: architecture
title: { zh: "效率契约", en: "Efficiency Contract" }
audience: developer
status: draft
version: 1.1
updated: 2026-12-08
owner: "@dahai"
source_of_truth:
  - docs/efficiency-contract.md
requires:
  - docs/contract.md
---

# Efficiency Contract (RFC-012 stage 0, issue #278)

Frozen usage/outcome/cohort contracts shared by harness, gateway, ops and
eval. Design decisions: `fusion-efficiency/docs/design.md`; rollout plan:
`fusion-efficiency/docs/rollout.md`. Implementation:
`fusion_harness/efficiency_contract.py` (pure stdlib, deterministic).

## Metric formulas (the verdict)

| Metric | Formula | Note |
|---|---|---|
| U (uncached input) | `prompt_total - prompt_cached` | |
| R (reasoning) | explicit, or `completion_total - visible_tokens`, else 0 | split out of completion when bundled |
| O (visible output) | `completion_total - R` | |
| E (effective compute) | `U + R + O` | hard-cap denominator (`max_compute_tokens`) |
| L (ledger volume) | `prompt_total + R + O` | billed/ledger denominator |

Tool input is a prompt subset and is never added twice. Ratios divide
totals, never averages of per-turn ratios; zero denominators render as
unknown. Example: 10,000 input, 8,000 cached, 300 thinking, 200 visible
gives E = 2,500 (not 10,500).

## Write contract `TraceRecord.metrics@1.1`

- Exactly one settlement per `(tenant, work_item_id, attempt_id, turn_id,
  request_id)`; replaying the same delivery never double-counts.
- A new model request (including failed ones) gets a new `request_id` and
  is billed (`status: "failed"` still settles its real usage).
- Unattributable usage (missing tenant or work_item_id) stays in the
  `unattributed` bucket — never guessed.
- Streaming settles on the final frame; cancel/timeout/crash keeps the
  known lower bound marked `status: "incomplete"`, never 0.
- Legacy traces read missing fields as `null`; coverage is surfaced
  (`SettlementLedger.coverage()`), missing evidence never promotes.
- Versioned budget naming: `max_compute_tokens` (hard cap on E) replaces
  the ambiguous `max_uncached_tokens` (`migrate_budget_name()`).

## Shared versioned fixture

`fixtures/efficiency/trace_metrics_v1.1.json` — one fixture covering
reasoning completions, cache hits, failed requests, cancellations,
duplicate deliveries, same-named tasks under two tenants, and one
unattributable record. Its `expected` block (per-tenant totals, coverage)
is machine-assertable by harness, gateway, ops and eval independently
via `load_fixture()` + `SettlementLedger`. Consumers MUST verify the
fixture `version` equals their contract version before asserting.

## API surface

`compute_usage_metrics`, `SettlementLedger` (settle/totals/coverage),
`BudgetLimits`, `migrate_budget_name`, `load_fixture`, `ContractError`.

## Stage 1b: attribute attempts and settle against task budgets (#279)

`fusion_harness/budget_settlement.py` (record-only; enforcement is stage 2a):

- `TaskBudgetLedger` — per-task shared compute balance
  (`balance_max_compute_tokens`, hard cap on E). `plan_request()` reduces
  max_output or rejects BEFORE dispatch; `reserve()` holds
  uncached_estimate + max_output so parallel branches draw the same
  balance and can never exceed it; `settle()` charges real E and releases
  the unused difference; failed attempts bill their actual compute;
  idempotent on request_id — event replay yields identical totals.
- Cross-entry dispatches carry the parent `work_item_id` with distinct
  `entry_role` (brain) / `executor_role` (worker) fields; the parent
  total equals the sum of UNIQUE requests (`project_to_settlements`
  folds console-side aggregates through the request_id-keyed ledger —
  no double count).
- `TurnWasteTracker` — turn-level waste fields: repeated error
  signatures, protocol/format failures counted once per turn,
  compaction evidence.
- `propose_policy_transition()` — WARN_COMPACT / DEGRADE /
  CIRCUIT_BREAK as RECORDS ONLY (`enforced: false`), decision order per
  design: limit hit or 3rd repeated error without effective diff ->
  BREAK; 85% or 2nd repeated error -> DEGRADE; 70% or waste > 25% ->
  WARN_COMPACT (once per window). 20% waste is a report alert, never a
  runtime action.

## Stage 2a: enforce compaction and circuit boundaries (#280)

`fusion_harness/enforcement.py` — runtime behavior replacing the stage 1b
record-only mode:

- `guard_tool_output()` — a single tool return above 2,000 tokens keeps
  head/tail plus the key error stack (deterministic line walk,
  ReDoS-safe), folds the middle, and RE-COUNTS tokens after truncation;
  head/tail + stack still over cap are hard-cut with the token counter.
  Raw output is spilled locally by `tool_spill` with restricted
  permissions and retention.
- `EnforcementEngine` — executes the stage 1b proposals: WARN_COMPACT
  invokes the compactor ONCE per window (soft compact keeps system
  prompt, last 3 turns, files/conclusions/todos via the wired
  Compactor); DEGRADE flags the session; CIRCUIT_BREAK sets the stop
  gate checked BEFORE the next model call, preserves partial results in
  `EnforcementState`, carries a locatable reason in `break_report()`,
  and NEVER escalates to cloud (`request_cloud_escalation()` refuses by
  construction). Decision order unchanged from stage 1b; 20% waste
  remains a report alert only.
