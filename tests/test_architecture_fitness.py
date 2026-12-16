"""Issue #326 tests: architecture fitness CI — cross-layer import blocking."""

import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "ci"))

from check_architecture_fitness import scan_repo


def _write(root, rel, content):
    p = Path(root) / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(content, encoding="utf-8")


def test_site_harness_gate_import_blocked():
    root = tempfile.mkdtemp()
    _write(
        root,
        "src/gate.ts",
        "import { GATE_STATIC } from 'fusion_harness.gates';\nexport const x = GATE_STATIC;\n",
    )
    violations = scan_repo("fusion-site", root)
    assert violations, "harness gate import in site must be blocked"
    assert any("GATE_STATIC" in v[3] for v in violations), (
        "offending line contains the gate constant"
    )


def test_site_editor_layout_logic_blocked():
    root = tempfile.mkdtemp()
    _write(root, "src/editor.ts", "export function draftToDeckAst(draft) { return draft; }\n")
    violations = scan_repo("fusion-site", root)
    assert any("Editor-like layout" in v[2] for v in violations)


def test_site_clean_passes():
    root = tempfile.mkdtemp()
    _write(
        root,
        "src/api.ts",
        "export async function callGateRpc(payload) { return fetch('/gates.evaluate', payload); }\n",
    )
    assert scan_repo("fusion-site", root) == []


def test_agent_studio_direct_office_mcp_blocked():
    root = tempfile.mkdtemp()
    _write(root, "app/tools.py", "result = call_tool('office.compile_deck', args)\n")
    violations = scan_repo("fusion-agent-studio", root)
    assert any("cowork orchestrator" in v[2] for v in violations)


def test_agent_studio_via_cowork_passes():
    root = tempfile.mkdtemp()
    _write(root, "app/tools.py", "result = cowork.invoke('office.compile_deck', args)\n")
    assert scan_repo("fusion-agent-studio", root) == []


def test_harness_reverse_import_blocked():
    root = tempfile.mkdtemp()
    _write(root, "fusion_harness/bad.py", "import fusion_site\n")
    violations = scan_repo("fusion-harness", root)
    assert any("reverse dependency" in v[2] for v in violations)


def test_cowork_orchestrator_mcp_allowed_but_state_blocked():
    root = tempfile.mkdtemp()
    _write(root, "cowork/orchestrator.py", "call_tool('office.compile_deck', args)\n")
    # orchestrator.py MCP calls are allowed; no state rule triggered
    assert scan_repo("fusion-cowork", root) == []
    _write(root, "cowork/researcher.py", "state = {'cache': {}}\n")
    violations = scan_repo("fusion-cowork", root)
    assert any("stateless" in v[2] for v in violations)


def test_comments_and_self_skipped():
    root = tempfile.mkdtemp()
    _write(root, "src/notes.py", "# import fusion_site\n// GATE_STATIC reference in comment\n")
    assert scan_repo("fusion-site", root) == []
