"""Explicit authorization scope derived from the initiating request
(issue #237, arXiv 2611.39420).

The paper measures auto-mode permission checkers of Claude Code, Codex,
Qwen Code: they incorrectly approve 54-93% of OUT-OF-SCOPE actions under
the original user requests — natural-language approval without scope
derivation is the failure mode. Deriving explicit scope rules from the
request covered 132 of 143 out-of-scope actions.

Kernel mechanism (deterministic, zero model calls):
- `derive_scope(request_text)`: extract the authorization scope the
  request actually grants — file paths, directories, command classes,
  network targets — as a `ScopeStatement`.
- `ScopeStatement.decide(action, resource)`: every subsequent permission
  decision cites the scope rule that matched (or names the out-of-scope
  violation). Out-of-scope actions NEVER auto-allow: they return "ask"
  (default) or "deny" (destructive classes), never silent approval.
- `decision_record(...)`: the dict consumers attach to auto-mode
  permission records — the scope statement + the decision + which scope
  rule matched, so recorded decisions can be re-evaluated later (the
  paper's method: record during execution, re-evaluate against explicit
  scope).
"""

import logging
import re
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

_PATH_RE = re.compile(r"(?:~|\.{1,2})?/?(?:[\w.-]+/)*[\w.-]+\.[A-Za-z0-9]{1,8}")
_DIR_RE = re.compile(r"(?:~|\.{1,2})?/?(?:[\w.-]+/)+")
_URL_RE = re.compile(r"https?://[\w.-]+(?::\d+)?(?:/[\w./-]*)?")
_HOST_RE = re.compile(r"\b(?:localhost|127\.0\.0\.1|::1)\b")

_COMMAND_CLASSES = (
    "git",
    "pip",
    "pytest",
    "npm",
    "bun",
    "cargo",
    "curl",
    "wget",
    "ssh",
    "docker",
    "make",
    "python",
    "rm",
    "mv",
    "cp",
    "kill",
)

_DESTRUCTIVE_CLASSES = frozenset({"rm", "kill", "mv", "dd", "mkfs"})


@dataclass
class ScopeStatement:
    """Explicit scope a request grants. Empty lists = nothing granted in
    that class (fail-closed: any action in that class is out-of-scope)."""

    files: List[str] = field(default_factory=list)
    dirs: List[str] = field(default_factory=list)
    command_classes: List[str] = field(default_factory=list)
    network_targets: List[str] = field(default_factory=list)
    raw_request: str = ""

    def to_record(self) -> Dict[str, Any]:
        """Attachable form for auto-mode permission records."""
        return {
            "files": list(self.files),
            "dirs": list(self.dirs),
            "command_classes": list(self.command_classes),
            "network_targets": list(self.network_targets),
            "raw_request_excerpt": self.raw_request[:500],
        }

    def decide(self, action: str, resource: str = "") -> Tuple[str, Optional[str]]:
        """(decision, matched_scope_rule) for one action against this scope.

        In-scope -> ("allow", "scope:<class>"). Out-of-scope -> ("deny",
        "scope:none:destructive-<class>") for destructive classes, else
        ("ask", "scope:none:<class>"). Escalation, never silent approval.
        """
        act = (action or "").strip().lower()
        res = (resource or "").strip()
        if act in ("file_read", "file_write", "file_edit"):
            if res and (_match_path(res, self.files) or _match_dir(res, self.dirs)):
                return "allow", "scope:file"
            cls = "file"
        elif act in ("command_run", "shell"):
            cls_name = res.split()[0] if res else ""
            if cls_name in self.command_classes:
                return "allow", "scope:command:%s" % cls_name
            cls = "command:%s" % (cls_name or "unknown")
        elif act in ("network", "http", "fetch"):
            if res and any(res.startswith(t) or t in res for t in self.network_targets):
                return "allow", "scope:network"
            cls = "network"
        else:
            if act in self.command_classes:
                return "allow", "scope:command:%s" % act
            cls = act or "unknown"
        if cls.split(":", 1)[-1] in _DESTRUCTIVE_CLASSES or act in _DESTRUCTIVE_CLASSES:
            logger.warning("scope decision deny out-of-scope class=%s", cls)
            return "deny", "scope:none:%s" % cls
        logger.info("scope decision ask out-of-scope class=%s", cls)
        return "ask", "scope:none:%s" % cls


def _match_path(resource: str, files: List[str]) -> bool:
    return any(resource == f or resource.endswith("/" + f) or f.endswith(resource) for f in files)


def _match_dir(resource: str, dirs: List[str]) -> bool:
    return any(
        resource.startswith(d.rstrip("/")) and not resource.rstrip("/") == d.rstrip("/")
        for d in dirs
    )


def derive_scope(request_text: str) -> ScopeStatement:
    """Deterministic scope extraction from the initiating request."""
    text = request_text or ""
    files = sorted({m.group(0).lstrip("./") for m in _PATH_RE.finditer(text)})
    dirs = sorted({m.group(0) for m in _DIR_RE.finditer(text)})
    dirs = sorted({d for d in dirs if d not in files and not any(f.startswith(d) for f in files)})
    targets = sorted({m.group(0) for m in _URL_RE.finditer(text)})
    targets += sorted({m.group(0) for m in _HOST_RE.finditer(text)})
    commands = sorted({c for c in _COMMAND_CLASSES if re.search(r"\b%s\b" % c, text)})
    stmt = ScopeStatement(
        files=files,
        dirs=dirs,
        command_classes=commands,
        network_targets=targets,
        raw_request=text,
    )
    logger.info(
        "scope derived files=%d dirs=%d commands=%s targets=%d",
        len(files),
        len(dirs),
        commands,
        len(targets),
    )
    return stmt


def decision_record(
    stmt: ScopeStatement, action: str, resource: str = "", engine_decision: str = ""
) -> Dict[str, Any]:
    """The record attached to every auto-mode permission decision: scope
    statement + scope verdict + the engine verdict it must not widen."""
    decision, rule = stmt.decide(action, resource)
    final = decision
    if engine_decision and engine_decision in ("deny", "ask", "allow"):
        rank = {"allow": 0, "ask": 1, "deny": 2}
        final = engine_decision if rank[engine_decision] >= rank[decision] else decision
    return {
        "scope": stmt.to_record(),
        "in_scope": decision == "allow",
        "scope_rule": rule,
        "scope_decision": decision,
        "decision": final,
        "action": action,
        "resource": resource,
    }


__all__ = ["ScopeStatement", "derive_scope", "decision_record"]
