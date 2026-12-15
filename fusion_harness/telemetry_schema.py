"""Deck-run telemetry schema (issue #307, intelligent-office spec §telemetry).

Whitelisted projection: no raw sensitive content ever leaves the process.
`sanitize_job_id` is an irreversible sha256 prefix; degradation flags are
stripped of `:slide_id` suffixes; diagnostic codes must match the
^[EW]_[A-Z0-9_]{2,40}$ allowlist. `SanitizedRuntimeProfile` uses
extra=forbid semantics — unknown keys are dropped loudly, so a future
field cannot leak by accident.

Pure stdlib.
"""

import hashlib
import json
import logging
import re
from dataclasses import asdict, dataclass, field
from typing import Any, Dict, List

logger = logging.getLogger(__name__)

SCHEMA_VERSION = "1.0"
JOB_ID_SALT = "fusion-telemetry-v1:"

KNOWN_DEGRADATION_PREFIXES = (
    "DEGRADED_PARTIAL_RESEARCH",
    "L1_DOWNGRADE",
    "L2_RENDER_POOL_BYPASSED",
    "L2_PATCH_RERENDER_SKIPPED",
    "L2_VLM_UNAVAILABLE_BYPASSED",
    "L3_GLOBAL_BUDGET_EXHAUSTED",
    "L3_STATIC_RETRY_EXHAUSTED_ROLLBACK",
    "L3_MARGINAL_GAIN_STOP",
    "L3_VISUAL_RETRY_EXHAUSTED",
    "L3_ALL_DIRTY_SLIDES_OSCILLATING",
    "L3_REVISION_CONFLICT_ABORT",
    "L3_ROLLED_BACK_TO_HWM",
    "L4_COMPILE_SERVICE_FAILURE",
    "L4_NO_VALID_ARTIFACT",
)

DIAGNOSTIC_CODE_RE = re.compile(r"^[EW]_[A-Z0-9_]{2,40}$")

PROFILE_ALLOWED_KEYS = (
    "route_mode",
    "page_count",
    "slide_generator",
    "model_tier",
    "os_family",
)


class TelemetrySchemaError(Exception):
    pass


def sanitize_job_id(job_id: str) -> str:
    """Irreversible 16-hex-char projection of the raw job id."""
    if not job_id:
        raise TelemetrySchemaError("job_id is required")
    return hashlib.sha256((JOB_ID_SALT + job_id).encode("utf-8")).hexdigest()[:16]


def sanitize_degradation_flags(flags: List[str]) -> List[str]:
    """Whitelist known degradation codes; strip `:slide_id` suffixes so a
    raw slide identifier never leaves the process."""
    out: List[str] = []
    for flag in flags or []:
        code = str(flag).split(":", 1)[0].strip()
        if code in KNOWN_DEGRADATION_PREFIXES and code not in out:
            out.append(code)
        elif code not in KNOWN_DEGRADATION_PREFIXES:
            logger.warning("dropped unknown degradation flag %r", flag)
    return out


def sanitize_diagnostic_counts(counts: Dict[str, int]) -> Dict[str, int]:
    """Keep only diagnostic-code-shaped keys (^E/W_...); drop raw messages."""
    out: Dict[str, int] = {}
    for code, count in (counts or {}).items():
        if DIAGNOSTIC_CODE_RE.match(str(code)):
            out[str(code)] = int(count)
        else:
            logger.warning("dropped non-conforming diagnostic key %r", code)
    return out


@dataclass
class SanitizedRuntimeProfile:
    """extra=forbid by construction: only whitelisted keys survive
    `from_environment`; hostname/username/intranet IP/disk paths never
    enter this object."""

    route_mode: str = ""
    page_count: int = 0
    slide_generator: str = ""
    model_tier: str = ""
    os_family: str = ""

    @classmethod
    def from_environment(cls, env: Dict[str, Any]) -> "SanitizedRuntimeProfile":
        dropped = [k for k in env if k not in PROFILE_ALLOWED_KEYS]
        if dropped:
            logger.warning("profile projection dropped non-whitelisted keys: %s", sorted(dropped))
        return cls(**{k: env[k] for k in PROFILE_ALLOWED_KEYS if k in env})

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class GateScoreSnapshot:
    research_score: float = 0.0
    static_score: float = 0.0
    visual_score: float = 0.0
    composite_score: float = 0.0


@dataclass
class DeckRunTelemetry:
    """v1.0 wire event. Build ONLY via DeckRunTelemetryCollector.finalize()
    or with every sanitized field supplied by hand."""

    event_id: str
    job_id_hash: str
    route_mode: str
    outcome: str
    schema_version: str = SCHEMA_VERSION
    stage_durations_ms: Dict[str, float] = field(default_factory=dict)
    total_patch_calls: int = 0
    first_pass_research: bool = False
    first_pass_static: bool = False
    first_pass_visual: bool = False
    first_pass_overall: bool = False
    hwm_rolled_back: bool = False
    delivered_revision: str = ""
    final_revision: str = ""
    tokens_per_slide: float = 0.0
    degradation_flags: List[str] = field(default_factory=list)
    diagnostic_counts: Dict[str, int] = field(default_factory=dict)
    gate_scores: Dict[str, float] = field(default_factory=dict)
    profile: Dict[str, Any] = field(default_factory=dict)

    def to_json(self) -> bytes:
        return json.dumps(asdict(self), sort_keys=True, separators=(",", ":")).encode("utf-8")


def validate_event(event: DeckRunTelemetry) -> None:
    if event.schema_version != SCHEMA_VERSION:
        raise TelemetrySchemaError("unsupported schema version %r" % event.schema_version)
    if len(event.job_id_hash) != 16:
        raise TelemetrySchemaError("job_id_hash must be a 16-char sanitized projection")
    for flag in event.degradation_flags:
        if flag not in KNOWN_DEGRADATION_PREFIXES:
            raise TelemetrySchemaError("non-whitelisted degradation flag %r" % flag)
    for key in event.diagnostic_counts:
        if not DIAGNOSTIC_CODE_RE.match(key):
            raise TelemetrySchemaError("non-conforming diagnostic key %r" % key)
