#!/usr/bin/env python3
"""Architecture fitness function CI (issue #326, office v1.4-final ch.11).

Hard-block cross-layer imports across the office stack. Single control
plane: agent-studio is stateless cognitive operator, office MCP calls
originate ONLY from cowork orchestrator, fusion-site is GUI/BFF shell.

Rules:
- fusion-site: no harness gate logic (GATE_STATIC/VISUAL/RESEARCH) import
  or reimplementation; no Editor-like layout selection.
- agent-studio: no direct fusion-office MCP tool calls (must route via
  cowork orchestrator).
- fusion-cowork: only orchestrator.py may call office MCP; researcher/
  editor/visual_qa operators stay stateless.
- Dependency direction: no reverse imports (harness <- site, etc.).

Pure stdlib: scans Python/TS source via regex, no AST dependency.
"""

import logging
import re
import sys
from pathlib import Path
from typing import Dict, List, Tuple

logger = logging.getLogger(__name__)

REPO_RULES: Dict[str, List[Tuple[str, str]]] = {
    "fusion-site": [
        (
            r"\bfrom\s+fusion_harness\.gates\b",
            "fusion-site must not import harness gate logic (GATE_STATIC/VISUAL/RESEARCH live in harness only)",
        ),
        (
            r"\bGATE_STATIC\b|\bGATE_VISUAL\b|\bGATE_RESEARCH\b",
            "fusion-site must not reference gate constants — verdicts come from gates.evaluate RPC (#318)",
        ),
        (
            r"\bdraftToDeckAst\b|\bselectLayout\b",
            "fusion-site must not implement Editor-like layout selection (agent-studio owns Editor)",
        ),
    ],
    "fusion-agent-studio": [
        (
            r"\boffice\.mcp\.|office_mcp_client|call_tool\(['\"]office\.",
            "agent-studio must not call fusion-office MCP directly — route via cowork orchestrator",
        ),
    ],
    "fusion-cowork": [
        (
            r"\bstate\s*=\s*\{",
            "cowork operators (researcher/editor/visual_qa) must be stateless — no module-level mutable state",
        ),
    ],
    "fusion-harness": [
        (
            r"\bimport\s+fusion_site\b|\bfrom\s+fusion_site\b",
            "harness must not import fusion-site (reverse dependency)",
        ),
        (
            r"\bimport\s+fusion_office\b|\bfrom\s+fusion_office\b",
            "harness must not import fusion-office (reverse dependency)",
        ),
    ],
}

COWORK_MCP_ALLOW_FILE = "orchestrator.py"
SOURCE_EXTS = (".py", ".ts", ".tsx", ".js")
SKIP_DIRS = {"node_modules", ".git", "__pycache__", ".venv", "venv", "dist", "build", ".next"}


def scan_repo(repo_name: str, root: str) -> List[Tuple[str, int, str, str]]:
    """Scan one repo root for fitness violations. Returns
    [(file, line_no, rule, offending_line)]."""
    rules = REPO_RULES.get(repo_name, [])
    if not rules:
        return []
    violations: List[Tuple[str, int, str, str]] = []
    root_path = Path(root)
    if not root_path.is_dir():
        return []
    for path in sorted(root_path.rglob("*")):
        if path.is_dir() or path.suffix not in SOURCE_EXTS:
            continue
        if any(part in SKIP_DIRS for part in path.parts):
            continue
        if path.name == Path(__file__).name:
            continue
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for line_no, line in enumerate(text.splitlines(), 1):
            stripped = line.strip()
            if stripped.startswith(("#", "//", "*", "/*")):
                continue
            for pattern, reason in rules:
                if re.search(pattern, line):
                    # Cowork MCP exception: orchestrator.py may call office MCP.
                    if repo_name == "fusion-cowork" and path.name == COWORK_MCP_ALLOW_FILE:
                        continue
                    violations.append(
                        (str(path.relative_to(root_path)), line_no, reason, stripped[:120])
                    )
    return violations


def main(argv: List[str]) -> int:
    if len(argv) < 3 or len(argv) % 2 == 0:
        print(
            "usage: python ci/check_architecture_fitness.py <repo_name> <repo_root> [<repo_name> <repo_root> ...]"
        )
        print("repos: " + ", ".join(sorted(REPO_RULES)))
        return 2
    total = 0
    for i in range(1, len(argv), 2):
        repo, root = argv[i], argv[i + 1]
        violations = scan_repo(repo, root)
        if violations:
            for f, ln, reason, line in violations:
                print("FITNESS VIOLATION [%s] %s:%d — %s\n    %s" % (repo, f, ln, reason, line))
            total += len(violations)
        else:
            print("OK %s: no architecture boundary violations" % repo)
    if total:
        print("\n%d architecture fitness violation(s) — CI BLOCKED" % total)
        return 1
    print("\narchitecture fitness: PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
