---
doc_id: fusion-harness/readme
product: fusion-harness
class: platform
entry: developer
doc_type: readme
title: { zh: "fusion-harness 总览", en: "fusion-harness" }
audience: developer
status: draft
version: 0.3.0
updated: 2026-12-07
owner: "@dahai"
source_of_truth:
  - README.md
---

<div align="center">

# fusion-harness


Part of the **Fusion** ecosystem: local-first AI infrastructure for Apple Silicon. Zero-dependency Python stdlib Agent runtime kernel. Built-in deny-first permissions, CaMeL-style taint provenance, budget funnels, replayable logs & context compaction. Explore the full stack on the [dahai80 GitHub profile](https://github.com/dahai80).
**Zero-dependency Python stdlib Agent runtime kernel — deny-first permissions, CaMeL-style taint provenance, budget funnels, replayable logs, and context compaction.**

*Part of the [Fusion](https://github.com/dahai80) local-first AI stack · Pure stdlib, zero external deps*

<p>
  <a href="https://github.com/dahai80/fusion-harness">
    <img src="https://img.shields.io/badge/Dependencies-0_(Pure_Stdlib)-8957e5?style=flat-square&logo=python&logoColor=white" alt="Zero Dependencies">
  </a>
  <a href="https://github.com/dahai80/fusion-harness">
    <img src="https://img.shields.io/badge/Security-Deny--First_%2B_Taint_Provenance-dc2626?style=flat-square" alt="Security">
  </a>
  <a href="https://github.com/dahai80/fusion-harness">
    <img src="https://img.shields.io/badge/Trace_Flywheel-JSONL_Emitter-2ea44f?style=flat-square" alt="Trace Flywheel">
  </a>
  <a href="https://bench.dpdns.org">
    <img src="https://img.shields.io/badge/Benchmarks-bench.dpdns.org-111827?style=flat-square" alt="Benchmarks">
  </a>
</p>

<p>
  <a href="https://github.com/dahai80/fusion-mlx">fusion-mlx</a> ·
  <a href="https://github.com/dahai80/fusion-gateway">fusion-gateway</a> ·
  <b>fusion-harness</b> ·
  <a href="https://github.com/dahai80/fusion-trainer">fusion-trainer</a> ·
  <a href="https://github.com/dahai80/fusion-bench">fusion-bench</a> ·
  <a href="https://github.com/dahai80/fusion-code">fusion-code</a>
</p>

</div>

Canonical agent harness kernel for the Fusion ecosystem: budget funnels, lifecycle
hooks, permission engine, and context compaction. Pure stdlib, zero dependencies.

## Consumers

- **fusion-agent-studio** and **fusion-cowork** import this package directly
  (hard dependency — `pip install -e fusion-harness`; no in-tree fallback copies).
- **fusion-code** (TypeScript) keeps its own implementation held to the same
  [kernel contract](docs/contract.md) by parity tests — cross-language runtime
  sharing is not the goal; contract conformance is.

The behavior contract for all runtimes lives in [docs/contract.md](docs/contract.md).
Architecture decisions are recorded as ADRs; see
[ADR 0001](docs/adr-0001-composition-unit.md): the composition unit stays
service-level, in-process everything-is-a-plugin is rejected, and the kernel
commits to three adopted disciplines (event log, segmented pipeline, fail-closed
approval).

## Modules

- `fusion_harness.funnels` — `LLMFunnel`, `ToolFunnel`, `LifecycleBus` (budget enforcement + lifecycle events)
- `fusion_harness.permissions` — `PermissionEngine` (deny-first permission checks) + `ConfirmationPolicy` tiers and the deterministic `score_tool_risk()` bands, evaluated inside the engine (issue #9)
- `fusion_harness.hooks` — `HookEngine` (lifecycle hook registry + dispatch)
- `fusion_harness.compactor` — `Compactor` (context window compaction with retention)
- `fusion_harness.pipeline` — `ToolPipeline` five-stage segmented tool execution: pre-execute waterfall, identity-protected monotonic guards, one-shot fail-closed approval, around-dispatch timeout/retry, post-execute waterfall — ending in a frozen `ToolResult` (issue #5)
- `fusion_harness.session_log` — `SessionEventLog` durable append-only, schema-versioned, replayable session event log; live `LifecycleEvent`s are structurally rejected (issue #4)
- `fusion_harness.provenance` — `ProvenanceTracker` CaMeL-style taint tags on tool results; outbound tainted args gated narrow-only after the permission engine (issue #97)
- `fusion_harness.policy_engine` — `PolicyEngine` declarative policy-as-artifact (Progent rule DSL); deny-wins stack composition, checkpoint lineage inheritance, `policy_diff` (issue #98)
- `fusion_harness.consolidation` — `Consolidator` proactive FOLD/DROP/REWRITE verbs (reversible fold, retention-list-safe drop, bounded rewrite) (issue #99)
- `fusion_harness.memory_consolidation` — `MemoryConsolidator` ADD/UPDATE/DELETE/NOOP op set at the memory write gate; tombstone-based forgetting (issue #100)
- `fusion_harness.team_topology` — `TOPOLOGY_BANK` + `TopologySelector` per-step communication topology scheduling (role fit vs token cost under budget/fanout) (issue #101)
- `fusion_harness.team_runtime` — `TeamRuntime` lifecycle state machine, task board, mailbox; opt-in topology scheduling via `FUSION_TEAM_TOPOLOGY=1` (issues #31, #101)
- `evals/compact_bench.py` + `evals/memory_bench.py` — offline regression gates for compaction, consolidation, and memory forgetting

## Security defaults (0.2.0, breaking)

Permission enforcement is **fail-closed by default**: a `ToolFunnel` without a
wired `PermissionEngine` denies every tool call. Headless/CI deployments opt out
explicitly:

```bash
export FUSION_FUNNEL_PERMISSIONS=off   # or FUSION_FUNNEL_REQUIRE_PERMISSIONS=0
```

Every call skipped this way logs `permission enforcement DISABLED via ...` — no
deployment is silently unarmed. See [docs/contract.md](docs/contract.md) §5 for
the full environment variable table.

## Task identity and settlement (unreleased)

A host can use `LLMFunnel(settlement_sink=...)` to send a bound job's per-call
settlement to a trusted in-process callback. The callback supplies the tenant
separately to `UsageLedger.record_post_llm`. The ledger validates v1 usage and
rejects conflicting replays for the same tenant and request. V1 raw totals
include cache reads and writes; metering excludes cache reads but includes
cache writes and output. The legacy socket dispatcher still carries
unversioned accounting; tenant labels there
are for filtering only. Sending v1 over the wire requires authenticated
ingress; a Unix socket alone does not authenticate the sender. See the
[FP-002 contract and fixture](docs/contracts/task-settlement-v1.md).

## Release highlights (0.72.0)

- **Shared UDS daemon** (`python -m fusion_harness.daemon`) — one socket serves
  the Gateway write half (`hello`/`pre_llm`/`post_llm`) and the Console read
  half (`usage.query`/`gates.query`/`tool_admit`/`approval.resolve`) through one
  JSON-RPC 2.0 dispatcher over one durable SQLite ledger. Exclusive socket
  ownership: a live socket is refused, only a provably dead one is unlinked.
- **Guarded tool_output_tokens** (`trace_metrics`) — token accounting reads the
  guarded copy (what the model actually saw), dedupes `(attempt_id, request_id)`
  replay, and publishes `tool_bloat_ratio` with an unknown-safe denominator
  (zero/missing = `None`, never a pass). Proven by the RFC-012 fixture
  `fixtures/rfc012/guarded-trace-multi-turn.json`.
- **Durability hardening** — atomic write + fsync (file and containing
  directory) for human gates, team inboxes, and artifact scans; netstring
  fingerprinting and corrupt-line quarantine for the falsified ledger; MAC
  snapshots deep-copied into approval requests with content hashes.
- **Robustness fixes across the audit batch** — string-aware trailing-comma
  stripping in JSON repair, out-of-range pinpointer fallback, zero
  silence-cost guard in D* horizon, timeout stdout/stderr tails in probes,
  fail-closed citation metadata validation, UTF-8 tiny-cap stall reporting,
  macOS/Linux RSS unit normalization in chaos checks.

## Install

From PyPI:

```bash
pip install fusion-harness
```

From source (development):

```bash
pip install -e ".[test]"
```

Releases are published by CI on tag push (`.github/workflows/release.yml`) via
PyPI trusted publishing.

## Usage

```python
from fusion_harness import Compactor, LLMFunnel, LifecycleBus, PermissionEngine, ToolFunnel
```

### Quickstart (issue #287)

Zero-framework, first-10-minutes agent demo — one file, stdlib + the
`openai` client, talking to fusion-gateway (`:11432`) so the routing log
tells the local-vs-cloud story:

```bash
pip install openai
export FUSION_GATEWAY_API_KEY=<key from fusion-gateway config>
python examples/quickstart_agent.py            # hybrid demo: summarize local file (local) + long doc (cloud)
python examples/quickstart_agent.py --offline  # local-only gateway, network dropped: task 1 still passes
```

The demo's single tool (read a file under `examples/demo_data/`) is
permission-checked through the harness permission engine, deny-first;
the routing decision per task is printed to stdout.

### Shared UDS daemon (always-on service)

The daemon is a single long-running process every consumer connects to —
the Console usage dashboard reads `source: offline` without it. Run it as a
service:

```bash
./start.sh start     # start (idempotent: no-op when already serving)
./start.sh status    # pid + socket path, exit 1 when stopped
./start.sh stop      # SIGTERM, clean socket unlink
./start.sh restart
./start.sh health    # JSON-RPC hello probe: prints protocol + capabilities JSON
./start.sh log [n]   # tail the daemon log
```

Supervision: `start.sh status` and `start.sh health` liveness is the daemon's
JSON-RPC `hello` method over the socket (capabilities + protocol version),
not a bare connect — a socket that accepts but cannot dispatch is reported
stopped. Supervisor (`fusion-sv`) health polling uses `./start.sh health`;
a SIGKILLed daemon is recovered by `./start.sh restart` (stale-socket
single-owner rules) with the durable ledger intact.

Defaults: socket `$FUSION_HOME/run/harness.sock` (override
`FUSION_HARNESS_SOCKET`), durable ledger `~/.fusion-harness/usage.db`
(override `FUSION_HARNESS_LEDGER`), log `~/.fusion-harness/log/harness.log`.
The wrapper uses the monorepo venv interpreter by default; set
`FUSION_HARNESS_PYTHON` to override.

Supported methods: `hello`, `post_llm`, `pre_llm`, `usage.query`,
`gates.query`, `tool_admit`, `approval.resolve`. A second daemon start on a
live socket is refused (single-owner rule); only stale sockets are unlinked.
Runs until SIGTERM/SIGINT and unlinks its socket on exit.

## Test

```bash
pytest tests/        # unit coverage per module: funnels, permissions, hooks, compactor
```

The suite is the executable form of the contract: dangerous-pattern denies,
layered rule precedence, fail-closed hook semantics, compaction levels, and the
enforcement default flip. Consumer repos' CI (agent-studio, cowork) is the
downstream detector for hidden passthrough assumptions.

## License

Same license as the fusion monorepo.

## Compaction reliability: source guard + side-constraint retention

Research adoption (arXiv 2610.20927 "Prune the Summary, Not the History" + arXiv 2608.11242 "Lost in Context Compaction"):

- **Source guard** — MLX compaction summaries are scored per line for support against the history being summarized; lines the model invented (no file paths, identifiers or quoted facts in common with history) are dropped instead of being handed to the agent as fact. 83% of failed post-compaction runs in the source study trace to executing such unsourced entries. Opt-out: `CompactionConfig.summary_source_guard=False`.
- **Side-constraint retention** — user-message imperatives ("do not deploy on Friday", "必须保留 backup/") are now kept verbatim in the retention list, not just lines containing the keyword "constraint". Compactors in the study retained only 17% of such constraints, and the loss was silent.

---

### 🔗 The Fusion Flagship Stack

| Layer | Repository | Role |
| :--- | :--- | :--- |
| **Inference Core** | [fusion-mlx](https://github.com/dahai80/fusion-mlx) | Apple Silicon UMA-native MLX inference & 9-modality server (`:11434`) |
| **Routing & Auth** | [fusion-gateway](https://github.com/dahai80/fusion-gateway) | Go API gateway with KV-prefix affinity & mDNS hybrid routing (`:11432`) |
| **Agent Runtime** | [fusion-harness](https://github.com/dahai80/fusion-harness) | Zero-dependency Python stdlib agent kernel with taint provenance |
| **Fine-Tuning** | [fusion-trainer](https://github.com/dahai80/fusion-trainer) | Local LoRA / DPO / GRPO orchestrator with UMA memory-lease isolation |
| **Benchmarks** | [fusion-bench](https://github.com/dahai80/fusion-bench) | Reproducible M1–M5 performance & PPL suite ([bench.dpdns.org](https://bench.dpdns.org)) |
| **Coding Agent** | [fusion-code](https://github.com/dahai80/fusion-code) | Local-first macOS/LAN coding agent CLI with harness security parity |
