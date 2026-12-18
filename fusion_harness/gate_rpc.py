"""gates.evaluate RPC + externalized pre_llm/tool_admit YAML policy (issue #318).

fusion-console P0-5: every console gate decision (block/warn/pass) routes
through a harness RPC — console only forwards the verdict. P1-2: pre_llm /
tool_admit intercept policy moves from hardcoded kernel values to an
external `~/.fusion-harness/policy.yaml`; console sidecar callers tune
thresholds without recompiling.

Part 1: `evaluate_gate_rpc(payload)` — dispatch to GATE_RESEARCH /
GATE_STATIC / GATE_VISUAL (#307) and return {verdict, reasons, score}
1:1 with the fusion-site dispatch verdict field.

Part 2: `HarnessPolicy` — load/validate YAML from disk (stdlib-only
mini-parser: nested maps, scalars, flat lists), missing fields fall back
to code defaults, invalid config raises with line numbers (fail visible).

Pure stdlib. No yaml package dependency.
"""

import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)

DEFAULT_POLICY_PATH = "~/.fusion-harness/policy.yaml"

DEFAULT_POLICY: Dict[str, Any] = {
    "pre_llm": {
        "max_budget_tokens": 400000,
        "max_raw_tokens": 400000,
        "block_on_cache_miss_ratio": 0.95,
    },
    "tool_admit": {
        "default": "deny",
        "allow": [],
        "require_approval": [],
    },
}


class PolicyError(Exception):
    def __init__(self, message: str, line_no: int = 0):
        self.line_no = line_no
        super().__init__(message + (" (line %d)" % line_no if line_no else ""))


class GateRpcError(Exception):
    pass


def _strip_inline_comment(value: str) -> str:
    """Drop a trailing ' #' comment from a scalar (issue #377), keeping
    '#' characters inside quoted strings intact."""
    value = value.strip()
    if value.startswith(("'", '"')):
        quote = value[0]
        end = value.find(quote, 1)
        if end != -1:
            rest = value[end + 1 :]
            if rest.strip().startswith("#"):
                return value[: end + 1]
        return value
    for i in range(len(value) - 1):
        if value[i] in (" ", "\t") and value[i + 1] == "#":
            return value[:i].rstrip()
    return value


def _parse_scalar(value: str, line_no: int) -> Any:
    value = _strip_inline_comment(value)
    if not value or value.startswith("#"):
        return ""
    if value.startswith(("'", '"')) and value.endswith(("'", '"')):
        return value[1:-1]
    if value.lower() in ("true", "yes"):
        return True
    if value.lower() in ("false", "no"):
        return False
    if value.lower() in ("null", "~", ""):
        return None
    try:
        if "." in value:
            return float(value)
        return int(value)
    except ValueError:
        return value


def load_yaml_policy(path: str) -> Dict[str, Any]:
    """Minimal YAML subset parser for the policy schema: nested maps
    (2-space indent), flat lists (- item), scalar values. Enough for the
    policy contract; anything richer raises with the line number."""
    result: Dict[str, Any] = {}
    stack: List[tuple] = [(-1, result)]
    try:
        lines = Path(path).read_text(encoding="utf-8").splitlines()
    except OSError as exc:
        raise PolicyError("cannot read policy file: %s" % exc)
    for line_no, raw in enumerate(lines, 1):
        if not raw.strip() or raw.strip().startswith("#"):
            continue
        indent = len(raw) - len(raw.lstrip())
        if indent % 2 != 0:
            raise PolicyError("indent must be a multiple of 2", line_no)
        content = raw.strip()
        depth = indent // 2
        if content.startswith("- "):
            parent = stack[-1][1]
            if not isinstance(parent, list):
                raise PolicyError("list item outside a list context", line_no)
            parent.append(_parse_scalar(content[2:], line_no))
            continue
        if ":" not in content:
            raise PolicyError("expected 'key: value' or 'key:'", line_no)
        key, _, value = content.partition(":")
        key = key.strip()
        while len(stack) > depth + 1:
            stack.pop()
        parent = stack[-1][1]
        if not isinstance(parent, dict):
            raise PolicyError("map key inside a list context", line_no)
        value = value.strip()
        if value.startswith("#"):
            value = ""
        if not value:
            value = _strip_inline_comment(value)
        if not value:
            # Peek next meaningful line to decide dict vs list.
            next_is_list = False
            for nxt in lines[line_no:]:
                if not nxt.strip() or nxt.strip().startswith("#"):
                    continue
                next_indent = len(nxt) - len(nxt.lstrip())
                if next_indent <= indent:
                    break
                next_is_list = nxt.strip().startswith("- ")
                break
            parent[key] = [] if next_is_list else {}
            stack.append((indent, parent[key]))
        else:
            parent[key] = _parse_scalar(value, line_no)
    return result


