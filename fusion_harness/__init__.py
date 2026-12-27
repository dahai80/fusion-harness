"""fusion-harness — canonical agent harness kernel (funnels/hooks/permissions/compactor).

Extracted from fusion-agent-studio N0 kernel (#357). Pure stdlib, no deps.
Consumers: fusion-agent-studio (shim import), fusion-cowork, fusion-code.
"""

from typing import Any

from fusion_harness.artifact_scan import (
    ArtifactQuarantine,
    ScanReport,
    scan_artifact,
    stamp_untrusted,
)
from fusion_harness.evolution_memory import (
    VERDICTS,
    EvolutionMemory,
    EvolutionMemoryError,
    EvolutionRecord,
)
from fusion_harness.prompt_evolution import (
    evolve_prompt,
    oracle_score,
)
from fusion_harness.scoring import stub_score
from fusion_harness.selection import (
    HoldoutSplit,
    compare,
    compare_paired,
)
from fusion_harness.cancellation import (
    CancelToken,
    CancellationRegistry,
    TurnStateError,
)
from fusion_harness.skill_retrieval import (
    SkillRetrievalError,
    SkillRetriever,
    injection_audit_entry,
    used_skills_entry,
)
from fusion_harness.skill_coverage import (
    COVERAGE_LABELS,
    CoverageLedger,
    SkillCoverageError,
    analyze_run,
    analyze_tap_jsonl,
    label_instruction,
)
from fusion_harness.experience import (
    NOTEBOOK_MULTIPLIER,
    GuardVerdict,
    LoopGuard,
    PruneProposal,
    SpiralState,
    ToolPruner,
    is_notebook_tool,
)
from fusion_harness.member_comms import (
    FinishSubscriptionStore,
    archive_cascade,
    detach_member,
    envelope_for,
    extract_envelopes,
    sanitize_human_prompt,
    wrap_envelope,
)
from fusion_harness.permission_request import (
    ACTION_INTENTS,
    REQUEST_KINDS,
    PermissionRequest,
    PermissionRequestError,
    PermissionResponse,
    RequestAction,
    ResolvedRequest,
    resolve_request,
)
from fusion_harness.checkpoint import (
    CheckpointState,
    CheckpointStore,
)
from fusion_harness.llm_replay import (
    LLMReplayCache,
    llm_replay_key,
    with_replay,
)
from fusion_harness.tool_replay import (
    ToolReplayCache,
    classify_tool,
    tool_replay_key,
    with_tool_replay,
)
from fusion_harness.terminal_rows import (
    TERMINAL_EVENTS,
    TerminalRowTracker,
    wire_terminal_invariant,
)
from fusion_harness.provider_adapter import (
    EVENT_VARIANTS,
    TOOL_KINDS,
    AdapterEventError,
    AgentCapabilityFlags,
    AgentClient,
    AgentSession,
    AgentStreamEvent,
    ToolCallDetail,
    normalize_tool_kind,
)
from fusion_harness.destructive_gate import ApprovalGate
from fusion_harness.cas_gate import (
    GATE_APPROVED,
    GATE_PENDING,
    GATE_REJECTED,
    GATE_TYPE_HUMAN_APPROVAL,
    GateAuthority,
    GateAuthorityError,
    GateRecord,
    STOP_REASON_BUDGET,
    STOP_REASON_CANCEL,
    STOP_REASON_NATURAL,
    emit_stop_evidence,
)
from fusion_harness.untrusted import INJECTION_PATTERNS, scan_untrusted
from fusion_harness.compactor import (
    CompactionConfig,
    Compactor,
)
from fusion_harness.tokens import (
    CJKAwareHeuristicTokenCounter,
    HeuristicTokenCounter,
    TokenCounter,
    count_messages,
)
from fusion_harness.funnels import (
    CacheTelemetry,
    LifecycleBus,
    LLMFunnel,
    ToolFunnel,
)

