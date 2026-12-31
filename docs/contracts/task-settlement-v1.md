---
doc_id: fusion-harness/architecture/task-settlement-v1
product: fusion-harness
class: platform
entry: developer
doc_type: architecture
title: { zh: "任务身份与用量结算", en: "Task Identity and Usage Settlement" }
audience: developer
status: draft
version: 1.0.0
updated: 2026-12-31
owner: "@dahai"
source_of_truth:
  - fusion_harness/work_context.py
  - fusion_harness/funnels.py
  - fusion_harness/usage_query.py
  - fixtures/rfc012/task-settlement-v1.json
---

# FP-002. Task Identity and Usage Settlement (Unreleased)

- **Job identity:** a trusted host binds `WorkContext` to the call context. The versioned queue record has `schema: task.identity.v1` and requires nonempty `task_id`, `work_item_id`, and `attempt_id`. Add `organization_id`, `tenant_id`, `workspace_id`, `project_id`, `agent_id`, `session_id`, `idempotency_key`, and `trace_id` only when the host has authoritative values. IDs describe different entities; no field is filled from another ID. Keep legacy `work_item_id`, `attempt_id` and `arm` at their existing locations. Queue recovery preserves the record; fan-out and retry generate distinct attempt IDs and preserve job correlation, including the original dispatch idempotency key. A model-call `request_id` is not part of the job record.
- **Terminal usage:** `post_llm` retains the legacy wire keys. A v1 event also has `schema: usage.settlement.v1` and `task_identity` with the job identity (without `arm`) and the per-call `request_id`, which must match the outer ID. Only a host that explicitly supplies `LLMFunnel(settlement_sink=callback)` receives v1 events from bound v1 jobs. It must keep the callback in process and supply the authoritative tenant separately when writing to the ledger. The funnel uses the explicit call ID or mints a new one. It propagates callback failures without falling back to legacy dispatch; a host retry must resubmit the same event with the same request ID, not rerun the model call. Calls without a v1 bound job or without the callback keep the legacy dispatch path. `trace_context` is legacy telemetry, not the source of v1 attribution. Versioned ledger rows use the explicit session and trace fields or leave them empty. See the [synthetic wire fixture](../../fixtures/rfc012/task-settlement-v1.json).
- **Token accounting:** v1 counts Anthropic-style `input_tokens`, `cache_read_input_tokens`, and `cache_creation_input_tokens` in `prompt_total`. `raw_tokens` adds output to that total. Budget input and the no-budget fallback exclude cache reads but include cache writes and output; with a budget, `metered_tokens` is the budget's per-call spend delta. For example, 100 input, 80 cache-read, 20 cache-write, and 50 output tokens produce 250 raw and 170 metered tokens with the standard counter. Unversioned dispatch keeps its historical accounting.
- **Replay and migration:** `UsageLedger.record_post_llm` rejects contradictory v1 tenant claims and invalid v1 usage before writing. Counts and duration, when supplied, must be nonnegative integers; cost must be a finite nonnegative number. `(tenant_id, request_id)` identifies a v1 slot; its fingerprint compares declared identity, recognized usage fields, and supplied cost. Identical data is a no-op; conflicting replays are invalid. SQLite atomically migrates historical tenant values to unverified labels without deleting rows, and gives v1 its own tenant/request index. Legacy replays check globally unique historical request IDs against the stored projection to avoid rebilling. Trusted tenant filters do not use unverified labels. Back up the ledger before upgrading; after cross-tenant writes, do not restart an old binary against the upgraded ledger or recreate its global unique index.
- **Trust boundary:** neither legacy UDS receiver authenticates peers. Both accept legacy `post_llm`, retain `tenant_id` only for legacy filtering, discard organization claims, reject v1 declarations, and omit v1 rows and totals from legacy socket queries. Legacy query behavior is not an enterprise authorization boundary. The legacy `PostLlmDispatcher` blocks v1 before sending or spooling, reports `blocked: authenticated_sink_required`, and leaves any already-spooled v1 rows unacknowledged and unsent. The batched receiver checks the durable ledger before replay acknowledgement and reports a conflict or failure if detected during a synchronous flush. An earlier buffer acknowledgement is not a durable receipt. `routing_headers` is not an installed producer binding. A host adapter and an authenticated Gateway-to-Harness ingress must be wired and verified before v1 settlement is enabled over the wire. Local fixture coverage does not establish live admission, authenticated settlement, or budget recovery.
