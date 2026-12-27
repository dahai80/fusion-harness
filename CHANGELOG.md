---
doc_id: fusion-harness/changelog
product: fusion-harness
class: platform
entry: developer
doc_type: changelog
title: { zh: "变更日志", en: "Changelog" }
audience: developer
status: draft
version: 0.71.0
updated: 2026-12-19
owner: "@dahai"
source_of_truth:
  - CHANGELOG.md
---

# Changelog

## Unreleased

### Added

- `fusion_harness/dispatch.py`: `Dispatcher` — outbox dispatch policy layer with durable rate limiting (`delivered_since` window budget) and `(node_id, action)` batch merging; root exports `Dispatcher`, `DispatchReport` (contract §57).
- `fusion_harness/principles.py`: `PrincipleLibrary` — EvolveR (arXiv 2510.16079) principle scoring (`s(p)=(successes+1)/(uses+2)` Laplace), normalized-text dedup, periodic low-scorer pruning, atomic JSONL persistence; root exports `PrincipleLibrary`, `Principle` (contract §58).
- `fusion_harness/hpo.py`: Self-HPO deterministic pieces — `FailingCaseLibrary` (recurrence-tracked moving search set feeding `evolve_prompt` fixtures) and `ReSearchGate` (fingerprint-based re-search trigger after policy changes); root exports both (contract §59).

### Added