from fusion_harness.orchestrator import (
    BackgroundPool,
    ParallelTeam,
)
from fusion_harness.artifact_channel import (
    ArtifactStore,
    SummaryInjector,
    WorkerDelivery,
)
from fusion_harness.cache_discipline import (
    CompactionPlacementTracker,
    compaction_placement_report,
    estimate_context_tokens,
    mask_tools,
)
from fusion_harness.playbook import (
    Playbook,
    PlaybookOp,
)
from fusion_harness.spawn_protocol import (
    FANOUT_COMPLEX_MAX,
    FANOUT_HARD_MAX,
    FANOUT_SIMPLE_MAX,
    MODEL_TIERS,
    MULTI_AGENT_TOKEN_MULTIPLIER,
    TOKEN_MULTIPLIER_WARNING,
    FanoutCapError,
    FanoutDecision,
    SpawnBrief,
    SpawnBriefError,
    brief_from_event,
    enforce_fanout,
    fanout_warnings,
    validate_brief,
)
from fusion_harness.team import (
    VALID_MODEL_TIERS,
    TeamDefError,
    TeamDefinition,
    TeamMember,
)
from fusion_harness.pareto_frontier import ParetoPoint, pareto_front, select_profile
from fusion_harness.profile_policy import (
    HARNESS_PROFILES,
    HarnessProfile,
    UnknownProfileError,
    get_profile,
    recommend_profile,
)
from fusion_harness.tier_policy import TIER_POLICY, recommend_tier
from fusion_harness.scoped_permissions import (
    ScopedPermission,
    ScopedPermissionEngine,
    ScopedPermissionError,
)
from fusion_harness.scope_statement import (
    ScopeStatement,
    decision_record,
    derive_scope,
)
from fusion_harness.differential import (
    ReplayCase,
    ReplaySurface,
    mutate_case,
    run_differential,
    run_mutation_suite,
)
from fusion_harness.resource_lifetime import (
    LIFETIME_CLASSES,
    LifetimeError,
    OwnershipDecision,
    ResourceRegistry,
)
from fusion_harness.termination_guard import (
    TerminationGuard,
    StopDecisionRecord,
)
from fusion_harness.work_context import (
    ContextualBudget,
    WorkContext,
    WorkContextError,
    bind as bind_work_context,
    context_fields as work_context_fields,
    fan_out as fan_out_work_context,
    retry_context as retry_work_context,
)
from fusion_harness.budget_settlement import (
    BalanceExceeded,
    TaskBudgetLedger,
    TurnWasteTracker,
    propose_policy_transition,
    project_to_settlements,
)
from fusion_harness.enforcement import (
    EnforcementEngine,
    EnforcementState,
    GuardedToolOutput,
    guard_tool_output,
    guard_tool_output_with_spill,
    hard_evict_at_90,
)
from fusion_harness.efficiency_contract import (
    BudgetLimits,
    ContractError,
    SettlementLedger,
    compute_usage_metrics,
    load_fixture as load_efficiency_fixture,
    migrate_budget_name,
)
from fusion_harness.dag_node import (
    BaseNode,
    NodeRegistry,
    NodeRegistryError,
)
from fusion_harness.checkpoint_binding import bind_node_state
from fusion_harness.artifact_channel import ArtifactTools
from fusion_harness.trajectory import (
    TrajectoryRecord,
    TrajectorySchemaError,
    TrajectoryWriter,
    normalize_record,
)
from fusion_harness.compaction_archive import (
    cite_link,
    extract_links,
)
from fusion_harness.failure_attribution import FailureAnalyzer
from fusion_harness.human_gate import (
    AWAITING_HUMAN_MARKER,
    HumanGate,
)
from fusion_harness.json_repair import (
    JSONRepairError,
    parse_repair,
)
from fusion_harness.team_runtime import (
    MSG_TYPES,
    REVIEW_STATES,
    TeamMessage,
    TeamMessageError,
    TeamRuntime,
    TeamTask,
)
from fusion_harness.sandbox import (
    ExecutionTier,
    SandboxExecRunner,
    SandboxPolicy,
    SandboxRunner,
)
from fusion_harness.executor_backend import (
    ExecutorBackendUnavailable,
    FusionExecutorBackend,
    select_sandbox_runner,
)
from fusion_harness.skills import (
    Skill,
    SkillError,
    SkillRegistry,
    parse_skill,
)
from fusion_harness.subagent import (
    SubagentRunner,
    SubagentSpec,
)
from fusion_harness.pipeline import ToolPipeline
from fusion_harness.hooks import (
    HookConfig,
    HookEngine,
    HookResult,
)
from fusion_harness.permissions import (
    ConfirmationPolicy,
    PermissionDecision,
    PermissionEngine,
    PermissionMode,
    PermissionRule,
    score_tool_risk,
)
from fusion_harness.stream_guard import LoopDetector
from fusion_harness.team_topology import (
    TopologyError,
    TopologySelector,
)
from fusion_harness.session_log import SessionEventLog
from fusion_harness.horizon import (
    StageStats,
    estimate_params,
    intervention_load,
    min_decorrelation,
    optimal_gate_level,
    optimal_replica_bundle,
    optimal_replicas,
    predicted_silent,
    safe_horizon,
    summarize,
    wilson_ci,
)
from fusion_harness.inbox import EventInbox, InboxEvent
from fusion_harness.timers import Timer, TimerStore
from fusion_harness.dispatch import DispatchReport, Dispatcher
from fusion_harness.principles import Principle, PrincipleLibrary
from fusion_harness.hpo import FailingCaseLibrary, ReSearchGate
from fusion_harness.report_gate import FAILURE_LEXEMES, GateVerdict, verify_report
from fusion_harness.outbox import (
    OUTCOME_FAILED,
    OUTCOME_OK,
    OUTCOME_UNKNOWN,
    SETTLE_OUTCOMES,
    OutboxStore,
    execute_effect_guarded,
)
from fusion_harness.policies import (
    ReceiptCache,
    RetryPolicy,
    idempotency_key,
)
from fusion_harness.trace_emitter import TraceEmitter
from fusion_harness.probe import (
    GateResult,
    HarnessSession,
    ProbeError,
)
from fusion_harness.post_llm_push import (
    PostLlmDispatcher,
    PostLlmEvent,
    PostLlmPushError,
    build_post_llm_event,
)
from fusion_harness.gate_rpc import (
    GateRpcError,
    HarnessPolicy,
    PolicyError,
    evaluate_gate_rpc,
    load_yaml_policy,
)
from fusion_harness.judge_calibration import (
    CalibrationError,
    CalibrationReport,
    calibrate,
    spearman_rho,
)
from fusion_harness.citation_check import (
    CitationCheckError,
    CitationRecord,
    PoolVerificationReport,
    VerificationResult,
    verify_citation,
    verify_citation_pool,
)
from fusion_harness.gates import (
    AssertionRecord,
    DeckHarnessGateResult,
    GateInputError,
    GatePolicyConfig,
    deck_harness_gate,
    research_gate,
    static_gate,
    visual_gate,
)
from fusion_harness.telemetry_schema import (
    DeckRunTelemetry,
    GateScoreSnapshot,
    SanitizedRuntimeProfile,
    TelemetrySchemaError,
    sanitize_degradation_flags,
    sanitize_diagnostic_counts,
    sanitize_job_id,
)
from fusion_harness.telemetry_signer import (
    SignatureError,
    canonical_body,
    sign_request,
    verify_request,
)
from fusion_harness.telemetry_spool import TelemetrySpool
from fusion_harness.telemetry_client import (
    BenchTelemetryClient,
    DeckRunTelemetryCollector,
)
from fusion_harness.routing_headers import (
    BudgetWarnReaction,
    RoutingContractError,
    TierRoutingState,
    build_headers,
    observe_receipt,
    react_to_budget_warn,
)
from fusion_harness.chaos import (
    BoundedAdmissionGate,
    ChaosConfig,
    ChaosError,
    ChaosOrchestrator,
    FaultAction,
    InvariantChecker,
    ProcessFaultInjector,
    ScriptedFaultInjector,
    SoakReport,
    submit_with_backoff,
)
from fusion_harness.service import (
    HarnessService,
    default_socket_path,
    start_unix_server,
)