@dataclass
class HarnessPolicy:
    """Validated runtime policy — missing fields default, invalid raises."""

    pre_llm: Dict[str, Any] = field(default_factory=lambda: dict(DEFAULT_POLICY["pre_llm"]))
    tool_admit: Dict[str, Any] = field(default_factory=lambda: dict(DEFAULT_POLICY["tool_admit"]))

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "HarnessPolicy":
        if not isinstance(data, dict):
            raise PolicyError("policy root must be a map")
        for section in data:
            if section not in DEFAULT_POLICY:
                logger.warning("unknown policy section %r ignored", section)
        policy = cls()
        pre = data.get("pre_llm") or {}
        if not isinstance(pre, dict):
            raise PolicyError("pre_llm must be a map")
        for key in ("max_budget_tokens", "max_raw_tokens"):
            value = pre.get(key)
            if value is not None:
                if not isinstance(value, int) or value <= 0:
                    raise PolicyError("pre_llm.%s must be a positive integer" % key)
                policy.pre_llm[key] = value
        ratio = pre.get("block_on_cache_miss_ratio")
        if ratio is not None:
            if not isinstance(ratio, (int, float)) or not 0.0 <= float(ratio) <= 1.0:
                raise PolicyError("pre_llm.block_on_cache_miss_ratio must be in [0, 1]")
            policy.pre_llm["block_on_cache_miss_ratio"] = float(ratio)
        tools = data.get("tool_admit") or {}
        if not isinstance(tools, dict):
            raise PolicyError("tool_admit must be a map")
        default = tools.get("default")
        if default is not None:
            if default not in ("allow", "deny"):
                raise PolicyError("tool_admit.default must be allow|deny")
            policy.tool_admit["default"] = default
        for key in ("allow", "require_approval"):
            items = tools.get(key)
            if items is not None:
                if not isinstance(items, list) or not all(isinstance(i, str) for i in items):
                    raise PolicyError("tool_admit.%s must be a list of tool names" % key)
                policy.tool_admit[key] = list(items)
        return policy

    @classmethod
    def load(cls, path: str = DEFAULT_POLICY_PATH) -> "HarnessPolicy":
        expanded = str(Path(path).expanduser())
        if not Path(expanded).exists():
            logger.info("policy file %s missing; using code defaults", expanded)
            return cls()
        return cls.from_dict(load_yaml_policy(expanded))

    def pre_llm_verdict(self, budget_tokens: int, raw_tokens: int, cache_miss_ratio: float) -> str:
        """Deterministic pre_llm admission under the loaded policy."""
        if budget_tokens > self.pre_llm["max_budget_tokens"]:
            return "block"
        if raw_tokens > self.pre_llm["max_raw_tokens"]:
            return "block"
        if cache_miss_ratio > self.pre_llm["block_on_cache_miss_ratio"]:
            return "warn"
        return "pass"

    def tool_admit_verdict(self, tool_name: str) -> str:
        """Deny-first unless explicitly allowed; require_approval promotes
        to 'warn' (host must gate the call)."""
        if tool_name in self.tool_admit["require_approval"]:
            return "warn"
        if tool_name in self.tool_admit["allow"]:
            return "pass"
        return "block" if self.tool_admit["default"] == "deny" else "pass"


def evaluate_gate_rpc(payload: Dict[str, Any], config: Optional[Any] = None) -> Dict[str, Any]:
    """gates.evaluate RPC: {gate, payload} -> {verdict, reasons, score}.

    Verdict mapping: all hard assertions pass -> pass; score below floor
    only (no blocking assertions) -> warn; any blocking assertion failed
    -> block. Reasons are the failed assertion ids + messages."""
    from fusion_harness.gates import research_gate, static_gate, visual_gate

    if not isinstance(payload, dict):
        raise GateRpcError("payload must be a map")
    gate = payload.get("gate")
    body = payload.get("payload") or {}
    if not isinstance(body, dict) and gate != "GATE_VISUAL":
        raise GateRpcError("gate payload must be a map")
    try:
        if gate == "GATE_RESEARCH":
            result = research_gate(config=config, **body)
            reasons = [
                "%s: %s" % (a.assertion_id, a.message) for a in result.assertions if not a.passed
            ]
            return {
                "verdict": "pass" if result.passed else ("warn" if not reasons else "block"),
                "reasons": reasons,
                "score": result.score,
            }
        if gate == "GATE_STATIC":
            result = static_gate(config=config, **body)
            blocking = [
                a
                for a in result.assertions
                if not a.passed and a.assertion_id == "A_STAT_ZERO_ERRORS"
            ]
            reasons = [
                "%s: %s" % (a.assertion_id, a.message) for a in result.assertions if not a.passed
            ]
            verdict = "pass" if result.passed else ("block" if blocking else "warn")
            return {"verdict": verdict, "reasons": reasons, "score": result.score}
        if gate == "GATE_VISUAL":
            pages = body.get("pages") if isinstance(body, dict) else body
            result = visual_gate(pages, config)
            blocking = [
                a
                for a in result.assertions
                if not a.passed and a.assertion_id == "A_VIS_TELEMETRY_VETO"
            ]
            reasons = [
                "%s: %s" % (a.assertion_id, a.message) for a in result.assertions if not a.passed
            ]
            verdict = "pass" if result.passed else ("block" if blocking else "warn")
            return {"verdict": verdict, "reasons": reasons, "score": result.score}
    except Exception as exc:
        raise GateRpcError("gate evaluation failed: %s" % exc)
    raise GateRpcError("unknown gate %r; expected GATE_RESEARCH|GATE_STATIC|GATE_VISUAL" % gate)
