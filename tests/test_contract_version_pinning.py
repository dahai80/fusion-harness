import re
from pathlib import Path

import fusion_harness

CONTRACT = Path(__file__).resolve().parent.parent / "docs" / "contract.md"


def _contract_text() -> str:
    assert CONTRACT.exists(), f"contract doc missing: {CONTRACT}"
    return CONTRACT.read_text(encoding="utf-8")


def test_kernel_version_is_pinned_in_contract_doc():
    text = _contract_text()
    assert fusion_harness.KERNEL_VERSION in text, (
        "KERNEL_VERSION must appear verbatim in docs/contract.md so kernel "
        "bumps force a contract review instead of drifting silently"
    )


def test_contract_body_does_not_claim_stale_package_mapping():
    text = _contract_text()
    assert "matches fusion-harness 0.2.0" not in text, (
        "stale package mapping claim: contract version and package semver "
        "evolve independently and the mapping must be declared, not frozen"
    )
    match = re.search(r"^Contract version:\s*(\S+)", text, re.MULTILINE)
    assert match, "contract body must declare 'Contract version: X'"
    fm = re.search(r"^version:\s*(\S+)", text, re.MULTILINE)
    assert fm, "frontmatter must declare version"
    assert match.group(1) == fm.group(1), (
        f"body contract version {match.group(1)} != frontmatter {fm.group(1)}"
    )


def test_core_contract_components_exported_from_root():
    core = [
        "ToolFunnel",
        "LLMFunnel",
        "PermissionEngine",
        "HookEngine",
        "Compactor",
        "GateResult",
        "HarnessSession",
        "KERNEL_VERSION",
    ]
    missing = [n for n in core if n not in fusion_harness.__all__]
    assert not missing, f"contract core components missing from root __all__: {missing}"