KERNEL_VERSION = "0.33.0"


def load_contract(name: str) -> dict[str, Any]:
    from fusion_harness.contracts import load_contract as load

    return load(name)


__all__ = [
    "HARNESS_PROFILES",
    "HarnessProfile",
    "UnknownProfileError",
    "get_profile",
    "recommend_profile",
    "ParetoPoint",
    "pareto_front",
    "select_profile",
    "KERNEL_VERSION",
    "load_contract",
    "TraceEmitter",
    "GateResult",
    "HarnessSession",
    "ProbeError",
    "PostLlmDispatcher",
    "PostLlmEvent",
    "PostLlmPushError",
    "build_post_llm_event",
    "GateRpcError",
    "HarnessPolicy",
    "PolicyError",
    "evaluate_gate_rpc",
    "load_yaml_policy",
    "CalibrationError",
    "CalibrationReport",
    "calibrate",
    "spearman_rho",
    "CitationCheckError",
    "CitationRecord",
    "PoolVerificationReport",
    "VerificationResult",
    "verify_citation",
    "verify_citation_pool",
    "AssertionRecord",
    "BenchTelemetryClient",
    "DeckHarnessGateResult",
    "DeckRunTelemetry",
    "DeckRunTelemetryCollector",
    "GateInputError",
    "GatePolicyConfig",
    "GateScoreSnapshot",
    "SanitizedRuntimeProfile",
    "SignatureError",
    "TelemetrySchemaError",
    "TelemetrySpool",
    "canonical_body",
    "deck_harness_gate",
    "research_gate",
    "sanitize_degradation_flags",
    "sanitize_diagnostic_counts",
    "sanitize_job_id",
    "sign_request",
    "static_gate",
    "verify_request",
    "visual_gate",
    "BudgetWarnReaction",
    "RoutingContractError",
    "TierRoutingState",
    "build_headers",
    "observe_receipt",
    "react_to_budget_warn",
    "TERMINAL_EVENTS",
    "TerminalRowTracker",
    "wire_terminal_invariant",
    "CancelToken",
    "CancellationRegistry",
    "TurnStateError",
    "ACTION_INTENTS",
    "REQUEST_KINDS",
    "PermissionRequest",
    "PermissionRequestError",
    "PermissionResponse",
    "RequestAction",
    "ResolvedRequest",
    "resolve_request",
    "SkillRetrievalError",
    "SkillRetriever",
    "COVERAGE_LABELS",
    "CoverageLedger",
    "SkillCoverageError",
    "analyze_run",
    "analyze_tap_jsonl",
    "injection_audit_entry",
    "label_instruction",
    "used_skills_entry",
    "NOTEBOOK_MULTIPLIER",
    "GuardVerdict",
    "LoopGuard",
    "PruneProposal",
    "SpiralState",
    "ToolPruner",
    "is_notebook_tool",
    "FinishSubscriptionStore",
    "archive_cascade",
    "detach_member",
    "envelope_for",
    "extract_envelopes",
    "sanitize_human_prompt",
    "wrap_envelope",
    "EVENT_VARIANTS",
    "TOOL_KINDS",
    "AdapterEventError",
    "AgentCapabilityFlags",
    "AgentClient",
    "AgentSession",
    "AgentStreamEvent",
    "ToolCallDetail",
    "normalize_tool_kind",
    "CompactionConfig",
    "Compactor",
    "ArtifactQuarantine",
    "ScanReport",
    "CheckpointState",
    "ApprovalGate",
    "GateAuthority",
    "GateAuthorityError",
    "GateRecord",
    "GATE_APPROVED",
    "GATE_PENDING",
    "GATE_REJECTED",
    "GATE_TYPE_HUMAN_APPROVAL",
    "STOP_REASON_BUDGET",
    "STOP_REASON_CANCEL",
    "STOP_REASON_NATURAL",
    "emit_stop_evidence",
    "INJECTION_PATTERNS",
    "scan_untrusted",
    "CheckpointStore",
    "LLMReplayCache",
    "llm_replay_key",
    "with_replay",
    "ToolReplayCache",
    "tool_replay_key",
    "classify_tool",
    "with_tool_replay",
    "CacheTelemetry",
    "ConfirmationPolicy",
    "CJKAwareHeuristicTokenCounter",
    "Skill",
    "SkillError",
    "SkillRegistry",
    "SubagentRunner",
    "BackgroundPool",
    "ParallelTeam",
    "SubagentSpec",
    "parse_skill",
    "HeuristicTokenCounter",
    "TokenCounter",
    "count_messages",
    "FailureAnalyzer",
    "HookConfig",
    "HookEngine",
    "HookResult",
    "LLMFunnel",
    "ExecutionTier",
    "SandboxPolicy",
    "FusionExecutorBackend",
    "ExecutorBackendUnavailable",
    "select_sandbox_runner",
    "SpawnBrief",
    "SpawnBriefError",
    "FanoutCapError",
    "FanoutDecision",
    "enforce_fanout",
    "validate_brief",
    "brief_from_event",
    "fanout_warnings",
    "FANOUT_SIMPLE_MAX",
    "FANOUT_COMPLEX_MAX",
    "FANOUT_HARD_MAX",
    "MULTI_AGENT_TOKEN_MULTIPLIER",
    "TOKEN_MULTIPLIER_WARNING",
    "MODEL_TIERS",
    "ArtifactStore",
    "SummaryInjector",
    "WorkerDelivery",
    "Playbook",
    "PlaybookOp",
    "mask_tools",
    "CompactionPlacementTracker",
    "compaction_placement_report",
    "estimate_context_tokens",
    "TeamMember",
    "TeamDefinition",
    "TeamDefError",
    "VALID_MODEL_TIERS",
    "TIER_POLICY",
    "recommend_tier",
    "TeamRuntime",
    "TeamTask",
    "TeamMessage",
    "TeamMessageError",
    "REVIEW_STATES",
    "MSG_TYPES",
    "BaseNode",
    "NodeRegistry",
    "NodeRegistryError",
    "bind_node_state",
    "ArtifactTools",
    "TrajectoryRecord",
    "TrajectorySchemaError",
    "TrajectoryWriter",
    "normalize_record",
    "AWAITING_HUMAN_MARKER",
    "HumanGate",
    "ScopedPermission",
    "ScopedPermissionEngine",
    "ScopedPermissionError",
    "ScopeStatement",
    "derive_scope",
    "decision_record",
    "ReplayCase",
    "ReplaySurface",
    "mutate_case",
    "run_differential",
    "run_mutation_suite",
    "LIFETIME_CLASSES",
    "LifetimeError",
    "OwnershipDecision",
    "ResourceRegistry",
    "TerminationGuard",
    "StopDecisionRecord",
    "ContextualBudget",
    "WorkContext",
    "WorkContextError",
    "bind_work_context",
    "work_context_fields",
    "BudgetLimits",
    "ContractError",
    "SettlementLedger",
    "compute_usage_metrics",
    "load_efficiency_fixture",
    "migrate_budget_name",
    "EnforcementEngine",
    "EnforcementState",
    "GuardedToolOutput",
    "guard_tool_output",
    "guard_tool_output_with_spill",
    "hard_evict_at_90",
    "BalanceExceeded",
    "TaskBudgetLedger",
    "TurnWasteTracker",
    "propose_policy_transition",
    "project_to_settlements",
    "fan_out_work_context",
    "retry_work_context",
    "SandboxRunner",
    "SandboxExecRunner",
    "LifecycleBus",
    "LoopDetector",
    "TopologyError",
    "TopologySelector",
    "EventInbox",
    "InboxEvent",
    "Timer",
    "TimerStore",
    "DispatchReport",
    "Dispatcher",
    "Principle",
    "PrincipleLibrary",
    "FailingCaseLibrary",
    "ReSearchGate",
    "OUTCOME_FAILED",
    "OUTCOME_OK",
    "OUTCOME_UNKNOWN",
    "SETTLE_OUTCOMES",
    "OutboxStore",
    "execute_effect_guarded",
    "PermissionDecision",
    "PermissionEngine",
    "PermissionMode",
    "PermissionRule",
    "ReceiptCache",
    "RetryPolicy",
    "SessionEventLog",
    "ToolFunnel",
    "ToolPipeline",
    "idempotency_key",
    "score_tool_risk",
    "JSONRepairError",
    "parse_repair",
    "scan_artifact",
    "stamp_untrusted",
    "cite_link",
    "extract_links",
    "VERDICTS",
    "EvolutionMemory",
    "EvolutionMemoryError",
    "EvolutionRecord",
    "HoldoutSplit",
    "stub_score",
    "compare",
    "compare_paired",
    "evolve_prompt",
    "oracle_score",
    "StageStats",
    "estimate_params",
    "predicted_silent",
    "safe_horizon",
    "intervention_load",
    "optimal_gate_level",
    "optimal_replicas",
    "min_decorrelation",
    "optimal_replica_bundle",
    "summarize",
    "wilson_ci",
    "FAILURE_LEXEMES",
    "GateVerdict",
    "verify_report",
    "BoundedAdmissionGate",
    "ChaosConfig",
    "ChaosError",
    "ChaosOrchestrator",
    "FaultAction",
    "InvariantChecker",
    "ProcessFaultInjector",
    "ScriptedFaultInjector",
    "SoakReport",
    "submit_with_backoff",
    "HarnessService",
    "default_socket_path",
    "start_unix_server",
]