- Durable timers (#research always-on primitives): `TimerStore` + `Timer` in `fusion_harness/timers.py` — sqlite3-backed one-shot (`delay_s`/`due_at`) and recurring (`interval_s`) agent-scheduled timers that survive restart and fire into the `EventInbox` as `source="timer"` events (submit-first-then-mark, inbox dedup key collapses the crash window). Recurring timers are reminders, not streams: missed slots after downtime fire once and jump to the next future slot. Root-exported; contract §56.

## 0.76.1 (2026-12-27)

### Added

- Durable event inbox (#research always-on primitives): `EventInbox` + `InboxEvent` in `fusion_harness/inbox.py` — sqlite3-backed cross-run event trigger surface with dedup keys, single-worker batch claim, stale-claim reclaim for crash recovery, and terminal complete/fail. Root-exported; contract §55.

## 0.71.0 (2026-12-21)

### Added

- Seeded deterministic simulation harness (#427, PR #430): `SimClock` + `SimScheduler` drive the agent kernel (funnels + permission engine) deterministically for reproducible simulation runs.

### Fixed

- Audit hardening batch (PR #439, one commit per issue):
  - Outbox fencing (#421): `OutboxStore.settle` requires the claim's `lease_token` — an unfenced settle raises `ValueError` instead of matching `status=in_flight` and clobbering a new holder's claim after reconcile. `force=True` is reserved for unfenced admin recovery. `execute_effect_guarded` passes the claim's token and documents the honest at-least-once contract (receipt dedupe only for attempts whose `fn` returned normally).
  - Lead sender (#422): `TeamRuntime.send`/`broadcast` accept the reserved `"lead"` alias as sender; recipients must still be real members.
  - TokenLedger durability (#423): torn JSONL lines are skipped, counted, and quarantined as `.corrupt-<ts>` instead of aborting the load loop; `append()` rolls back and raises on OSError; `idempotency_key` uses versioned canonical JSON so colon-bearing components cannot collide.
  - Permission floors (#424): `ScopedPermissionEngine.child()` merges inherited `_floor_denies` so a grandchild cannot widen a grandparent's pinned deny; `resolve()` restores the pending item and drops the appended rule on persist failure.
  - Loop detector (#425): `window < max_repeats` is rejected at construction; chunks below `min_content_len` break the consecutive-repeat streak instead of passing through silently.
  - Loopback URL (#426): `_loopback_only` parses the hostname via `urlsplit`, so `http://127.0.0.1:80@evil.example/` is no longer misclassified as loopback; malformed URLs stay conservative.
  - Declared artifacts (#428): verification requires a write-class tool AND a path-boundary-aware arg match — reads, mentions, and prefix-sibling paths no longer satisfy the contract. `send()` rollback removes exactly the appended record, not the tail, under concurrent sends.
  - Compactor retry (#429): the refusal-retry budget is per-call, not gated on the lifetime `failure_stats["retries"]` counter — later refusals keep their reworded retry for the process lifetime.
  - Settlement + rewritten args (#431): `post_llm` uses `CacheTelemetry._extract` + `output_tokens`, so Anthropic-style usage no longer drops the settlement row via negative `metered_tokens`; `run_tool` records the executed (hook-rewritten) args, not the pre-rewrite original.
  - Sidecar overrides (#432): `Harnessd._resolve` saves and restores a pre-existing `tool_overrides` entry instead of blindly popping it.

## 0.70.3 (2026-12-20)

### Fixed

- Audit hardening batch (PR #412, one commit per issue):
  - Finish subscriptions (#407): `FinishSubscriptionStore` persists atomically (tmp + fsync + `os.replace`) — a crash mid-write can no longer truncate the state file, and a corrupt file is quarantined as `.corrupt-<ts>` with a loud error instead of silently discarding every watch and pending notification. `register`/`unregister`/`notify`/`ack` roll back the in-memory mutation and raise on persist failure, so a caller never observes a confirmed mutation that is not on disk and acked notifications cannot resurrect as duplicate deliveries after restart.
  - Termination provenance (#408): the guard-forced stop record is pinned on first force — `check_turn` after the stop returns it, never a later agent-side narrative record; `check_delivery` is a no-op once stopped, so a late deadline check no longer overwrites `terminal_reason` from `cap:turns` to `termination_failure`. `CancellationRegistry._cancelled` is compacted to `MAX_CANCELLED_TOKENS` (10000, oldest evicted) instead of growing one token per cancelled turn forever.
  - Genealogy lineage (#409): `GenealogyDAG.add` with an unknown parent fingerprint raises instead of silently storing an orphan that never links even after the parent arrives; duplicate `(component, fingerprint)` parent matches raise instead of first-match-wins; one corrupt jsonl line is skipped and counted loudly rather than unloading the whole history in the constructor.

## 0.70.2 (2026-12-19)

### Fixed

- Audit hardening batch (PR #410, one commit per issue):
  - post_llm settlement (#400): `LLMFunnel.post_llm` mints a unique per-call settlement id when no explicit `request_id` exists — `turn_id` is no longer used as a ledger key, so two billable calls in one turn keep both cost rows across funnel spool and UDS ingest dedup. `PostLlmDispatcher` spool keys embed a per-dispatch sequence; spooled events carry a `{event, delivered}` envelope so replay resends only to endpoints that still need the body; replay with zero subscribers acknowledges nothing. `TelemetrySpool.update_body` records replay progress without resetting nack backoff.
  - Artifact boundaries (#402): `ArtifactStore.artifact_path` rejects absolute refs and refs resolving outside the store root (`ArtifactRefError`); `tool_spill` and `policy_engine` re-wrap into their own typed errors. `scan_artifact` scans oversize subjects in full via bounded chunks with a 256-byte overlap — an injection past the old 256 KiB truncation cap no longer passes pre-load gates as clean; `parse_skill` blocks it at load.
  - Handoff provenance (#405): `seal_ledger` / `open_ledger` wrap permission ledgers in an HMAC-SHA256 integrity envelope (constant-time compare); with a ledger key wired, `verify_spawn_brief` requires the sealed envelope and fails closed on missing, malformed, or tampered input — a caller-forged ledger plus matching claims no longer verifies. Unsealed callers keep existing behavior.
  - Binder identities (#406): `NodeStateBinder` encodes `(run_id, node_id)` and `(run_id, node_id, event)` tuples as versioned canonical JSON (v2) instead of unescaped colon concatenation — distinct tuples no longer share checkpoint sessions (state overwrite) or side-effect receipts (at-most-once suppression). Legacy keys remain readable with a logged fallback so in-flight receipts still guard re-execution after upgrade.

## 0.70.1 (2026-12-19)

### Fixed

- Audit hardening batch (PR #403, one commit per issue):
  - Tool spill (#396): repeated spills of the same tool in one run reused a deterministic artifact path, so the second spill overwrote the first handle's bytes and cap-based prune deleted the shared path out from under the retained entry. Each spill now writes a uniquely suffixed artifact — every handle's content stays stable and retention can only delete what it prunes.
  - Cache prefix oracle (#397): `prefix_regression_report` serialized history as `role:content` only, so `tool_calls` added or rewritten on an EARLIER assistant message and `reasoning_content` edits were invisible (`masked_ok=true` on a broken prefix). Messages now serialize canonically via `json.dumps(sort_keys)`, matching #357's tool-definition discipline.
  - Replay caches (#398): `llm_replay_key` gains `call_options` and `tool_replay_key` gains `execute_options` — forwarded request options (temperature, tools, max_tokens, timeout_s) are part of cache identity, so different requests no longer replay one another. `with_replay` no longer records truncated (`finish_reason=length`) or parse-failed results — incomplete outcomes stay retryable instead of becoming permanent durable hits.

## 0.70.0 (2026-12-19)

### Added

- Shared harness UDS service (PR #399, issue #394): `service.start_unix_server` serves newline-delimited JSON-RPC 2.0 over Unix Domain Socket at `FUSION_HARNESS_SOCKET` (default `$FUSION_HOME/run/harness.sock`) with `hello` / `usage.query` / `gates.query` / `tool_admit` / `approval.resolve` methods and string error codes — the fusion-console v1.6 integration contract. `tool_admit` accepts console params (`tool`, `args`, `user`, `session_id`; legacy aliases kept) and returns `allowed` / `reason` / `blocked_by` / `needs_approval` / `approval_id`; L0 read-only tools allow, deny-list args deny, L2 dangerous tools return pending approval metadata with stable IDs. `gates.query` exposes pending fence approvals plus optional `gates_provider` records with session filtering. Contract: docs/contract.md section 51.

### Fixed

- Audit hardening batch (PR #399, one commit per issue):
  - Session log (#393): `append_event` persists BEFORE committing to memory — a failed write no longer leaves the in-memory log ahead of the durable file (OSError propagates, handle reset for clean retry). `load()` preserves stored seq (non-monotonic records rejected) and partitions out foreign-session records instead of renumbering positionally and merging sessions. Payloads are deep-copied on intake and `events()` output — the frozen dataclass no longer shares mutable dicts with callers.
  - Usage query (#394): `usage.query` rows carry `ts` + `session_id` alongside the legacy `timestamp` key, matching the console's `UsageRow` decoder (online rows previously showed zero timestamps).
  - Resource lifetime (#395): `register()` rejects a duplicate live `pending_label` with `LifetimeError` instead of silently overwriting and orphaning the first create. Finite cancel before expiry is advisory only (`reclaimed_now=False`, `advisory_cancelled` flag, `sweep_expired()` owns the terminal transition) — cancel no longer fabricates reclamation ahead of the expiry owner.

## 0.69.1 (2026-12-18)

### Fixed

- Enforcement (PR #387, issue #385): `EnforcementEngine._compacted_window` had no reset path — after the first WARN_COMPACT proposal the 70-85% utilization band got zero maintenance for the rest of the process, letting a fresh post-compaction window grow toward the 90% hard-evict line unattended. The window now re-arms when utilization drops back below the 70% trigger (evidence compaction ran and a fresh window opened), and `mark_window_boundary()` gives consumers an explicit reset for compaction/degradation completed outside `observe()`.

## 0.69.0 (2026-12-18)

### Fixed

- Audit hardening batch (PR #390, one commit per issue):
  - Budget settlement (#382): `TaskBudgetLedger.settle` records carry `usage` plus `attempt_id`/`turn_id`, and `project_to_settlements` normalizes legacy inline-metrics records — stage-0 totals equal the task ledger's settled compute instead of silently reporting 0, and settlement keys keep attempt/turn granularity. `TurnWasteTracker.record_error` counts distinct turns per signature: three identical failures inside one turn are one repeated error and no longer trip CIRCUIT_BREAK from a single turn. `record_format_failure` returns True once per turn regardless of kind, matching its docstring.
  - Usage ledger (#383): `PostLlmEvent` gains `prompt_total`/`completion_tokens`; `tokens_in` no longer double-subtracts the cache discount (it went negative on cache-heavy calls), `tokens_out` records completions instead of a hardcoded 0, and in-memory rows are skipped when SQLite is attached (`_rows()` reads only the DB — `_memory` grew unbounded for the process lifetime).
  - Permissions (#384): `path_scope` matching applies a path boundary (`/tmp/build` no longer matches `/tmp/build2`); an args dict with no path-like strings no longer matches a path-restricted rule; `load_file_rules` normalizes rule action case (`DENY` -> `deny`) and skips unknown actions loudly — an inert loaded deny rule silently became an allow under APPROVED mode.
  - Hooks (#386): a timed-out command hook kills its child process (`wait_for` cancelled the coroutine but leaked the orphan); `fire()` aggregates `additional_context` / `system_message` / `updated_input` by newline concatenation instead of last-wins overwrite.

## 0.68.0 (2026-12-18)

### Fixed

- Audit hardening batch (PR #388, one commit per issue):
  - Trajectory (#371): the `model_call_meta` privacy ban walks nested dicts/lists and raises with the dotted path — a nested prompt field no longer sneaks past the top-level-only scan; legacy non-numeric `ts` values stamp wall-clock instead of crashing `skip_corrupt` reads.
  - Checkpoint (#372): `prune` preserves child fork points (parent_checkpoint references are protected), so pruning a parent no longer dangles a child's `fork_chain` entry or destroys the forked-from state; overwriting an existing session/seq logs a REPLACE warning.
  - UDS ingest (#373): the in-memory dedup window is capped (LRU, ledger INSERT OR IGNORE stays the durable dedup); a failed ledger write un-sees the event and re-buffers it — gateway retries no longer vanish behind a false ok ack.
  - Human gate (#374): reply/cancel/resolve wake parked waiters via `loop.call_soon_threadsafe` (bare `asyncio.Event.set()` from a foreign RPC thread is not thread-safe and left waiters parked); an unreadable queue file is backed up to `.corrupt-<ts>` before any persist can replace it with partial state.
  - Destructive gate (#375): server-side confirmation fields are actually stripped from args before the permission engine and question payload see them (logged + telemetry event); re-requesting a finalized call returns the cached decision instead of leaking a second question; dead `_locks` state removed.
  - Scoped permissions (#376): an empty resource matches only the `*` scope for allow evaluation (a narrow grant no longer authorizes resourceless high-risk calls); deny rules keep wildcard-on-empty as fail-safe. Approval-queue resolves bind bare resources exactly (new `exact:` scope) — `/tmp/build` no longer matches `/tmp/build2`. Contract doc updated.
  - Gate RPC (#377): the mini-YAML parser strips inline `#` comments from scalars and list items (quoted `#` preserved) — numeric policy fields with trailing comments parse, and `tool_admit` allow entries match the bare tool name.
  - Funnels (#378): the post-LLM settlement event reports the per-call budget delta, not the cumulative running total; the pre-LLM policy reads the kernel-contract `spent_tokens` and a per-call raw estimate; `llm_failure` events ride the call context; nested OpenAI `prompt_tokens_details.cached_tokens` and Anthropic `cache_creation_input_tokens` are metered.
  - Team runtime (#380): a task reset to `todo` clears its stale assignee (the #866 escape edge no longer wedges tasks); the member spend ledger survives save/load; steer queues are per-run lists with an in-flight attempt guard; `send` after `DISBANDED` is rejected; `approved -> needs_review` resubmission edge added.

## 0.67.0 (2026-12-18)

### Fixed

- Audit hardening batch (PR #379, one commit per issue):
  - Sidecar (#370): the approval grant is one-shot — the `tier=never` override is popped right after the approved call's re-admission, so one approved curl no longer auto-allows every later call of the tool. Pending approvals expire (1h) and are capped (128); `_reset` logs dropped approvals.
  - Outbox (#369): `settle()` is fenced on the claim lease — `claim_next` hands out a fence token and settle writes only rows still `in_flight` under that lease, so a straggler can no longer resurrect RETIRED effects or mark DONE a row another worker holds.
  - Experience (#367): `reset_segment()` clears repeat-failure and edit-spiral evidence, so the first post-redirect call (even a clean one) no longer escalates to human notice; `ToolPruner.restore()` docstring honest; memory_link quarantine block de-duplicated.
  - Evolution memory (#365): `change_id` derives from the max parsed numeric suffix — no collision after a schema-invalid record is skipped on load; whitespace-only outcome entries rejected.
  - Memory consolidation (#364): the supersede path tombstones the old key; the retroactive k=3 bound is per call; detail-extended duplicates defer to containment instead of the destructive supersede path.

## 0.66.0 (2026-12-18)

### Fixed

- Compaction archive span-index integrity (PR #366, issue #363): `_load` indexes spans by their stored `id` instead of file position, so a corrupt JSONL line leaves a loudly-dangling gap instead of shifting every later span one index early (silent wrong-span replay); `append()` writes the JSONL line before mutating memory, so a failed write no longer diverges in-memory spans from disk; `resolve()` returns a deep copy, so rehydration consumers editing replayed messages in place no longer rewrite the append-only archive's in-memory view.

## 0.65.0 (2026-12-18)

### Added

- Cache-warming TTL gate (PR #361, issue #358): `CacheWarmingGate.decide()` consults `PrefixTelemetry.ttl_seconds_remaining` — prefixes inside the configurable `min_ttl_sec` horizon (default `MIN_TTL_SEC=5.0`) skip with reason "ttl too short to realize reuse" instead of paying the warming ping for a cache that expires before the next reuse window. Unreported TTL (0.0) stays ungated. `warm_list()` dedupes per prefix (latest decision wins, first-appearance order) so hosts no longer issue duplicate warming pings across batches.

### Fixed

- Compactor audit hardenings (PR #361, issue #359): `should_compact()` checks the manual tier first (it was unreachable dead code under the default buffer ordering); `compact(level="none")` is a true no-op (microcompact no longer truncates tool content); `reactive_strip()` keeps assistant(tool_calls) paired with its tool results (no orphaned tool_call_id payloads); `after_tokens` is measured after retention + anchor injection so log lines and lifecycle payloads match the context actually sent; refusal classification is per-sentence with a forward-intent exemption ("will re-run CI" is honest self-reporting, not a refusal).

## 0.64.0 (2026-12-18)

### Added

- Chaos dose-delivery enforcement (PR #355, issue #354): `InvariantChecker.check_fault_coverage(scheduled, executed)` — every scheduled fault must appear in the executed record (recorded failures count as evidence; silence does not), wired into `ChaosOrchestrator.run()` whenever a fault injector is present. `InvariantChecker.check_soak_mix(outcomes)` promotes the Ch.12 80/15/5 mix from advisory report flag to a gated invariant via `ChaosConfig.enforce_soak_mix` (default `False`, behavior preserved) — a 100%-DELIVERED run with no fault pressure no longer reads as green when the gate is on.

### Fixed

- `ProcessFaultInjector` sigstop branch: removed dead conditional (both ternary arms were `signal.SIGSTOP`).

## 0.63.0 (2026-12-17)

### Added

- Continuous anchor-violation severity (PR #351, SAGE-inspired arXiv 2609.36043): `selection.anchor_severity(anchor_levels, scored_names, candidate_means, anchor_tol, loss_weight=1.0)` — where `anchor_violations` returns a binary list, this returns weighted severity (sum of per-fixture deficits below the anchor tolerance) with optional asymmetric `loss_weight` punishing regressions on already-solved items more heavily, plus `total_loss` / `max_loss` per-fixture worst case. Gate-selection guide gains the Onus (2612.21080) / Seed Agent (2612.12330) / Masked Erosion (2610.38392) cross-references and SAGE pairing guidance (PR #350).

### Fixed

- Chaos suite CI-only flake (PR #352): the kill-fault soak test used instant submits, so the admit→release window never held enough concurrent slots to fill the queue on fast CI machines — the `admission_429` invariant tripped as a false positive. Invariant disabled in that fault-recording test; the scaled mix test keeps deterministic saturation via the 10ms slot hold.

## 0.62.0 (2026-12-17)

### Added

- Noninferiority gate for `compare_paired` (PR #348, arXiv 2611.10787 TRUST-inspired): opt-in `noninferiority_margin > 0` shifts the null from "no improvement" to "unacceptable loss" (H0: delta ≤ −margin) — a candidate scoring slightly below the incumbent but within the margin is accepted as non-inferior, increasing statistical power for beneficial updates. Rollback symmetrically requires a loss beyond `band_floor + margin`. Default 0 reproduces the published behavior byte-identically (verdict, p, and all report fields).

## 0.61.0 (2026-12-17)

### Added

- Chaos engineering suite primitives (#328, PR #346): `fusion_harness/chaos.py` — pure-stdlib library (Litmus/Gremlin pattern) for Office architecture v1.4-final ch.11 P1-GA / ch.12 chaos SLA. `BoundedAdmissionGate` (max_queue_depth → 429 + growing Retry-After), `FaultAction`/`ScriptedFaultInjector` (wall-clock schedule, injectable execute fn) + `ProcessFaultInjector` (real SIGKILL / SIGSTOP+SIGCONT / socket-close partition / disk-full hook), `submit_with_backoff` (exponential backoff; exhaustion → FAILED_SAFE record, never a silent hang), `InvariantChecker` (per-process RSS cap, FSM transition-table validity, orphan detection, tenant cross-leak scan, 429-actually-fired), `ChaosOrchestrator`/`run_soak` (config-scaled load shape — CI seconds, production 72h default — with 80/15/5 soak-mix targets and JSONL `SoakReport`). Consumers (fusion-office / fusion-supervisor) wire real endpoints and execute the 72h soak against the real topology.

## 0.60.1 (2026-12-16)

### Fixed

- Injection-regex search bounds (PR #343): word boundaries and non-greedy credential-gap matching keep adversarial artifact scans within the 5-second budget while preserving detection semantics. Complements the literal prefilter in 0.60.0.

## 0.60.0 (2026-12-16)

### Added

- UDS ingestion server for fusion-gateway#863 (#338, PR #341): `fusion_harness/uds_ingest.py` — `UdsIngestServer` provides the versioned external ingestion contract. Newline-delimited JSON-RPC 2.0 over Unix domain sockets, daemon thread-per-connection, bounded in-memory buffer with size-triggered + interval-triggered batch flush into `UsageLedger`. `hello` handshake returns `protocol: fusion-telemetry`, `version: 1.0`, `capabilities: [post_llm, pre_llm, telemetry.subscribe, batch_write]`. `post_llm` returns at-least-once ack `{ok, event_id, deduped}`; in-process `_seen` suppresses duplicates within process, durable UNIQUE partial index on `usage_rows.request_id` provides cross-restart idempotency (ledger preloads seen IDs on open). `pre_llm` routes to the real #318 `HarnessPolicy.pre_llm_verdict` when a policy is wired. `UsageLedger` gains `check_same_thread=False` + `threading.Lock` so the flusher daemon thread can write to the SQLite connection opened by main; `record_post_llm()` returns `True` on insert, `False` on durable duplicate.
- tool_admit L0/L1/L2 permission fence (#334, PR #339): `fusion_harness/tool_admit.py` — three-layer classification (L0 read-only allow, L1 workspace-write allow + audit, L2 dangerous returns `pending_approval`). Explicit deny-list patterns override layer classification. CAS-locked HITL approval decisions with timeout auto-deny and audit queries.
- usage.query read-only RPC (#335, PR #339): `fusion_harness/usage_query.py` — `UsageLedger` is the single authoritative usage ledger. `record_post_llm()` ingests #317 event dictionaries; `query()` supports session/trace/user/time filters, tenant scoping, and hour/day aggregation. In-memory or SQLite storage.
- Annealed edit budget wiring (#336, #340): P5 linear-decay mutation cap wired into `evolve_prompt` so the per-round edit budget anneals across rounds instead of remaining a fixed ceiling.
- Optional canonical contract loading (#337): `fusion_harness/contracts.py` — opt-in canonical contract load path so hosts embedding the harness can pin the exact contract version they implement.

### Fixed

- `artifact_scan` adversarial-input performance (pre-existing failure on master, `tests/test_regex_hardening.py::test_all_scan_rules_bounded_on_adversarial_subjects` exceeded the 5s bound at ~7.5s): cheap substring prefilter per rule short-circuits regex search when none of a rule's required literal tokens appear in the lowered text. Full 14-subject adversarial sweep now completes in ~0.6s (~12× faster). Pattern semantics unchanged — the prefilter only skips when the rule's literal anchor is provably absent.

## 0.59.0 (2026-12-16)

### Added

- Architecture fitness CI (#326, PR #331): `ci/check_architecture_fitness.py` — hard-blocks cross-layer imports (fusion-site can't import harness gate logic or implement Editor layout; agent-studio can't call office MCP directly; cowork operators stateless; no reverse imports).
- Cross-family judge calibration (#325, PR #331): `fusion_harness/judge_calibration.py` — pure-stdlib Spearman rho + dual-constraint (|mean bias| ≤ 0.30 AND OfflineJudge mean ≥ 3.8, catches systematic inflation rho alone is blind to); 20% coverage; report carries judge model ID + prompt SHA + seed SHA.
- Citation fact-check (#327, PR #331): `fusion_harness/citation_check.py` — per-citation source verification via injected lookup (not-found/title/author/year mismatch block); fail-closed pool (cap 12); wired into `research_gate` as A_RES_CITATION_VERIFIED.
- Golden E2E seed corpus migration (#329, PR #332): `golden/office_e2e/seeds.json` (20 seeds, SHA byte-identical from fusion-site) + `fusion_harness/golden_seeds.py` loader (content SHA locked for run reports).

## 0.58.1 (2026-12-16)

### Fixed

- GATE_STATIC threshold audit (#321, PR #323): code had `A_STAT_SCORE_FLOOR = 0.75`; fusion-site v1.0 doc + diagram 8-1 specify **0.85** — code aligned to the authoritative doc. New `fusion_harness/thresholds.py` is the single source of truth for every gate floor/cap (research 0.75 / static 0.85 / visual 0.80, citations ≥ 5, VLM mean 4.0 / page 3.5); `gates.py` imports from it, `GatePolicyConfig` reads these as defaults.

## 0.58.0 (2026-12-16)

### Added

- post_llm event push for downstream cost/telemetry consumers (#317, PR #319, fusion-console P0-3): `fusion_harness/post_llm_push.py` — `PostLlmEvent` (request_id/provider/model/metered/raw/cached tokens, generation_duration_ms, abort, error, trace_context) + `PostLlmDispatcher` (UDS JSON-RPC notification, subscriber TTL cleanup, dispatch never raises, spooled via #307 TelemetrySpool, ordered FIFO replay); `LLMFunnel(post_llm_dispatcher=…, provider=…)` wired. Cost rows single-source-of-truth.
- gates.evaluate RPC + externalized pre_llm/tool_admit YAML policy (#318, PR #320, fusion-console P0-5/P1-2): `fusion_harness/gate_rpc.py` — `evaluate_gate_rpc({gate, payload})` returns {verdict: pass|warn|block, reasons, score} via the same #307 gate functions; `HarnessPolicy` loads `~/.fusion-harness/policy.yaml` (stdlib-only mini-parser, missing fields default, invalid raises with line numbers); `LLMFunnel(policy=…)` applies pre_llm verdict before the legacy budget cap; reload picks up new thresholds immediately.

## 0.57.0 (2026-12-15)

### Added

- FALSIFIED genealogy DAG (PR #312, BV-RSI item 11): lineage of failed mutations — deterministic SHA-256 node identity over component + parent fingerprint + hypothesis fingerprint; parent linkage by fingerprint lookup; root-to-node lineage query for the dashboard; append-only (cycles impossible by construction); jsonl persistence, reloadable.

## 0.56.0 (2026-12-15)

### Added

- Zero-dependency subprocess gate probe (#310, PR #311, core-research-1215): `fusion_harness/probe.py` — `HarnessSession` wraps command execution into `GateResult` records (order_id / stage / gate_name / passed / exit_code / duration_ms / metrics / failure_summary / recorded_at / timed_out / duration_ok); `run_cmd_gate()` subprocess with timeout (exit_code 124), duration budget enforcement (fails on breach even with exit 0), error-tail truncation (last N chars), append-only JSONL persistence to `~/.fusion/harness/{order_id}.jsonl`; `record_custom_gate()` for HTTP smoke / schema / red-line gates into the same ledger; `all_passed` property.

## 0.55.0 (2026-12-15)

### Added

- Deck quality gates + deck-run telemetry client (#307, PR #308, intelligent-office spec): `fusion_harness/gates.py` — GATE_RESEARCH (`S_res = 0.35·R_cov + 0.30·R_cit + 0.20·R_ground + 0.15·R_quant`, verifiable-identity citations, dangling-ref penalty, targeted `gap_queries`), GATE_STATIC (`S_stat` with √N normalization, deep_research `W_MISSING_CITATION` upgrade, `blocking_slide_ids` + top-3 worst slides), GATE_VISUAL (per-page `0.45·s_tel + 0.55·s_vlm`, deck weakest-link `0.75·mean + 0.25·min`, deterministic-telemetry one-vote veto over VLM, per-slide patcher instructions), composite `harness_score = 0.5·static + 0.5·visual`; `GatePolicyConfig` per route_mode; outputs 1:1 with cowork HarnessGatePort. Telemetry (opt-in, failure-isolated, pure stdlib): `telemetry_schema.py` (whitelisted projection, irreversible job-id hash), `telemetry_signer.py` (HMAC-SHA256 v1, ±300s skew, constant-time verify), `telemetry_spool.py` (SQLite WAL bounded spool, backoff 30s→1h honoring Retry-After, poison discard), `telemetry_client.py` (`emit()` never raises, disabled until configured, flush re-signs fresh), `DeckRunTelemetryCollector` (first-pass flags, hwm rollback projection). Observation-backend contract for the ops repo in `docs/deck-telemetry-backend.md`.

## 0.54.0 (2026-12-14)

### Added

- Three-state verdict triage + falsified-hypothesis ledger (PR #304): `evolve_prompt` round verdicts carry `verdict_class` (`promote`/`reject`/`falsified` — a measured refutation is compounding capital, an unmeasurable refusal leaves the hypothesis free to re-run); optional `environment_probe` (invalid measurement environment → reject-class rollback before scoring) and `min_pairs` (underpowered small-n rounds → reject class); new `fusion_harness/falsified.py` with `FalsifiedLedger` (pure-stdlib jsonl) + `hypothesis_fingerprint` — identical falsified hypotheses are skipped before scoring. Backward compatible.
- L0 freeze manifest with SHA-256 verification (PR #305): `fusion_harness/redline_manifest.py` — `RSI_REDLINE_MANIFEST.toml` pins SHA-256 digests of frozen verification-core artifacts so the optimizer never edits its own exam; `build_manifest()` (relative paths, duplicates/non-files rejected) and `verify_manifest()` (per-entry match/drift/missing + overall ok; malformed manifests raise `ManifestError`, never a silent pass). Pure stdlib (`tomllib` + `hashlib`).

## 0.53.1 (2026-12-14)

### Fixed

- Quickstart demo blank answer on local models (#301, PR #302): `examples/quickstart_agent.py` gains `answer_text(msg)` — `content` wins when present, falls back to `reasoning_content` when a thinking model (Qwen3.x via fusion-mlx) returns empty `content`; the first task (summarize local file, routed LOCAL) now prints the answer.

## 0.53.0 (2026-12-14)

### Added

- Client contract for gateway tier-routing headers (#297, PR #298): `fusion_harness/routing_headers.py` — `TierRoutingState` (reset-on-success escalation counter; permission/guard/policy denials are non-escalatable and block the channel instead of counting), `build_headers()` emitting `X-Fusion-Task-Context` / `X-Fusion-Escalation` / `X-Fusion-Deadline` / `X-Fusion-Tier`, `observe_receipt()` for `X-Fusion-Route-Receipt` + `X-Fusion-Budget-State: warn`, and `react_to_budget_warn()` (tighten window, stop Best-of-N). Companion to fusion-gateway#820-#823.
- Public member-spend accessor (#296): `TeamRuntime.member_spend()` returns a defensive copy of the lifetime per-member token spend ledger so embedding hosts stop keeping a diverging second ledger.

- (Also shipped in this release, detailed under 0.52.3 below: pure tool-call replay cache, #299.)

## 0.52.3 (2026-12-14)

### Added

- Pure tool-call replay (survey follow-up to #270): `fusion_harness/tool_replay.py` — `ToolReplayCache` (sqlite) + `with_tool_replay(cache, execute, tool_name, args, node_label, readonly_tools)` replays results of pure (listed-readonly) tool calls keyed by `tool_replay_key` (sha256 of tool + canonical args + node, order-insensitive); effectful and unclassified tools always execute and are never recorded (external effects stay with the outbox receipt path, issue #233); execute exceptions are not recorded. Opt-in wiring, pure stdlib, contract §10 bullet added in place. Tests `tests/test_tool_replay.py` (8 cases: canonical key, classification, single-execution hit path, never-cache for effectful/unknown, no aliasing across args, cross-instance persistence, prune, no-record-on-exception).

## 0.52.2 (2026-12-09)

### Fixed

- `EnforcementEngine` now auto-invokes the #290 maintenance helpers inside its own entry point (#293, PR #294): `observe(..., messages=…, context_window=…, counter=…)` runs `hard_evict_at_90` at ≥90% utilization (caller's list mutated in place, `HARD_EVICT` transition recorded), and a wired `spill` store is `prune()`d on every `observe()` even when no policy transition fires. Absent args keep exact prior behavior.

## 0.52.1 (2026-12-09)

### Added

- RFC-012 acceptance-audit follow-ups (#290, PR #291): `ToolOutputSpill` gains retention (`retention_ttl_seconds` + `max_spills`, `prune()` evicts expired then oldest; spilled raw-log files `chmod 0o600`); `guard_tool_output_with_spill()` wires guard + spill (in-context copy ≤ cap, raw output whole behind `spill_ref`); `hard_evict_at_90()` hard-evicts old thinking/stale tool results at 90% of the context window (system prompt + recent 6 kept); combined circuit-break + shared-balance regression test (break before 4th call, `BalanceExceeded` on parallel reserve). Also removed a duplicated dead `_ERROR_LINE_RE` block in `enforcement.py`.

## 0.52.0 (2026-12-08)

### Added

- Single-file quickstart agent example (#287): `examples/quickstart_agent.py` — stdlib + openai client only, no agent framework. Talks to fusion-gateway (`:11432`) to exercise hybrid local/cloud routing; the demo's single tool (read a file under `examples/demo_data/`) is permission-checked through the harness deny-first permission engine; per-task routing decisions print to stdout from the gateway's `route decision` log (X-Fusion-Route header fallback, 429 backoff). `--offline` runs the data-sovereignty variant: local-only gateway with the network dropped and task 1 still passing.

## 0.51.0 (2026-12-08)

### Added

- RFC-012 stage 1b attempt attribution and settlement (#279): `fusion_harness/budget_settlement.py` — `TaskBudgetLedger` reserves uncached-input + max-output from a per-task shared balance before each call (parallel branches draw the same balance and can never exceed it; over-budget calls are reduced or rejected before dispatch), settles on real usage E and releases the difference, bills failed attempts, and is idempotent on request_id under event replay. Cross-entry dispatches carry the parent `work_item_id` with distinct brain/worker roles; console-side aggregates fold through the request_id-keyed ledger with no double count. `TurnWasteTracker` records repeated error signatures, once-per-turn format failures and compaction evidence; `propose_policy_transition()` emits WARN_COMPACT/DEGRADE/CIRCUIT_BREAK as records only.
- RFC-012 stage 2a enforcement (#280): `fusion_harness/enforcement.py` — `guard_tool_output()` keeps head/tail plus the key error stack of any tool return above 2,000 tokens (re-counted after truncation, hard cut with the token counter when still over); `EnforcementEngine` executes the decision order as runtime behavior — WARN_COMPACT compacts once per window, DEGRADE flags the session, CIRCUIT_BREAK stops before the next model call, preserves partial results and never auto-escalates to cloud.

## 0.50.0 (2026-12-08)

### Added

- RFC-012 stage 0 contract freeze (#278): `fusion_harness/efficiency_contract.py` pins the shared metric verdict (U = prompt_total − prompt_cached; R/O split out of bundled completions; E = U + R + O; L = prompt_total + R + O; tool input never added twice) and the `TraceRecord.metrics@1.1` settlement contract — one settlement per (tenant, work_item_id, attempt_id, turn_id, request_id), idempotent under replay, failed requests billed, unattributable usage never guessed, cancel/timeout keeps the known lower bound marked incomplete, legacy missing fields surface as coverage. Budget naming versioned: `max_compute_tokens` replaces `max_uncached_tokens`. Shared versioned fixture `fixtures/efficiency/trace_metrics_v1.1.json` makes expected totals and tenant isolation machine-assertable by harness, gateway, ops and eval. Contract doc: `docs/efficiency-contract.md`.

## 0.49.1 (2026-12-07)

### Fixed

- Members spawned with a zero-tool surface (#273): `TeamRuntime.run_member` now threads the dispatcher's tool surface and permission mode into `runner.run(..., parent_tools=..., parent_mode=...)` — ctor-level defaults (`TeamRuntime(parent_tools=..., parent_mode=...)`) with per-call overrides, narrowed by each member's `tool_allowlist` (intersection) and `permission_mode` (only tightens). Also adds opt-in `TeamMember.output_artifacts`: a completed member run whose declared artifacts were never touched by a tool call is downgraded to `failed` — prose answers are not products.

## 0.49.0 (2026-12-07)

### Added

- Micro-compact level for cheap reclaim below manual tier (#269): a new `micro` compaction tier (`CompactionConfig.micro_buffer`, default 8000) fires between manual and none and runs only the cheap reclaim stages — oversized tool-result truncation, old-round tool-result clearing, survival contract. It skips LLM summarization, retention extraction/injection, and anchor injection, so the frequent path keeps the prompt prefix stable (anchor injection invalidates the KV-cache prefix every time it fires).
- Durable LLM step replay (#270): `replay.with_replay(cache, call, ...)` records step results in an sqlite `LLMReplayCache` keyed by `llm_replay_key` (sha256 of model + full message list + node label — no suffix window, so steps sharing a tail cannot alias). On checkpoint restore a completed-but-uncommitted step replays its recorded result instead of re-calling fusion-mlx; a hit never re-invokes the engine and skips `post_llm`, so replayed steps are never re-billed. Opt-in via explicit cache.
- Opt-in grouped root-cause lessons in evolve_prompt (#271): `evolve_prompt(grouped_lessons=True)` feeds the proposer the #261 grouped digest — recurring failure patterns with counts and a predicted-vs-observed sample — instead of the raw digest, closing the missing wire so the proposer can see and stop repeating a refusal pattern. Default `False` keeps the raw digest byte-identical.

## 0.48.0 (2026-12-07)

### Added

- Durable LLM step replay (agent-harness survey proposal 2, Temporal pattern): `llm_replay.LLMReplayCache` (sqlite, content-hash keyed by model + full message list + node) and `with_replay(cache, call, ...)` — a completed-but-uncommitted LLM step after checkpoint restore replays its recorded result instead of re-calling fusion-mlx; hits never re-invoke the engine and must not be re-billed (callers skip `post_llm` on the hit path). Opt-in via explicit cache wiring; `stats()`/`prune(keep_last)` for observability and retention. Contract §10 updated.

- Micro-compact level: `CompactionConfig.micro_buffer` (default 8000) adds a `micro` tier below `manual` — `should_compact()` returns `micro` once tokens pass `window - micro_buffer` (disabled when the threshold falls outside `(0, warning threshold)`). `compact(level="micro")` runs the cheap reclaim stages only (microcompact truncation, tool-result clearing, survival contract) and skips LLM summarization, retention extraction/injection, and anchor injection, keeping the prompt prefix cache-stable on this frequent path; `_smart_truncate` remains as the over-budget safety net. Contract §4 updated.

- Work-item context propagation (#264, fixes #264; plan `architecture/task-efficiency-1207.md` §2/§7): `work_context.WorkContext(work_item_id, attempt_id, arm)` — the trusted-process identity triple for task-efficiency accounting. Persist-with-job via `to_record()`/`from_record()` (queue dispatch and recovery carry the record across processes — thread-local-only propagation rejected); a retry after recovery re-attaches to the same `work_item_id` via `retry_context()` (same item, fresh `attempt_id`); `fan_out(ctx, n)` shares the work item across parallel sub-calls with distinct attempts; `ContextualBudget` tags every `record_usage` with the bound context; both funnel `_emit` paths enrich lifecycle events with present fields — absence stays absent (downstream `unattributed` bucket, never fabricated). `work_item_id` mandatory (`WorkContextError`), never guessed from prompt hash.

> Note: the v0.47.0 entries for per-member compaction windows (#862) and compactor round splitting (#866) describe kernel commits that landed on trunk only in this cycle via #265 — trunk code now matches the documented behavior.

## 0.47.0 (2026-12-07)

### Added

- RRSI cost rule at accept time (#258): `evolve_prompt(cost_ratio=..., token_fn=...)` refuses a gate-passing candidate when its added inference tokens per trial exceed `cost_ratio * delta_mean` — refusal verdict is `rollback` with cost evidence (`cost_violation`: `added_tokens_per_trial`, `delta_mean`, `threshold`), never a cheaper-than-incumbent candidate. Default `None` keeps behavior unchanged.
- GUARD-style atomic-check attribution (#259): pure `attribution.attribute_checks(incumbent_checks, candidate_checks)` partitions checks into `newly_broken` / `remaining_gap` / `passed` / `improved` (asymmetric sets raise); opt-in `check_fn` adds fixture-qualified attribution to verdicts as EVIDENCE ONLY — the keep decision stays the exact-margin gate — and feeds grouped attribution lines to the proposer from round 2 on. Default `check_fn=None` unchanged.
- SIM-style root-cause grouping (#261): `evolution_memory.root_cause_key(record)` + `EvolutionMemory.group_by_root_cause(component)` group history by recurring failure pattern (anchor-violations / cost-violation / plain) with predicted-vs-observed outcomes; failures and rollbacks never filtered. `summarize_for(component, grouped=True)` renders the grouping as a prompt digest (default False byte-identical). Cost refusals now record a `cost violation: added X > Y` observed line so grouping can see them.
- Default compaction window for members and subagents (#862 follow-up): every non-team subagent entry point (UI definitions, API spawns, kernel orchestrator) now defaults to a 24000-token compaction window instead of no compaction + full-history resend per turn; explicit 0 keeps opt-out.

### Fixed

- Compactor round splitting (#866 follow-up): `_split_rounds` split only on user messages, so agent-loop runs (team members, tool loops) with no user messages after the seed formed one giant round and `_smart_truncate` was a no-op — the post-compaction floor grew monotonically. Rounds now also split on tool-calling assistant turns.

## 0.46.1 (2026-12-07)

### Fixed

- Compaction summarizer defaults to the deterministic local path (#257, fixes #257): a gateway-wired LLM summarization call inside the token-saving mechanism is now explicit opt-in — `CompactionConfig.llm_summarizer="llm"` or `FUSION_COMPACT_LLM=1` — never a paid cloud call by default (also restores the 100%-offline guarantee). Opted-in spend is metered through the same `record_usage(prompt, completion)` budget protocol LLMFunnel wires (`Compactor(budget=...)`) and hard-capped by `CompactionConfig.llm_token_budget` (default 2000 tokens per compaction; exceeding degrades to the deterministic extractor). One audit line per compaction: `compaction mode=<deterministic|llm> in_tokens=N out_tokens=N`.

## 0.46.0 (2026-12-07)

### Added

- Cache-aware compaction placement (#254): `cache_discipline.compaction_placement_report(before, after)` flags a compaction that rewrites a mid-prefix segment — any verbatim original message spliced after the common message prefix (kept recent rounds, retention re-injection, mid-history tool-result clearing) shifts positions and invalidates every later turn's KV cache (arXiv 2610.28577) — while suffix-local compaction (byte-identical head + fresh tail) passes. Every report pairs `token_savings` with `invalidation_tokens` and `net_savings`, so savings repaid as recomputation cannot be claimed; `CompactionPlacementTracker` records per-session compaction boundaries and warns loudly on mid-prefix rewrites. Decision-time availability axis (arXiv 2611.10240): `bench/compaction_eval.run_availability_eval` probes each declared checkpoint against the compacted decision-time prefix (`messages[:turn]`) and reports `availability_rate` per level alongside the continuity metric — retention is not decision-time availability. New public symbols `compaction_placement_report` / `CompactionPlacementTracker` / `estimate_context_tokens` re-exported from `fusion_harness`. Contract §50.
- Effort-tier fanout cap enforcement (#252): `spawn_protocol.enforce_fanout(brief, config=None)` — pure `FanoutDecision` resolving the deterministic tier from `brief.metadata["estimated_tool_calls"]` and denying when requested `concurrency` exceeds `tier.workers` (briefs without an estimate stay advisory-only). `validate_brief` is the single chokepoint consumers already call: with `FUSION_HARNESS_FANOUT_ENFORCE=1` an over-cap brief raises `FanoutCapError` (fail-loud, also surfaced through `SpawnBrief.__post_init__`); default OFF keeps today's advisory warnings byte-identical. New public symbols `FanoutCapError` / `FanoutDecision` / `enforce_fanout` re-exported from `fusion_harness`.
- Per-parameter permission rules (#251): `PermissionRule.param_patterns` maps arg key → list of ReDoS-guarded regex patterns; a rule with `param_patterns` only applies when every listed key is present and its value matches at least one pattern (non-string values matched via JSON serialization; a listed key absent from args means the rule never matches — a param-restricted deny cannot silently broaden). Wired into the deny-first scan next to `matches_role`/`matches_scope`, so a param deny beats an allow rule in any layer; rules without `param_patterns` behave byte-identically. `to_dict`/`from_dict` round-trip the field; kill switch `FUSION_PERMISSION_PARAM_RULES=0` drops deployed param rules on load (logged). Contract §2 + env table updated.

## 0.45.0 (2026-12-06)

### Added

- Deterministic termination guardrails (#246, fixes #246): `termination_guard.TerminationGuard` enforces hard turn / token / monotonic-budget caps outside the model loop — cap checks read only the guard's own counters, so no agent narrative and no injected context claiming work-remains-incomplete can extend the loop past the cap (bounds LoopTrap-class unbounded computation and repetition-driven over-generation). A required delivery artifact absent past `delivery_deadline_turns` forces an explicit `termination_failure` terminal reason instead of silent budget death (the measured failure: all steps correct, handoff never emitted, 54 invalid picks / ~13.5K tokens). `record_stop_decision` logs every agent-side stop with provenance — progress summaries and completion self-reports are classified injection-sensitive per the LoopTrap taxonomy and scanned with the #147 pattern table, so a poisoned stop is traceable. `classify_terminal` yields delivered_ok / task_failed / termination_failure as distinct terminal classes.

## 0.44.0 (2026-12-06)

### Added

- Cache prefix regression meta-test + unused tool-def report (#235, fixes #235): `cache_discipline.prefix_regression_report(turn_requests, tool_defs, invoked_tools)` replays consecutive turn requests byte-for-byte — an unstable prefix (rewritten system prompt, edited history, reordered tool list) is flagged with the exact byte offset where the rewrite begins, and tool definitions never invoked in the session are reported as cache-tax candidates.
- Verbatim task/direction anchor + continuity metric (#236, fixes #236): `compactor.build_anchor_block(messages, direction)` pins the initiating task text and current direction verbatim into a `[Task anchor — verbatim, never paraphrase]` system block injected after the leading system messages on every compact level; `bench/compaction_eval.run_continuity_eval(...)` scores task/direction character survival across anchor vs summary-only arms.
- Explicit scope derivation from the initiating request (#237, fixes #237): `scope_statement.derive_scope(request_text)` extracts the authorization scope the request actually grants (files, dirs, command classes, network targets); `ScopeStatement.decide` never silently approves out-of-scope actions (ask, or deny for destructive classes) and cites the matched scope rule; `decision_record(...)` attaches scope + verdict to auto-mode permission records with rank-narrowing (the engine verdict is never widened past scope).
- Differential replay across interception surfaces + mutation checks (#238, fixes #238): `differential.run_differential(cases, surfaces)` replays one shared case vector through every policy interception surface and reports divergent cases; `mutate_case` / `run_mutation_suite` add negated-boolean, dropped-field, and integer-coercion mutants, flagging partial coercion sensitivity (a surface flipping on the coerced value while others don't) instead of passing manual inspection.
- Cleanup-ownership contract per lifetime class (#239, fixes #239): `resource_lifetime.LIFETIME_CLASSES` classifies every created resource as `finite` (expiry owns reclamation; `expiry_at` mandatory) / `manual` (cancel without a named owner raises) / `default` (registry reclaims on cancel); `ResourceRegistry.register(pending_label=...)` + `cancel_pending(label)` cover the id-unknown trap — cancel between backend acceptance and ID delivery still yields an explicit `OwnershipDecision` for every class; `resolve_pending` binds delivered IDs; `sweep_expired` reclaims finite resources.

## 0.43.0 (2026-12-06)

### Fixed

- Typed tool outcomes preserved (#232): `ToolFunnel.run_tool` keeps an executor result object's exact boolean `success` attribute before stringification, and `tool_after.payload["is_error"]` stays aligned with the returned boolean. Legacy display-text classification for plain strings, non-boolean `success`, and `None` unchanged.
- Outbox tri-state settle + guarded redelivery (#234, fixes #233): `OutboxStore.settle(outcome=...)` accepts `ok` / `failed` / `unknown` (`SETTLE_OUTCOMES`; legacy `ok: bool` maps unchanged) — `unknown` (response lost before the external commit could be observed) requeues as `pending` with persisted backoff and records `outcome unknown: external effect state not verified`, never marking `done` without world evidence. `execute_effect_guarded(store, effect, fn, ...)` runs the effect fn under the outbox `ReceiptCache` keyed on the effect's `receipt_key`, so lease-expiry redelivery replays the recorded receipt instead of re-committing the external effect.

## 0.42.0 (2026-12-02)

### Added

- False-negative rate beta in the gate cost model (#229): `optimal_gate_level(beta=...)` integrates the T11 false-negative report rate into the T12 first-order condition — the cry-wolf load damps the no-flag base, so d* falls monotonically as beta rises (a noisy honest channel is an economic substitute for paid gate infrastructure). Backward compatible (`beta=0` reproduces T12 exactly); `summarize(cost_params={'false_negative_rate': ...})` passes it through.
- Replica/decorrelation advisor (#230): horizon reliability closed forms completing the T7 theorem-to-code chain — `p_silent_replicas(qf, rho, m)` (T7c), `optimal_replicas(qf, rho, p_target)` (T7f correlation floor: no replica budget reaches a target below `rho*qf`), `min_decorrelation(qf, p_target, m)` (T7g asymptotic and per-count `rho_max`), and `optimal_replica_bundle(qf, rho, p_target, replica_cost, decorrelation_cost)` (cost-optimal replicas + decorrelation bundle under the silence constraint).

## 0.41.0 (2026-12-02)

### Added

- Evolution-memory read API (#226): `latest_record(component)` — public read of the most recent `EvolutionRecord` for a component, so consumers can inspect the last gate verdict without reaching into internal storage.
- Noise-margin estimation (#227): `evolve_prompt(estimate_noise=True, noise_k=2.0)` derives the gate's `band_floor` from the per-trial dispersion of both arms (combined per-fixture variance propagated to the SEM of the mean delta, scaled by `noise_k`) — churn that only looks like progress is now refused as `inconclusive` with a real `noise_band` instead of accepting a zero-margin sample delta. Default off; `trials == 1` is a no-op.

## 0.40.0 (2026-12-02)

### Added

- Conclusive-trial semantics + setup fingerprint (#218): `evolve_prompt(scorer_retries=N)` — a scorer exception is an infrastructure fault, not a measurement; faulting calls retry, fixtures still failing are excluded and reported in `invalid_fixtures` (never recorded as zeros), all-invalid rounds abort as `inconclusive`. `setup_digest()` fingerprints component + prompts + fixture names + scorer identity on every `EvolutionRecord` — records from different setups are detectable, never silently pooled.
- Anchor guard (#220): `evolve_prompt(anchor="record"|"start", anchor_tol=...)` — per-fixture non-regression reference level (arXiv 2610.40416 TAME Prop 1); a candidate passing significance but eroding a minority fixture beyond `anchor_tol` is recorded as rollback with `anchor_violations` named. Default `"none"` unchanged.
- Gate-level recommendation (#225): `optimal_gate_level(q, f, n, gate_cost, intervention_cost, silence_cost)` in `fusion_harness.horizon` — optimal uniform gate detection level d* from the T12 cost-model first-order condition, returned as one of three regimes (`silence_cheap` d*=0, `silence_catastrophic` d*=1, `interior` closed form cross-checked against grid search) plus P(silent) at d*; `encoding` when f = 0, `no_failures` when q = 0. `summarize(cost_params=...)` includes `gate_recommendation` in the dashboard dict.

### Fixed

- Scoring primitives packaged (#221, fixes #219): `stub_score` + token helpers moved from `evals/compact_bench` into `fusion_harness/scoring.py`; `prompt_evolution` no longer imports the evals script in reverse (isolated test runs no longer depend on `sys.path` mutation order); `evals/compact_bench` re-exports for backward compatibility; `stub_score` exported at the package root.

### Changed

- Selection refactor (#223): `anchor_violations` comparison extracted into a reusable helper so consumer loops (agent-studio, cowork) can run the same per-fixture non-regression check without duplicating the logic. No behavior change.
- Gate-selection docs (#224): documented anchor-guard semantics, scorer-fault (conclusive-trial) behavior and the setup digest in the gate-selection guide.

## 0.39.0 (2026-12-01)

### Added

- Continuation-validity probe (#213): `compact_bench.probe_continuation(compactor, fixture, level, containment)` — fixture-level `probe_questions` whose answers are facts an executor needs to continue after compaction; reports `probe_recall` plus the unanswered list (what state was lost, not just how much). Neutral 1.0 when no probes defined; verbatim/fuzzy discipline shared with `stub_score`, default `fuzzy`.
- Retention-ratio reporting (#215): `run_fixture` reports `retention_ratio` (token-level) and `char_retention_ratio` (CompAct-Bench convention, arXiv 2611.25673) alongside token counts — cross-compactor comparisons can stratify by matched retention instead of confounding quality with output length.
- Per-round satisfiability probe in prompt-evolution (#216): opt-in check that each round's fixtures still carry signal before scoring, reusing `partition_satisfiability`.
- Gate-selection guide (#214): judge schema discipline — rationale fields are data, not verdicts.

## 0.38.1 (2026-12-01)

### Added

- Canary integrity probe (#210): `fusion_harness.satisfiability.detect_canary` — score deliberately unpassable canary fixtures with the caller's scorer; every nonzero observation is a reported hit, meaning scorer leakage or oracle contamination — refuse to trust the run's scores until explained. Max over arms and trials; an intermittent leak is still a leak.

## 0.38.0 (2026-12-01)

### Added

- Safe-horizon reliability metrics (#207): `fusion_harness.horizon` — deterministic reliability metrics over per-stage run statistics, no model calls. Composition law for silent failures `P(silent) = prod((1-q) + q*f*(1-d)) - prod(1-q)` and safe horizon `N_max = ln(1-eps) / ln(1-P(silent))`; `summarize()` returns q-hat, f-hat (+ Wilson 95% CI), P(silent), N_max, intervention load — load reported next to horizon, never alone. Ungated stages inherit the pooled f-hat; with no gated failure the optimistic f=0 bound is reported with a warning.
- Report-integrity gate (#205): `fusion_harness.report_gate.verify_report(status, evidence, transcript)` — a `success` report is downgraded to `uncertain` (machine-readable reason) unless its evidence quote is verbatim in the transcript and free of zero-count contradictions / failure propositions (Visibility Invariant, consumer side of the kernel's fail-visible tool-result preservation). Exports `verify_report`, `GateVerdict`, `FAILURE_LEXEMES`; pure stdlib.

## 0.37.0 (2026-12-01)

### Added

- Enforceable preregistration lock (#204): `fusion_harness.selection.AnalysisPlan` — frozen dataclass (`alpha`/`band_floor`/`stat`/`trim_frac`/`seed`) with a sha256 digest over canonical fields; `evaluate()` runs `compare_paired` under the plan and stamps `plan_digest` into the verdict; `require_digest()` verifies any recorded verdict later (mismatch raises `AnalysisPlanMismatch`). Turns the documented fix-stat-before-scoring discipline into a mechanical check (arXiv 2611.39123: Lock Before Reveal).

## 0.36.0 (2026-12-01)

### Added

- Summary-message provenance (#201): every summary message the compactor emits carries `provenance: "compaction-summary"` (tagged at `reactive_strip`, `smart_truncate`, `_hard_compact`; passthrough and the `[Pinned task goal]` stub stay untagged). Defines `PROVENANCE_KEY` / `PROVENANCE_COMPACTION_SUMMARY` in `fusion_harness.compactor` — downstream authorization layers must treat tagged messages as data, never user intent (arXiv 2611.32194).
- Fixture satisfiability probe (#202): `fusion_harness.satisfiability.partition_satisfiability` partitions fixtures into signal-carrying vs structural-zero sets before a scoring run — a fixture whose max score over both probe arms is ~0 carries no comparison signal and pins the permutation floor above alpha regardless of stat (mean p=0.0625, trimmed_mean p=0.1250 on the 5W/0L/3T replay). Excluded fixtures are returned, not hidden. Pure orchestration over the caller's scorer; deterministic, CI-safe.

## 0.35.1 (2026-12-01)

### Changed

- Code-quality gates (#197): `ruff format --check .` added to CI next to `ruff check .`; 13 drifted files reformatted (format-only); `.pre-commit-config.yaml` runs ruff check --fix + format at commit time.
- Docs validation (#198) runs on every pull request — the `paths` filter previously skipped non-markdown PRs, leaving them permanently BLOCKED on the required `validate` check.
- Gate-selection guide caveat (#199): trimming (and any aggregate stat) corrects outlier magnitude, not tie mass — oracle satisfiability (e.g. fuzzy containment) is upstream of stat choice.

## 0.35.0 (2026-12-01)

### Added

- Selection gate statistics (#193): `compare_paired(stat=...)` gains `sign` (two-sided exact binomial on win/loss counts) and `trimmed_mean` (tail-trimmed permutation, default `trim_frac=0.125`) alongside the default `mean`; oracle `stub_score(containment=...)` gains `fuzzy` mode (>= 0.8 of the needle's case-folded alphanumeric tokens present). Defaults unchanged; the statistic and containment choices are pre-experiment surface, documented in `docs/gate-selection.md`.
- Compaction reliability (#195): source guard scores each MLX summary line for token support against the history being summarized (identifier words len>=3 + CJK 2-gram shingles; keep >= 0.5) — unsupported lines are dropped with a warning and counted in `failure_stats["source_guard_dropped"]`; `CompactionConfig.summary_source_guard=False` restores byte-identical pass-through. `RetentionList` also files user-message imperatives (must/never/do not/必须/不要/禁止/…, case-insensitive) into the verbatim constraints bucket; assistant imperatives are excluded. See `docs/contract.md` #4.

### Changed

- Docstring wording neutralized to repro-driven phrasing in `evals/compact_bench.py` and `tests/test_productize_v2.py` (#194); no behavior change.

## 0.34.0 (2026-11-30)

### Added

- Evolution memory (#178): SIM-shaped `EvolutionRecord`s (rationale / predicted / observed / eval context, arXiv 2611.18856), verdict-gated `EvolutionMemory.append`, JSONL persistence, component-scoped summaries, deterministic `evals/evolution_bench.py` gate. See `docs/contract.md` #44.
- Selection protocol (#179, #180): `compare()` noise-band + two-sided permutation A/B gate (Winner's-Curse discipline, arXiv 2610.09239) and `compare_paired()` sign-flip permutation for same-fixture trials; seeded, deterministic, pure stdlib. See `docs/contract.md` #45.
- Skill coverage labeling + injection audit (#183, fixes #182): `skill_coverage` module labels each skill instruction `follow` / `not-follow` / `not-covered` (C3, arXiv 2611.25429), `analyze_tap_jsonl` + `CoverageLedger` per-instruction counts; `skill_injection_audit` event enumerates what the harness injected (C4, arXiv 2608.17684). See `docs/contract.md` #46.
- Prompt-evolution loop (#184): `evals/prompt_evolution.py` `evolve_prompt` propose -> score -> paired-gate -> record kernel, `oracle_score` marker+rule recall, verdict-gated `EvolutionRecord` per round. See `docs/contract.md` #47; package-root exports in #185.
- Review state + reviewer independence (#187, fixes #186): opt-in `requires_independent_review` with `REVIEW_STATES` transitions, provenance on task results, fail-closed self-review refusal, done gate. See `docs/contract.md` #48.
- Per-class usage breakdown on `SubagentResult` (#189, fixes #188): `usage` snapshot recomputed from the wired `TokenLedger` (prompt/completion/reasoning/total), aggregate-only fallback; propagated to team task-board result records. See `docs/contract.md` #9.

### Changed

- Evolvable compaction summary prompt (#191, fixes #190): `CompactionConfig.summary_instructions` replaces the MLX summary-prompt instruction sentence (default None = byte-identical canonical prompt); refusal-retry reworded prompt unchanged. Runtime installation point for evolution-gated prompts (contract #14 + #47).
- Selection protocol exports at package root (#181): `compare` / `compare_paired` / `HoldoutSplit` mirrored the evolution-memory export pattern.

## 0.33.0 (2026-11-27)

### Added

- Skill retrieval + prompt injection consuming the fusion-trainer skill-library contract (#174, #175): deterministic retrieval (task_id match first, then tool overlap, success_count-ordered), block rendering single-sourced in `fusion_trainer.skills` (lazy import, typed `SkillRetrievalError`), telemetry fail-open `inject()`, `used_skills_entry` outcome sidecar for the mining feedback loop. See `docs/contract.md` #43.

## 0.32.0 (2026-11-26)

### Added

- `TeamMember.privacy` constraint - per-member privacy routing carried in spec metadata (#173). Kernel transports the constraint; consumers own enforcement.

## 0.31.1 (2026-11-26)

Docs release (issues #169, #170, PR #171).

### Documentation

- **README_CN.md added** (#170, #171): faithful Chinese mirror of
  README.md (structure, commands, issue references preserved); bilingual
  docs convention now holds — keep both in sync on future changes.
- Audit 2026-11-26 residual closed (#169): the "8 TODO markers" finding
  was a false positive — the 3 `TODO` occurrences in compactor.py are
  the retention-list TODO-extraction feature strings, not code debt.

## 0.31.0 (2026-11-22)

Six Paseo-parity + TokenEconomizer-parity kernel features (issues
#156/#157/#158/#159/#160/#164).

### Lifecycle hardening

- **Cancellation idempotency** (#156): `CancellationRegistry` — cancel
  tokens carry turn identity; stale tokens are no-ops that never settle
  new work; repeat cancel is idempotent; `mark_ambiguous` blocks new
  work until explicit `rebind()` (no silent split-brain).
  `TURN_INTERRUPT`/`TURN_REBIND` hook events added.
- **Terminal-row invariant** (#157): `TerminalRowTracker` +
  `wire_terminal_invariant` — at turn end (STOP/SESSION_END/ERROR) every
  open transient row is force-closed and annotated; the persisted
  timeline never dangles in-flight rows.

### Structured HITL + provider seam

- **Structured permission requests** (#159): `PermissionRequest` /
  `PermissionResponse` / `resolve_request` — kind (tool/plan/question/
  mode/other), per-action intents (implement/implement_resume/dismiss),
  `follow_up_prompt` honored only for implement intents (plan-approval-
  to-implementation). allow/deny stays the degenerate case.
- **Provider adapter contract K1** (#158): `AgentClient`/`AgentSession`
  Protocols, normalized `ToolCallDetail` + `AgentStreamEvent` (18
  variants), `AgentCapabilityFlags` dual-channel gating; compaction
  stays harness-owned.

### Team comms + experience layer

- **Member comms mechanisms** (#160): system envelopes with
  anti-spoofing (`sanitize_human_prompt` quotes forged envelope lines),
  durable JSON-persisted finish subscriptions (supersession, exponential
  retry, restart recovery, ack-on-delivery), member detach/cascade
  lifecycle.
- **Cross-session experience layer** (#164): `LoopGuard` +
  `SpiralState` (deterministic loop guard — envelope threshold from
  successful-turn percentiles, redirect-never-abort, fail-open) and
  `ToolPruner` (evidence-based tool-prune proposals, protected tools,
  3x notebook streaks, reversible, decide-vs-apply split).

## 0.30.0 (2026-11-21)

Destructive-gate message type for the team mailbox (issue #153, PR
#154): `destructive_gate` admitted to the `MSG_TYPES` whitelist as
inert mailbox data.

### Team mailbox

- `MSG_TYPES` gains `destructive_gate` — a typed approval card the
  consumer routes to the host-side ApprovalGate/HumanGate queue. The
  kernel never resolves it; approval resolution stays host-side.
- Message-type validation semantics unchanged: the enum is checked,
  not the semantics. Pre-extension inbox records load unchanged.

## 0.29.0 (2026-11-20)

Optional fusion-executor backend for SandboxPolicy (issue #150, user
ruling 2026-11-20): native macOS sandbox + PTY + Git-snapshot rollback
as an opt-in execution backend. The 0-runtime-dep invariant holds —
the adapter is an optional extra with a lazy import.

### Optional execution backend

- `FusionExecutorBackend`: SandboxRunner-protocol adapter over
  `fusion_executor.FusionSandboxExecutor`. Absent package / unbuilt
  native extension = typed `ExecutorBackendUnavailable`; core paths
  gain zero dependencies.
- **Rollback policy**: Git snapshot before each sandboxed run
  (`last_snapshot_id`), explicit `snapshot()` at factory-impl-node
  entry, `rollback(id)` restores pre-node state for failed nodes.
- `select_sandbox_runner(preferred, default_runner)`: deterministic
  fallback with logged warning; no-runner deny behavior unchanged
  (fail-closed). Other consumers unaffected.

## 0.28.0 (2026-11-20)

Untrusted-data discipline + escalation invariant (issue #147) — the
harness answer to indirect prompt injection via tool results
(AgentDojo arXiv:2406.13352, InjecAgent arXiv:2403.02691). A
structural differentiator: LangGraph / CrewAI / OpenHands ship no
equivalent invariant.

### Untrusted-data discipline (S2)

- New pure module `fusion_harness.untrusted`: `INJECTION_PATTERNS`
  table + `scan_untrusted(text)` — deterministic regex, zero model
  calls.
- `ToolFunnel.run_tool` scans every tool result: matches set
  `funnel.untrusted_seen`, emit `tool_result_scan` {origin:
  "tool_result", untrusted, matches}; `tool.after` payloads carry
  `origin: "tool_result"`.
- `content_scan` permission rule source extended with the same
  heuristics over call args.

### Escalation invariant (S3)

- While `untrusted_seen`, destructive-class calls with no wired
  approval gate are denied at a new `escalation` stage — regardless of
  permission mode including bypass and permission opt-out; typed
  reason + `escalation_invariant` event.
- Wired gate satisfies the invariant through stage 2c host approval.
  The invariant only adds denials, never widens.

## 0.27.0 (2026-11-20)

Model-tier vocabulary + deterministic tier policy (issues #141+#142):
the biggest untaken cost lever in multi-agent paths (FrugalGPT
arXiv:2305.05176, RouteLLM arXiv:2406.18665) — the kernel gains the
vocabulary and the policy, never the routing model.

### Model-tier vocabulary (issue #141)

- `TeamMember.model_tier` and `SpawnBrief.model_tier` carry
  `VALID_MODEL_TIERS` (`""`/`"cheap"`/`"strong"`), validated at
  construction (`TeamDefError`/`SpawnBriefError`). Consumers own the
  mapping to actual models; zero model calls.

### Per-phase tier policy hook (issue #142)

- `tier_policy.recommend_tier(step_kind)`: deterministic table —
  tool_call/planning/member_execution -> cheap,
  synthesis/decision/verification -> strong, unknown -> "" (fail-open).
- `TeamRuntime.run_member` resolves precedence explicit member tier >
  brief hint > policy default into `spec.metadata["model_tier"]` and
  emits `tier_recommendation` {member, task_id, tier, source, reason}
  so cascade effect is measurable in ObservabilityLoop.

## 0.26.0 (2026-11-19)

Agent-practices wave 4: self-check hooks on the two coordination engines
(#131-#134) — post-compaction validation, edge-level failure candidates,
team-phase evaluator checkpoints, duplicate-work detection.

### Post-compaction state validation (issue #131)

- `CompactionConfig.validator`: optional callback run after every
  compaction; bool or (ok, verdict) result, exceptions become a failing
  verdict. Emits `compaction_validated` with before/after tokens and
  verdict. Unwired = zero behavior change.

### Edge-level failure candidates (issue #132)

- `FailureAnalyzer` run reports gain `handoff_candidates`: consecutive
  node switches within a 3-step window of the decisive moment, each with
  from_node / to_node / distance / reason — isolates whether the handoff
  between agents, not an agent itself, caused the failure.

### Team-phase evaluator checkpoint (issue #133)

- `ParallelTeam(phase_evaluator=..., lifecycle_bus=...)`: after the
  member phase, a falsy verdict, `{"ok": false, "reason": ...}` dict, or
  evaluator exception marks surviving member outcomes `blocked` and
  emits `team_evaluator_block`. Fail-safe, never re-raised.

### Duplicate-work detection (issue #134)

- `TeamRuntime(duplicate_threshold=N)`: observed tool_call events fold
  into per-phase counters keyed by normalized `tool(sorted-args)`
  (values truncated to 120 chars). N distinct members on the same key
  emit one `team_duplicate_work` + logged warning; counts exposed via
  `duplicate_work_stats()`. Deterministic, zero model calls, default off.

## 0.25.0 (2026-11-19)

Round-3 practices batch: sidecar embedding, observability loop, policy
knobs from the 2026-11-19 agent-practices survey (#122-#125), plus the
wire-or-demote export sweep.

### Sidecar protocol v1 (issue #110)

- `fusion_harness.sidecar`: stdio JSON-RPC kernel embedding — external
  hosts drive the harness over a versioned protocol with a conformance
  suite.

### Observability loop (G4)

- Failure attribution events roll up to an (agent, step, mode) report so
  runs feed their own verdicts back into scheduling.

### Threshold-triggered compaction (issue #122)

- `CompactionConfig.trigger_ratio` (default None = consumer-invoked):
  `trigger_threshold()` + `should_auto_compact(tokens)` give
  LLMFunnel/sidecar a single auto-trigger policy (~80-92% of window per
  Anthropic/Manus practice); ratios outside (0.0, 1.0] raise.

### Decisive-moment localization (issue #123)

- `FailureVerdict.evidence_distance` (steps from cited evidence to run
  outcome) + per-run `decisive_moment` {step, agent, distance, reason,
  score} scored `weight / (1 + distance)` over recorded trajectory
  candidates — Who&When without counterfactual replay.

### Fan-out budget ladder (issue #124)

- `validate_brief` hard-errors above `FANOUT_HARD_MAX` (20);
  `fanout_warnings` flags out-of-band concurrency with the ~15x
  token-multiplier warning; the sanctioned 10-15 complex band is silent.

### Durable awaiting_human checkpoints (issue #125)

- `HumanGate(checkpoint_ref=<CheckpointStore>)` mirrors pending questions
  as checkpoint entries under the `awaiting_human` state marker;
  answer/cancel update the same seq in place; checkpoint failure keeps
  the JSON queue authoritative.

### Wire-or-demote export sweep

- Zero-consumer surface demoted from root exports per the G rulings;
  `fusion_harness.__init__` now carries only wired names.

## 0.24.0 (2026-11-19)

Safety + scheduling batch — implements design docs #97-#101.

### Provenance tags (issue #97)

- `ProvenanceTracker` tags every `ToolFunnel.run_tool` result with an O(1)
  metadata sidecar (`Provenance`: source tool, origin
  user_input/external/derived, taints); downstream calls whose args contain
  exact substrings of tainted outputs inherit the union of taints; outbound
  tainted args to `EXFIL_CAPABLE` tools require approval, derived args to
  high-risk tools default deny. Narrow-only, consulted after the permission
  engine; unwired tracker = zero behavior change.

### Policy-as-artifact (issue #98)

- `validate_policy` + `PolicyEngine` (Progent rule DSL, no eval/regex):
  JSON policies with glob tool patterns and fixed constraint ops; deny-wins
  stack composition where a policy allow never widens a permission deny;
  policies are ArtifactStore artifacts; `attach_policy_to_checkpoint`
  records `active_policies` in checkpoint metadata (forks inherit);
  `policy_diff` for rule-level drift.

### Proactive consolidation verbs (issue #99)

- `Consolidator` FOLD (citable `[fold]` summary backed by the immutable
  archive, reversible via `undo_fold`, pre-fold checkpoint), DROP (reason
  required, refuses retention-list content, never archived), REWRITE
  (bounded merge, over-cap raises and falls back to FOLD). Opt-in via
  `ConsolidationConfig.enable_proactive`. `evals/compact_bench.py` gains a
  consolidation axis with undo-fidelity + cap-refusal gate.

### Memory consolidation op set (issue #100)

- `MemoryConsolidator` decides each candidate against retrieval neighbors:
  ADD/UPDATE (near-duplicate merge, conflicting value supersedes with
  tombstone)/DELETE (retraction; metadata tombstone, never deletion)/NOOP
  gray zone; A-MEM-style bounded retroactive refresh;
  `MemoryBridge(consolidator=...)` routes clean compaction summaries
  through the gate. `evals/memory_bench.py` scores accurate retrieval,
  test-time learning, long-range linkage, selective forgetting.

### Communication topology scheduling (issue #101)

- `TOPOLOGY_BANK` (chain/star/mesh/role_filtered/lead_only as data) +
  `TopologySelector` scoring role fit vs token cost under a hard budget and
  fanout pre-filter; wired into `TeamRuntime` behind
  `enable_topology_scheduling` / `FUSION_TEAM_TOPOLOGY=1` — the selector
  proposes the per-step send set, the wired `budget_ref` disposes each
  send, selector faults fall back to a loud full broadcast; steps recorded
  in `TopologyTelemetry`. Default off.

## 0.23.0 (2026-11-19)

Reliability + observability batch — issues #88-#96, plus design docs
for the review-gated batch #97-#101.

### Summary refusals + failure stats (issue #88)

- `Compactor._summarize_via_mlx` classifies empty/refusal LLM output
  (`_REFUSAL_PATTERNS`, `_classify_summary_failure`), retries once with a
  neutral reworded prompt, falls back to the deterministic summarizer on
  the second failure with a `compaction_fallback` event;
  `Compactor.failure_stats` (llm_calls/refusals/empties/retries/
  fallbacks) + `failure_rate()`; sync `compact()` now routes MLX
  summarization when a gateway is wired; `evals/compact_bench.py` report
  carries `compaction_failures` + `compaction_failure_rate`.

### Monotonic child permissions (issue #89)

- `ScopedPermissionEngine.child(level, extra_rules)` clamps a wider
  requested level to the parent's permissiveness (`PERMISSIVENESS`
  ranking) with a warning; more-restrictive levels honored; parent deny
  rules copied as an immune floor (`revoke()` skips them); high-risk
  inheritance unchanged.

### Fail-closed hook resume (issue #90)

- `HookEngine` pre-tool hooks that raised are re-armed on resume; the
  resumed call re-runs the full admit chain instead of inheriting a
  stale pass (tests cover deny-then-resume, error-then-resume, command
  hooks staying blocked without the env opt-in).

### Budget meter + failure modes (issues #91, #92)

- `LLMFunnel.meter()` — calls, prompt tokens, cache hit rate, failures
  by kind (`parse_error`/`truncation`/`other`), failure rate, fallback
  signals, loops, budget spend/exceeded; `post_llm` gains
  `finish_reason`/`parse_error`, billing skips parse-error payloads;
  truncation emits `model_fallback_required`.

### ReDoS-guarded regex surfaces (issue #92)

- `fusion_harness.regex_guard.guard_search` — pattern/input caps, bounded
  compile cache, never raises; wired into `PermissionRule.matches`,
  hook matchers, risk bands, and dangerous-pattern scans;
  `artifact_scan` truncates oversized scan input with an info finding.

### Failure attribution (issue #93)

- `FailureAnalyzer` with pinned MAST vocabulary (14 modes, 3 clusters,
  `MASTMode`/`MAST_CLUSTERS`/`cluster_of`); deterministic coarse
  ranking (error weight > failure keywords > repeated identical calls)
  plus injectable pinpointer; unknown pinpointer modes warn and map to
  `flawed_reasoning_on_info`.

### Tool-output spill + grep-back (issue #94)

- `ToolOutputSpill` — oversized tool results spill to ArtifactStore
  (pass-through with `spill_error` on store failure), head/tail preview
  in context, `grep()`/`read()` bounded re-entry with path-escape
  rejection, per-run spill telemetry.

### Stream loop detection + fallback signals (issue #95)

- `LoopDetector` (sha1 window, per-surface: thinking/text/tool_args)
  on `LLMFunnel` and `ToolFunnel`; `llm_loop_detected` /
  `tool_loop_detected` events; repeated content counts into the meter's
  `loops_detected` and `fallback_signals`.

### Cache-warming payback gate (issue #96)

- `CacheWarmingGate.decide(PrefixTelemetry)` — warming recommended only
  when expected prefill saving beats the warm cost by `WARM_MARGIN`,
  with minimum prefix size and reuse-rate floors; `observe_and_decide`
  for batches, `warm_list()` + `snapshot()` telemetry.

### Design docs (issues #97-#101)

- Design-only documents under `docs/design/` (CaMeL provenance tags,
  Progent policy-as-artifact, proactive consolidation, memory
  consolidation ops, topology scheduling) — implementation gated on
  design review.

## 0.22.0 (2026-11-18)

Host-hardening gap batch — issues #72-#76, plus legacy-pool fix #81.

### KV-cache hit-rate telemetry (issue #76)

- `CacheTelemetry` on `LLMFunnel`: cached vs uncached input split from
  provider usage payloads (OpenAI `prompt_tokens_details`, Anthropic
  `cache_read_input_tokens`, generic `cached_tokens`), per-run and
  aggregate hit rate, append-only prefix-stability counter with
  diverge-index break events, `prefix_break` lifecycle event.

### Checkpoint lineage fork (issue #74)

- `CheckpointState.lineage_id` + `parent_checkpoint`;
  `CheckpointStore.fork()` branches into a NEW lineage with an identical
  state copy — the original stays resumable untouched. `fork_chain()`
  walks root-first; `lineage_checkpoints()` queries the new column
  (guarded `ALTER TABLE` migration for pre-lineage stores); `prune()`
  never removes the lineage root.

### Host-owned destructive approval gate (issue #73)

- `destructive_gate.ApprovalGate`: table-driven destructive
  classification; tool-server confirmation fields never authorize;
  approval tokens ride the #66 queue, idempotent per call id,
  single-redemption, replay across call ids rejected with telemetry;
  `ToolFunnel` stage 2c denies destructive calls without a host grant.

### Memory write gate + artifact scanning (issue #75)

- `artifact_scan`: stdlib regex sets for prompt-injection and
  credential-exfiltration patterns, persistent queryable quarantine,
  untrusted-content stamping. `MemoryBridge` gates all memory writes
  (flagged content stored stamped `origin=untrusted`, never silently
  consolidated, never injected); `parse_skill` blocks flagged SKILL.md
  bodies at load via `SkillScanError`.

### Compact-Bench A/B eval gate (issue #72)

- `evals/compact_bench.py` + three recorded fixture transcripts: same
  task state scored full-history vs compacted against a deterministic
  context-availability stub (zero model calls). CI gate fails on
  task-success drop or rule-recall loss; seeded known-bad summarizer
  proves the gate can fail.

### Trajectory legacy-pool tolerance (issue #81)

- `_adapt_cowork` falls back to `member` / `workflow` node scope for
  legacy workflow-level events with empty `node_id`;
  `TrajectoryReader(skip_corrupt=True)` skips bad lines with a warning
  (default stays strict).

## 0.21.0 (2026-11-18)

HumanGate queue + JSON repair.

### HumanGate generic pending-question queue (issue #66)

- `HumanGate` doubles as a generic pending-question queue: `ask()`
  gains `requester` + `ttl_s` (lazy expiry), `resolve()` is a
  single-winner resolve that never raises, `list_questions()` filters by
  status/requester/session. Daemon exposes list/resolve; agents block on
  `wait()` (block policy) or poll `take_reply()` (continue policy).

### Stdlib JSON-repair helper (issue #67)

- `parse_repair(text)`: strict `json.loads` first, then a deterministic
  repair ladder — markdown fences, balanced-span extraction from prose,
  single- to double-quoted strings, trailing commas, truncated-output
  completion. Exhaustion raises `JSONRepairError`; no silent wrong data.

## 0.20.0 (2026-11-18)

Third multica-borrow batch — team run operations, issues #63-#65.

### Per-run event streams (issue #63, multica borrow F2)

- `TeamRuntime.run_member` records a per-run event stream via
  `session_log.py`: `run_started / prompt / tool_call / tool_result /
  tool_error / final / run_finished`, timestamped, one JSONL per run at
  `<state_dir>/runs/<task_id>/<attempt>.jsonl` (attempt increments per
  dispatch; the stream's session_id is the attempt number — task_id,
  member and team ride every event payload). A failed run replays
  completely, tool_error included.
- Redaction before write: sensitive key names (secret/token/password/
  api_key/authorization/credential/...) → `***`; embedded `KEY=value` /
  `KEY: value` patterns inside string values → value part `***`.
- `run_finished` carries usage straight from the funnel ledger balance
  (prompt/completion/reasoning/total — tolerance 0, no re-aggregation);
  session counter fallback when no ledger is wired.
- Plumbing is additive: `SubagentRunner.run(..., event_sink=None)`;
  `SubagentSession.log_event()` forwards to the sink and is a no-op
  without one — the plain subagent spawn path is unaffected. Stream
  open/write failures log a warning and degrade, never fail the run.

### Mid-run steering (issue #64, multica borrow F3)

- `run_member` attaches an `asyncio.Queue` supplement queue per run
  (detached when the run ends); `TeamRuntime.steer_member(task_id,
  content, origin="operator"|"lead")` queues `[steer] operator note:`
  / `[steer] lead note:` messages. No harness-side cap — the daemon
  owns the 3-per-run cap (agent-studio #748); harness applies whatever
  arrives.
- The member loop drains via `SubagentSession.drain_steers()` at
  AgentGraph node boundaries only — injection points are the drain
  calls, never mid-tool-call. Each drained note records to the run
  stream as a `steer` event, so steering is visible in replay.

### Task wakeup rules (issue #65, multica borrow F4)

- `TeamRuntime.add_wakeup(task_id, rule)` stores `{kind: at|every,
  at/every, on_timeout: wake|end, expires_at}` in
  `task.metadata["wakeups"]`; validation on write; `on_event`
  conditions are phase 2 and rejected in v1; cap 8 armed rules per
  task at the runtime boundary (fired rules free cap space).
- `check_wakeups` fires due rules — `at` exactly once, `every` on its
  interval: `wake` moves a blocked task back to `queued` (the lead's
  pick pool; `queued -> in_progress` transition added), `end` cancels
  with reason `wakeup_timeout`. Expired rules prune lazily on task
  read — no sweeper, no new retention policy. Rules survive
  `save_state`/`load_state`.

Tests: 516 → 555 (39 new). All stdlib, no new dependencies.

## 0.19.0 (2026-11-18)

### Team member context — resident context + SPEC.md injection (issue #61)

- `TeamMember` gains `context: str = ""` — resident per-member knowledge
  passed via `teams.register`; no filesystem semantics (team members are
  in-process `SubagentRunner` runs: no cwd, no AGENTS.md load, so role
  knowledge was previously lost across rounds).
- `TeamRuntime.run_member` now assembles the member prompt before
  dispatch, prepending two sections ahead of `brief.objective`:
  - `[team spec]` — contents of `<state_dir>/SPEC.md`, truncated at 4KB
    (console AGENTS.md cap convention), with the absolute path appended
    so a member whose allowlist includes `file_read` can pull the full
    file; the file is re-read on every dispatch, so SPEC edits apply to
    the next member brief without restart.
  - `[member context]` — the member's resident `context` field,
    truncated at 2KB.
- Graceful degradation: a missing SPEC.md is skipped silently; empty
  sections are omitted (prompt unchanged when both absent); members
  whose `tool_allowlist` lacks `file_read` still get the injected text
  — injection never errors.
- Boundary rulings respected: all team semantics assemble in
  `TeamRuntime.run_member`; `SubagentRunner` is untouched (plain
  subagent spawns unaffected); dispatch stays leader-driven (phase-2
  member self-claim will reuse the same assembly line).

Tests: 503 → 516 (13 new). All stdlib, no new dependencies.

## 0.18.0 (2026-11-18)

Second fusion-mlx research-handoff batch — four features, issues #52-#55.

### Compaction v2 — resolvable archive links (issue #52, ports fusion-mlx M11)

- `fusion_harness.compaction_archive`: append-only JSONL base archive.
  `CompactionArchive.append(messages)` stores evicted tool-result spans
  and returns `archive://span-N` links; compaction clear-stubs cite the
  link so the eviction is resolvable instead of lossy.
- `resolve(link)` replays a link back to its messages;
  `DanglingLinkError` on malformed or unresolvable links (bug, never a
  degraded mode). `rehydrate(messages, archive)` expands links for
  replay; `cite_link` / `extract_links` helpers. Restart-safe via
  reload-on-construct; compaction never mutates written span bytes.

### Handoff verification — permission ledger replay (issue #53, ports M12)

- `PermissionEngine.evaluate()` now records every outcome to an
  in-memory ledger; `export_ledger()` hands the segment to the receiver
  (honest handoffs pay only the replay pass).
- `fusion_harness.handoff_verify`: `verify_handoff(claims, ledger)` —
  a claim passes only on a recorded ALLOW; absent = "not recorded"
  (fabricated), deny/ask = "denied" (unauthorized); both fail loudly,
  never silent-accept. `ledger_for_transport` / `claims_for_transport`
  wrap the payload for `SpawnBrief.metadata`; `verify_spawn_brief`
  treats a missing ledger or claims as a failure.

### Skill library lifecycle — four gates, pruning, routing (issue #54, ports M13)

- `fusion_harness.skills.SkillLibrary` gates every write: generation
  (non-empty provenance), verification (each `SkillCase.must_mention`
  token present in `render_prompt()`), canary (`canary_confirmed`),
  rollback (modification requires current `base_version` — stale base
  rejected). Versioned history per skill; `rollback(name, version)`.
- Usage pruning: `prune(min_uses, window_s)` archives cold skills —
  archived skills stay in the registry but are unselectable; nothing
  hard-deletes. `select(task, top_k)` routes by task-feature token
  overlap over name + description + body.
- `SkillRegistry.replace(skill)` for versioned modification (plain
  `register` still rejects duplicates).

### Telemetry-only annotations (issue #55, ports M14; observation only)

- `trajectory.mark_discardable(record, reason)` annotates spans with
  `payload["discardable"]` — reasons limited to `stale_tool_output` /
  `superseded_turn`; unknown reasons rejected; nothing is actually
  dropped until the fusion-mlx engine API (M14 #1645) exists.
- `PrefixStabilityTracker`: `observe_messages(agent_id, messages)`
  samples the system + first-user prefix; `report()` emits per-agent
  `{stability, turns}` — first turn is baseline, not counted. Harness
  only reports; the warm-list threshold stays with fusion-mlx.

### Process rules (from issue #52 review)

- Prompt-side features are tested through the real object path (no
  string-only assertions on generated prompts).
- Telemetry refactors carry rate/arrival assertions so the metric
  cannot drift silently.

Tests: 453 → 503 (50 new). All stdlib, no new dependencies.

## 0.17.0 (2026-11-18)

### Code-mode tool executor (issue #50, ports fusion-mlx M10)

- `fusion_harness.code_mode`: prompt-side code-mode transform against any
  OpenAI-compatible backend — `render_stubs(tools)` renders the registry
  as a Python stub module with signatures + return-shape hints (pydantic
  inputs normalized via model_dump, M10 #1644 gotcha; parity snapshot test
  vs the fusion-mlx renderer, cross-repo manual trigger not a dependency),
  `parse_code_block` extracts fenced python blocks, `inject_code_mode_
  messages` merges prompt + stubs into the leading system message.
- `CodeExecutor` protocol: harness defines the contract, execution
  backends implement it — harness never runs code itself. Two stub
  renderers coexist by design (harness is stdlib-only, fusion-mlx cannot
  depend on harness).
- `CodeModeTurn`: parse → stub-name mapping (unknown function names
  rejected, mapping strictly bound) → permission admission → execute →
  traceback loop (execution exceptions feed back as the next message for
  self-repair, bounded by max_iterations). Ruled allowlist semantics
  (decision 2026-11-18): the script as a whole passes the permission
  engine in ONE admission pass — every called stub must be allowed,
  unmatched tools evaluate to "ask" in an armed engine and deny, no
  per-stub execution interception; engine errors fail closed. Budget:
  turn refuses when the wired budget_ref reports exceeded (existing
  funnel policy); telemetry events carry the `code` dtype axis.
- `CodeModeMetrics`: dual metric reporting aligned with M15 —
  elicitation (token savings) and expansion (task success rate)
  reported separately, never conflated. 30-turn synthetic trajectory
  replay test lands inside the paper's 70-90% band.
- 33 new tests; suite 420 → 453.

## 0.16.1 (2026-11-17)

### read_segment follow-ups (issue #48)

- UTF-8 chunk-boundary fix: fixed byte ranges no longer misclassify CJK
  segments as binary — an incomplete multibyte tail (up to 3 bytes) is
  held back to the last character boundary and carried by the next
  segment (`next_offset` backs off accordingly); base64 fallback only
  when the trimmed segment is still invalid. Mirrors fusion-console
  e46ca59 (`attachments.go`).
- Budget-exhausted marker: when `SegmentBudget.admit` clamps to 0 bytes
  mid-file, result now carries `budget_exhausted: true` (rendered output
  appends `[budget exhausted for this turn: stop reading this file]`)
  instead of an empty non-eof success that invited same-offset retry
  loops. `budget_exhausted: false` on all normal reads.
- Contract note: `next_offset = end` + `eof: true` is the canonical eof
  shape (fusion-console aligned in e46ca59; fusion-rag #156 to follow).
- 8 new tests; suite 412 → 420.

## 0.16.0 (2026-11-17)

### file.read_segment contract + budget funnel integration (issue #46)

- `fusion_harness.file_segment.read_segment(file_ref, offset, max_bytes,
  policy, budget, turn_id)`: bounded byte-range read primitive (HTTP-Range
  parity — fusion-rag #156 serves the same shape). Hard cap (256 KB
  default) enforced inside the tool layer: oversize requests are CLAMPED,
  never errored whole. Result carries `content`/`total`/`next_offset`/
  `eof`; binary content returns base64 with an `encoding` flag. Missing
  file raises (fail-visible).
- Citable header: every result starts with
  `[segment file=... bytes=START-END/TOTAL]` — compaction eviction embeds
  the header in the cleared stub and `RetentionList` files segment headers
  under constraints, so summaries cite what was already read.
- `SegmentPolicy(max_bytes_cap, per_turn_bytes)` + `SegmentBudget`:
  per-(turn, file_ref) byte ledger — bounds total attachment consumption
  per turn independent of call count; exhaustion clamps to 0 bytes (eof
  stays False), never errors. `render_segment_result` produces the
  funnel-ready string that flows through `ToolFunnel.run_tool` like any
  tool output — no special casing downstream.
- 27 new tests (incl. compaction preservation); suite 385 → 412.

## 0.15.0 (2026-11-17)

### HumanGate: async human-approval hook + sink (issue #44)

- `fusion_harness.human_gate.HumanGate(state_dir, bus)`: structured question
  queue for long-running sessions — `ask(session_id, question, payload,
  reply_schema, policy)` emits to a persistent on-disk queue
  (`human_gate_queue.json`, atomic tmp+replace writes) plus a
  `human_gate.question` lifecycle event; `reply(question_id, answer)`
  validates against the reply schema (deliberate JSON-schema subset:
  required + per-key type names, bool-never-int-field), marks answered,
  wakes in-process waiters. Invalid reply rejected loudly, question stays
  pending. `cancel` wakes waiters with None.
- Policies: `block` = `await wait(question_id, timeout)` park point,
  resolves with reply; already-answered (including answered before a
  restart) resolves immediately. `continue` = session proceeds; reply
  consumed later via `take_reply` (consumed-once semantics).
- Restart survival: pending questions AND unconsumed replies both reload
  on construction; corrupt entries skipped with warning, corrupt file
  starts empty. Session routing via `pending(session_id)`.
- Additive sink kind beside existing permission sinks — no engine-loop
  changes, zero model calls. 30 new tests; suite 385.

## 0.14.1 (2026-11-16)

### CI efficiency retrofit (issue #41, fusion#2 checklist)

- Workflows: concurrency cancel groups by ref on ci/docs (release grouped,
  never cancelled mid-publish); pip dependency cache keyed on pyproject.toml
  for ci matrix + release jobs; sharding and nightly assessed as not needed
  (full matrix 15-47s). Workflow-only change, zero code delta.

## 0.14.0 (2026-11-16)

### Chat standardization C1 + lenient coercion (issues #38 #39)

- `team_runtime` (#38, C1): `TeamMessage` extended — `msg_id` generated at
  send ("msg_"+hex8, stored in inbox record; `send` now returns
  `{"delivered": bool, "msg_id": str}`), `reply_to` (format-validated msg_
  prefix, existence unchecked), `mentions` (declared members only, unknown
  = TeamStateError at send/broadcast time; broadcast rejects up front),
  `attachments` (artifact refs, shape-validated only), `audio_ref` +
  `transcript` (voice = text message with fields; MSG_TYPES unchanged).
  Pre-extension inbox records load with defaults. Additive; bare-bool
  callers adapt one line.
- `dag_node.coerce_params` (#39): opt-in `strict=False` lenient mode with
  cowork parity for LLM-generated params — per-field coercion, unconvertible
  values pass through with warning, "3.7" integer truncates, "a,b,c" array
  CSV-splits. Strict default unchanged.
- 8 new tests; suite 355. contract.md §23 + §25 updated.

## 0.13.0 (2026-11-14)

### Kernel convergence K1-K3 (issues #34 #35 #36, roadmap kernel-abstract-roadmap-2026-11-14)

- `fusion_harness.scoped_permissions` (#34, K1): scoped permission engine
  ported from cowork's 5-level permission_manager — deny-rules-first,
  file:/command:/url: scope prefixes (kernel adds path-boundary check and
  subject/expires_at/multi-scope), high-risk guard delegation
  (register_guard, engine owns no guard logic, fail-closed deny + queue),
  durable approval queue over CheckpointStore. Existing
  fusion_harness.permissions API untouched.
- `fusion_harness.dag_node` (#35, K2): BaseNode / NodeRegistry (duplicate
  rejection) / NodeContext / strict param coercion — kernel raises
  ParamCoercionError naming field+expected+received where cowork silently
  passes values through (intentional, recorded in parity table).
- `fusion_harness.checkpoint_binding` (#35, K2): canonical
  bind_node_state(store, outbox, run_id) — per-node CheckpointStore state +
  OutboxStore receipt idempotency (mark_emitted runs once; crash-recovery
  replay never re-executes committed effects).
- `fusion_harness.artifact_channel.ArtifactTools` (#36, K3): capture/read/
  list/diff over an existing ArtifactStore; refs-only interchange preserved.
- `fusion_harness.trajectory` (#36, K3): one normative JSONL record schema
  (DAG node_id and team member union; model_call_meta carries model name +
  token counts only — prompt/completion content rejected at construction);
  reader normalizes legacy cowork and studio shapes for gradual migration.
- Zero-model CI check extended to all new modules. 78 new tests; suite 347.
  contract.md §24-§26.

## 0.12.1 (2026-11-14)

### Depth enforcement in run_member (audit follow-up to #31)

- `TeamRuntime.run_member` now takes `depth` (caller's global orchestration
  depth, default 1) and raises typed `TeamStateError` when
  `depth + TeamDefinition.max_depth` exceeds 3 — max_depth was validated
  at definition time but not enforced at spawn time; closes the hole T3
  member-internal re-spawn would hit. 22 team tests (suite 269).

## 0.12.0 (2026-11-14)

### Team entity (issue #31, T1)

- `fusion_harness.team`: `TeamMember` + `TeamDefinition` + typed
  `TeamDefError` (duplicate names, empty namespace_key, depth overflow,
  member budget over lead budget). Pure validators, fail-visible.
- `fusion_harness.team_runtime`: `TeamRuntime` — lifecycle state machine
  (DEFINED -> ACTIVE to PAUSED and back -> DISBANDED, typed errors), task board
  (whitelisted transitions, blocked requires blocked_by, CAS-atomic
  claims), `run_member` (SpawnBrief enforcement + constraint stacking
  that can only tighten + summary lands on the board), JSON mailbox
  (delivered only on successful file write, type enum validated,
  broadcast one-per-member, never auto-injected), `save_state`/
  `load_state` round-trip. All events on LifecycleBus.
- Zero model calls in any TeamRuntime API (CI-greppable test).
- 21 new tests; suite 268. contract.md §23.

## 0.11.0 (2026-11-14)

### Collaboration discipline layer (issues #26-#29, insight 2026-11-14)

- `fusion_harness.spawn_protocol` (#26): SpawnBrief contract (7 required
  fields, typed SpawnBriefError on incomplete — vague briefs are bugs) +
  deterministic EffortTierConfig.resolve (1 agent <=3 calls; 2-4 subagents
  3-10; 10+ split >10). Pure functions, no model call.
- `fusion_harness.artifact_channel` (#27): ArtifactStore (full worker
  outputs to per-run dirs) + SummaryInjector (compressed summaries +
  refs at the FRONT of coordinator context, idempotent; Lost in the
  Middle placement). Deterministic fallback summarizer, injectable.
- `fusion_harness.playbook` (#28): append-only op log (add/update/delete
  with mandatory provenance episodes), tombstoned deletes, render() fold,
  trace() provenance. Anti brevity-bias / context-collapse (ACE).
- `fusion_harness.cache_discipline` (#29): assert_stable_prefix (byte-
  identical prefix check), check_append_only (mutation only at compaction
  boundaries), mask_tools + ToolAvailabilityState (mask, never remove —
  KV prefix stays valid across availability changes).
- 17 new tests; suite 247. contract.md §19-§22.

## 0.10.1 (2026-11-13)

### Security intel loop (issue #24, fusion-security contract v1)

- `fusion_harness.security_intel.RiskIntelClient`: calls fusion-security
  `POST /api/v1/agent/risk-score` (wire contract:
  `schemas/agent-risk-score.v1.json`, fusion-security PR #89) and pushes
  harness allow/deny decisions back to `/api/v1/agent/decisions` —
  closed feedback loop into the security audit stream.
- Opt-in `ToolFunnel(security_intel=...)`: unwired or unreachable endpoint
  = exact previous behavior (logged no-op, offline-first). Hints advisory
  by default (`security_intel` lifecycle event); `enforce_hints=True`
  turns an intel deny hint into a funnel denial. Harness stays the
  deny-first executor — permission decisions never overridden by intel.
- Exports: `RiskIntel`, `RiskIntelClient`. contract.md §18.
- 7 new tests (contract shape, advisory default, enforced deny, decision
  push on deny paths, offline no-op, unwired no-change). Suite: 230.

## 0.10.0 (2026-11-12)

### MCP HTTP transport (P1-1 completion)

- `fusion_harness.mcp.MCPStreamHttpClient`: Streamable-HTTP transport
  (JSON-RPC POST, JSON or SSE response, `Mcp-Session-Id` continuity) —
  same surface as the stdio client; pure stdlib (urllib off-thread).
- `MCPToolSource` unchanged — both transports feed the funnel identically.

### Orchestration primitives (kernel half of the ladder)

- `fusion_harness.orchestrator`: `BackgroundPool` (spawn/collect) +
  `ParallelTeam` (concurrent fan-out, sibling failures never cancel).
  Thin concurrency shapes over `SubagentRunner` — summary-only return,
  mode narrowing, budget isolation inherited. Workflow/DAG stays in
  fusion-cowork (contract.md §17).
- Exports: `BackgroundPool`, `ParallelTeam`.

### Consumer requirements filed

- agent-studio#675 (kernel wiring + sandbox runner + tokenizer),
  cowork#470 (DAG checkpoint binding + workflow ladder),
  mlx#1559 (CacheAdvisor + tokenizer + nightly bench),
  memory#42 (MemorySink/Source adapters).

## 0.9.1 (2026-11-12)

### Acceptance verification (evolution plan audit)

- `SubagentRunner(ledger_factory=...)`: per-subagent `TokenLedger` — token
  accounting goes through the ledger balance (single ownership, spec §3.4),
  caps enforced on recomputed balance, never a drift-prone field.
- `SubagentRunner.child_engine(parent_engine, spec)`: child
  `PermissionEngine` built from the parent's full rule snapshot + node-layer
  allow rules derived from the spec allowlist; deny anywhere still wins
  (deny returns on first match, ask outranks pending allow); child mode
  narrows, never widens.
- `PermissionEngine.rules_snapshot()`: flat rule list across global/graph/node
  layers, for building child engines without widening.
- New `tests/test_acceptance_verification.py` (14 tests): MCP deny-path
  through `ToolFunnel` (denied `tools/call` never reaches the server),
  compaction thresholds switching on counter identity, survival contract
  across warning/error/manual + reactive strip + MLX-gateway path, subagent
  ledger budget + child engine narrowing, SIGKILL-mid-session checkpoint
  reopen, receipt-cache replay no-op.
- `docs/plan-verification.md`: full acceptance-criteria -> test matrix for
  evolution-plan-2026-11; kernel scope 100% covered, consumer-tracked items
  listed explicitly.
- `docs/contract.md` §13: risk band -> execution tier mapping table.

## 0.9.0 (2026-11-12)

### Phase 3 surpass bets (evolution plan P3-1..P3-3)

- `fusion_harness.sandbox` (P3-3, G8): `ExecutionTier` (process/sandbox/
  blocked) + `SandboxPolicy` — destructive-band tools route to a
  consumer-provided runner; sandbox tier with no runner wired is denied
  (fail-closed); `ToolFunnel(sandbox_policy=...)` routes between admission
  and execution. Enforcement mechanism, not a second policy engine.
- Cache advisor (P3-1, G7): `CompactionConfig.cache_advisor` — engine-side
  advice on how many rounds to keep so compaction lands at stable prefix
  boundaries; advisor can only raise the keep window, never shrink it;
  advisor failures fall back to config.
- `fusion_harness.memory_link` (P3-2, G9): `MemorySink`/`MemorySource`
  protocols + `MemoryBridge` — compaction summaries persist to a sink,
  recall is just-in-time injection (bounded, after system prefix), recall
  failure is a no-op (memory is an upgrade, never a dependency).

## 0.8.0 (2026-11-12)

### Phase 2 structural upgrade (evolution plan P2-1..P2-4)

- `fusion_harness.checkpoint` (P2-2, G4): `CheckpointStore` (sqlite WAL +
  `synchronous=FULL`) — durable `CheckpointState` (messages, budget, mode,
  outbox offset), save/latest/load/list/prune; resume composes with outbox
  receipt idempotency so committed tool effects never re-execute.
- `fusion_harness.subagent` (P2-1, G3): `SubagentRunner` + `SubagentSpec` +
  `SubagentSession` — one subagent primitive (not a fleet framework):
  isolated child surface, tool allowlist intersected with parent surface,
  permission mode can only tighten (bypass > approved > default > plan),
  per-subagent budget/turn caps flag `capped`, summary-only return via
  `SUBAGENT_*` lifecycle events.
- `fusion_harness.skills` (P2-3, G2): SKILL.md-style `parse_skill` +
  `SkillRegistry` + deterministic `derive_permissions()` (2611.08905) —
  node-layer rules, deny-wins conflicts, unknown permission keys and
  missing names rejected at load (fail-closed).
- `bench/` (P2-4, G10): deterministic "future questions" compaction eval
  (2610.27301) with `bench/baseline.json` regression gate wired into CI.

## 0.7.0 (2026-11-12)

### Phase 1 convergence surface (evolution plan P1-1..P1-4)

Gap-fill per `docs/evolution-plan-2026-11.md` — MCP transport, real token
counting seam, compaction survival contract, tool-result clearing. Pure
stdlib; additive; no behavior change without config.

- `fusion_harness.tokens` (P1-2): `TokenCounter` protocol +
  `HeuristicTokenCounter` (legacy chars/4, default) +
  `CJKAwareHeuristicTokenCounter` (CJK ~= 1 token/char); `count_messages`
  helper; `CompactionConfig.token_counter` injects a model-accurate
  counter into the compactor.
- Tool-result clearing (P1-4): deterministic compaction stage collapses
  tool results older than `keep_recent_rounds` to identity stubs
  (`[tool result cleared: id=... bytes=...]`) before any summarization —
  Anthropic's safest-first principle.
- Survival contract (P1-3): pinned segments survive every compaction path
  — system messages validated verbatim post-compaction (degradation is
  logged as error and re-inserted), task goal re-pinned as
  `[Pinned task goal]` when compacted away; `Compactor.survival_manifest()`
  introspection.
- `fusion_harness.mcp` (P1-1): stdlib MCP stdio client
  (`MCPStdioClient` initialize/tools-list/tools-call over JSON-RPC line
  wire) + `MCPToolSource` exposing tools as `mcp__<server>__<tool>` for
  the funnel's existing permission engine (deny-first unchanged; transport
  carries no privilege).

## 0.6.0 (2026-11-10)

### Provider seam: adapter contract + ACP-compatible wire (#15)

Pattern adoption from t3code (provider-core / provider-acp server seam) —
re-implemented stdlib-only, no upstream code vendored. One adapter per agent
runtime; the host is runtime-agnostic; the seam is a transport, not a second
policy engine (funnels / permission engine / compaction apply upstream,
unchanged).

New public API (semver-minor: additive, no breaking changes):

- `fusion_harness.provider.events`: UI-agnostic `SessionEvent` model +
  `EventBus` fan-out (stable wire event-type constants).
- `fusion_harness.provider.adapter`: `ProviderAdapter` abstract contract
  (start/stop/new_session/prompt/respond_permission/close_session) and
  `AdapterHost` — registry, id allocation, and the HiTL permission seam
  (`request_permission` is fail-closed: no handler or handler error = deny).
- `fusion_harness.provider.wire`: ACP-compatible JSON-RPC 2.0 codec,
  line-delimited (initialize / session-new / session-prompt /
  session-update notifications / request-permission round-trip).
- `fusion_harness.provider.session`: `SubprocessSessionRuntime` — spawns the
  adapter driver subprocess, lifecycle state machine
  (new/ready/running/awaiting_permission/closed), streaming notifications to
  events, driver permission requests routed through `AdapterHost`.
- Top-level exports: `AdapterHost`, `ProviderAdapter`, `SubprocessSessionRuntime`,
  `RuntimeNotReady`, `ProviderSessionEvent`, `ProviderSessionState`
  (aliased; plain `SessionEvent`/`SessionState` remain the session-log types).

Non-goals (unchanged from the issue): no t3code provider fleet, no source-control
integration, no hosted relay, 100% offline.

## 0.5.0 (2026-11-08)

### Cross-cutting concern ownership: deadline / retry / idempotency / metering (#13)

New public API (semver-minor: additive, no breaking changes), spec
`verification-infra-spec-1108.md` §3.4 — one ownership point per concern,
consumers opt in:

- `Deadline` / `DeadlineExceeded`: caller declares the deadline once;
  `child()` budgets only shrink; `check()` fails honestly at expiry
  (cow#378 dual-timeout fix).
- `RetryPolicy` + `run_with_retry()`: single retry mediation point —
  exponential backoff capped at `max_backoff`, clamped to the deadline;
  `coalesce_retry()` collapses stacked layer policies with a loud warning
  (as#615 / as#649 outage-window fix). `TransientError` is the marker base
  for retryable failures.
- `idempotency_key()` + `ReceiptCache`: canonical `(scope, node, action)`
  keys and a standalone receipt table; `OutboxStore` command receipts (#11)
  now delegate to `ReceiptCache` — single idempotency implementation.
- `TokenLedger`: append-only authoritative usage ledger; balance is always
  a recomputed sum, JSONL-persisted and rebuildable.
- `docs/ownership-map.md`: one-page ownership map with per-repo removal
  list for private timeout/retry/idempotency code.

## 0.4.0 (2026-11-08)

### Transactional outbox + idempotent command receipts + startup reconcile (#11)

New public API (semver-minor: additive, no breaking changes):

- `fusion_harness.outbox` (#11): stdlib-only SQLite (WAL, `synchronous=FULL`)
  transactional outbox — `OutboxStore.commit_step()` persists run events and
  side-effect enqueue in one transaction; `claim_next()`/`settle()` give
  serial at-least-once delivery with a lease and **persisted** `available_at`
  backoff; `record_command()`/`execute_command()` dedupe replays by
  `command_id` receipt (duplicate-issue/PR guard, cowork#381);
  `reconcile(orphaned_run_ids)` requeues expired leases and retires
  orphaned-run effects at boot (t3code `ProviderRuntimeRecoveryService`
  pattern). Design note: `docs/adr-0002-transactional-outbox.md`.


## 0.3.1 (2026-11-07)

### Docs-system v1.0 adoption (P1 pilot)

- Adopted the fusion docs-system v1.0 contract (grid position: platform x
  developer): Tier 0 (`docs/product-page.md`, `docs/get-started.md`),
  Tier 1 (`docs/api-reference.md`, `docs/config-reference.md`,
  `docs/architecture.md`, recipes), frontmatter contract headers on
  README/CHANGELOG/contract/ADR.
- `ci/validate_docs.py`: stdlib-only static validator (frontmatter
  completeness, doc-set inventory, source_of_truth paths, redline scan,
  line budgets) + `docs.yml` CI workflow gating markdown PRs.
- Validator messages/comments are English-only; English-only source
  constraint applied repo-wide (PR #10).

## 0.3.0 (2026-10-28)

### Segmented tool pipeline, durable session log, engine-level confirmation tiers (#4/#5/#9)

New public API (semver-minor: additive, no breaking changes):

- `fusion_harness.session_log` (#4): durable append-only `SessionEventLog`
  (schema-versioned frozen `SessionEvent` records, monotonic seq, JSONL +
  fsync persistence, `SessionEventLog.load()` restart reconstruction,
  `replay()` reducer with explicit `incomplete_tool_calls` for crash
  mid-tool-call). Live `LifecycleEvent`s are structurally rejected
  (`TypeError`) — domain separation, not convention.
- `fusion_harness.pipeline` (#5): five-stage `ToolPipeline` — pre-execute
  waterfall → identity-protected `MonotonicGuard`s (immutable tuple, deny is
  final) → one-shot fail-closed approval → around-dispatch (timeout/retry) →
  post-execute waterfall, ending in a frozen `ToolResult`.
- `PermissionEngine` confirmation tiers (#9): `ConfirmationPolicy`
  (always/never/risk) + deterministic `score_tool_risk()` bands evaluated
  inside the engine; `evaluate(can_confirm=...)` fail-closed on
  non-interactive paths; `FunnelOutcome.confirmation` carries the decision.
- `LLMFunnel.pre_llm` compaction success tracking (#7): `compact_after`
  payload carries `success` + error; failed compaction passes original
  messages through unchanged.

0.3.0 consumer-integration additions:

- `ToolPipeline.run(approver=...)`: per-call approval responder — shared
  pipeline instances stay safe under concurrent admits.
- `ToolPipeline.run(admission_only=True)`: stages 1-3 only, dispatch
  deferred (consumers that execute tool bodies elsewhere).
- `permission_engine.evaluate()` and `approver.request()` may be async
  (awaitables are awaited in place) — async funnel-backed policy adapters
  and interactive approval bridges work without wrappers.

Consumer adoption: fusion-agent-studio routes every tool admission through
`ToolPipeline` (single admission path, no side doors) and records every
session into a durable `SessionEventLog` — issues #4/#5 closed end-to-end.

## 0.2.2 (2026-10-27)

Features of #4/#5/#9 as initially released to PyPI (superseded by 0.3.0's
consumer-integration additions above).

## 0.2.1 (2026-10-26)

### PyPI release pipeline (#3)

- Published to public PyPI as `fusion-harness`. Tag pushes (`v*`) now run
  `.github/workflows/release.yml`: test → build (`python -m build` +
  `twine check`) → publish via PyPI trusted publishing (OIDC, no token).
- Consumers no longer need `pip install git+...` preinstall steps —
  fusion-agent-studio and fusion-cowork CI now install from PyPI.
- Added `.github/workflows/ci.yml`: ruff + pytest on Python 3.11/3.12/3.13
  for every push to master and every PR.

## 0.2.0 (2026-10-25)

### Breaking: permission enforcement fails closed by default (#1)

`ToolFunnel` previously passed tool calls through when no `PermissionEngine` was
wired (opt-in enforcement via `FUSION_FUNNEL_REQUIRE_PERMISSIONS=1`). The
default is now **deny** — an absent engine is treated as a wiring bug.

Migration for operators:

- Headless/CI deployments that relied on passthrough must opt out explicitly:
  `FUSION_FUNNEL_PERMISSIONS=off` (or the legacy name
  `FUSION_FUNNEL_REQUIRE_PERMISSIONS=0`).
- Every opt-out skip logs `permission enforcement DISABLED via <var> — headless
  deployment?` so the state is always visible in logs.
- Deny-first rules, the 12 dangerous-pattern matchers, and plan-mode gating are
  unchanged — only the default changed.

### Kernel consolidation (#2)

- `fusion-harness` is now a hard dependency of fusion-agent-studio and
  fusion-cowork; their in-tree `_local` fallback copies and `KERNEL_SOURCE`
  shims are deleted. Import failure is a loud `ImportError`.
- `docs/contract.md`: the kernel behavior contract (funnel order, permission
  modes, hook fail-closed rules, compaction levels, env vars) — the TypeScript
  implementation in fusion-code conforms to this contract via its own parity
  tests rather than sharing runtime code.
- Test suite grew from 5 smoke tests to 59: per-module unit coverage
  (funnels/permissions/hooks/compactor) including the fail-closed acceptance
  criteria from #1.
- Fixed: callback-hook exceptions on fail-closed events
  (`PRE_TOOL_USE`/`POST_TOOL_USE`/`TOOL_DENY`) now block instead of being
  swallowed (audit P-3 completion).

## 0.1.0 (2026-10-25)

Initial extraction from fusion-agent-studio N0 kernel (#357).
