import json
import subprocess
import sys
from pathlib import Path

import pytest

import fusion_harness
from fusion_harness.contracts import load_contract


ROOT = Path(__file__).resolve().parent.parent


def test_public_load_contract_export():
    assert fusion_harness.load_contract("static_gate_result") == load_contract("static_gate_result")


def test_load_contract_from_real_local_package():
    schema = load_contract("static_gate_result")

    assert schema["title"] == "StaticGateResult"
    assert schema["type"] == "object"


def test_load_contract_rejects_name_outside_manifest():
    with pytest.raises(ValueError, match="unknown contract"):
        load_contract("not_a_contract")


def test_load_contract_missing_package_logs_failure(monkeypatch, caplog):
    monkeypatch.setitem(sys.modules, "fusion_contracts", None)

    with caplog.at_level("ERROR"), pytest.raises(ModuleNotFoundError):
        load_contract("static_gate_result")

    assert "failed to load contract static_gate_result" in caplog.text


def test_base_import_does_not_load_optional_contracts():
    code = (
        "import sys; "
        "sys.modules['fusion_contracts'] = None; "
        "sys.modules['pydantic'] = None; "
        "import fusion_harness; "
        "assert 'fusion_harness.contracts' not in sys.modules"
    )

    subprocess.run([sys.executable, "-I", "-c", code], cwd=ROOT, check=True)


def test_mandatory_dependencies_remain_empty():
    data = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    parsed = json.loads(
        subprocess.check_output(
            [
                sys.executable,
                "-c",
                "import json,sys,tomllib; print(json.dumps(tomllib.load(sys.stdin.buffer)))",
            ],
            input=data.encode("utf-8"),
        )
    )

    assert parsed["project"]["dependencies"] == []
    assert parsed["project"]["optional-dependencies"]["contracts"] == [
        "fusion-contracts>=0.1.0,<0.2"
    ]
