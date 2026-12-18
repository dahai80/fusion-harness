"""Issue #318 tests: gates.evaluate RPC + YAML policy load/validate."""

import tempfile

import pytest

from fusion_harness.gate_rpc import (
    DEFAULT_POLICY,
    GateRpcError,
    HarnessPolicy,
    PolicyError,
    evaluate_gate_rpc,
    load_yaml_policy,
)

GOOD_CITATIONS = [
    "arxiv.org/abs/2401.12345",
    "doi.org/10.1000/xyz",
    "https://example.com/report",
    "Smith 2023",
    "arxiv.org/abs/2312.00099",
]


def _good_pages(n=2):
    return [
        {
            "slide_id": "slide-%d" % i,
            "estimated_overlap_pairs": 0,
            "margin_violation": False,
            "min_rendered_font_pt": 14.0,
            "whitespace_ratio": 0.4,
            "vlm": {"v_readability": 5, "v_hierarchy": 5, "v_alignment": 5, "v_density": 5},
        }
        for i in range(n)
    ]


def test_gate_rpc_static_pass():
    out = evaluate_gate_rpc(
        {
            "gate": "GATE_STATIC",
            "payload": {"findings": [], "page_count": 4, "diversity_ratio": 1.0},
        }
    )
    assert out == {"verdict": "pass", "reasons": [], "score": 1.0}


def test_gate_rpc_static_block_on_error():
    out = evaluate_gate_rpc(
        {
            "gate": "GATE_STATIC",
            "payload": {
                "findings": [{"code": "E_RENDER_OVERLAP", "slide_id": "s1"}],
                "page_count": 4,
            },
        }
    )
    assert out["verdict"] == "block"
    assert any("A_STAT_ZERO_ERRORS" in r for r in out["reasons"])


def test_gate_rpc_visual_veto_blocks():
    pages = _good_pages(2)
    pages[0]["estimated_overlap_pairs"] = 3
    out = evaluate_gate_rpc({"gate": "GATE_VISUAL", "payload": {"pages": pages}})
    assert out["verdict"] == "block", "telemetry veto -> block verdict"
    assert any("A_VIS_TELEMETRY_VETO" in r for r in out["reasons"])


def test_gate_rpc_research_pass():
    out = evaluate_gate_rpc(
        {
            "gate": "GATE_RESEARCH",
            "payload": {
                "facets_required": 2,
                "facets_satisfied": 2,
                "citations": GOOD_CITATIONS,
                "inline_refs": [],
                "quant_metrics": 3,
            },
        }
    )
    assert out["verdict"] == "pass" and out["score"] == 1.0


def test_gate_rpc_unknown_gate_raises():
    with pytest.raises(GateRpcError):
        evaluate_gate_rpc({"gate": "GATE_NOPE", "payload": {}})


def test_yaml_policy_loads_nested_and_list():
    path = tempfile.mkdtemp() + "/policy.yaml"
    with open(path, "w") as fh:
        fh.write(
            "pre_llm:\n"
            "  max_budget_tokens: 500000\n"
            "  block_on_cache_miss_ratio: 0.90\n"
            "tool_admit:\n"
            "  default: deny\n"
            "  allow:\n"
            "    - read_artifact\n"
            "    - kb_search\n"
            "  require_approval:\n"
            "    - run_agent\n"
        )
    policy = HarnessPolicy.load(path)
    assert policy.pre_llm["max_budget_tokens"] == 500000
    assert policy.pre_llm["max_raw_tokens"] == DEFAULT_POLICY["pre_llm"]["max_raw_tokens"], (
        "missing field defaults"
    )
    assert policy.pre_llm["block_on_cache_miss_ratio"] == 0.90
    assert policy.tool_admit["allow"] == ["read_artifact", "kb_search"]
    assert policy.tool_admit["require_approval"] == ["run_agent"]


def test_policy_missing_file_defaults():
    policy = HarnessPolicy.load("/tmp/nonexistent-policy-xyz.yaml")
    assert policy.pre_llm == DEFAULT_POLICY["pre_llm"]
    assert policy.tool_admit == DEFAULT_POLICY["tool_admit"]


def test_policy_invalid_raises_with_line():
    path = tempfile.mkdtemp() + "/bad.yaml"
    with open(path, "w") as fh:
        fh.write("pre_llm:\n  max_budget_tokens: -5\n")
    with pytest.raises(PolicyError):
        HarnessPolicy.load(path)
    bad_indent = tempfile.mkdtemp() + "/bad2.yaml"
    with open(bad_indent, "w") as fh:
        fh.write("pre_llm:\n   max_budget_tokens: 100\n")
    with pytest.raises(PolicyError):
        load_yaml_policy(bad_indent)


def test_pre_llm_verdict_thresholds():
    policy = HarnessPolicy()
    assert policy.pre_llm_verdict(100, 100, 0.5) == "pass"
    assert policy.pre_llm_verdict(400001, 100, 0.5) == "block"
    assert policy.pre_llm_verdict(100, 400001, 0.5) == "block"
    assert policy.pre_llm_verdict(100, 100, 0.96) == "warn"


def test_tool_admit_verdict_deny_first():
    policy = HarnessPolicy.from_dict(
        {
            "tool_admit": {
                "default": "deny",
                "allow": ["read_artifact"],
                "require_approval": ["run_agent"],
            }
        }
    )
    assert policy.tool_admit_verdict("read_artifact") == "pass"
    assert policy.tool_admit_verdict("run_agent") == "warn"
    assert policy.tool_admit_verdict("outbound_send") == "block"


def test_policy_reload_picks_up_new_threshold():
    path = tempfile.mkdtemp() + "/policy.yaml"
    with open(path, "w") as fh:
        fh.write("pre_llm:\n  max_budget_tokens: 100\n")
    policy = HarnessPolicy.load(path)
    assert policy.pre_llm_verdict(150, 100, 0.0) == "block"
    with open(path, "w") as fh:
        fh.write("pre_llm:\n  max_budget_tokens: 1000\n")
    policy2 = HarnessPolicy.load(path)
    assert policy2.pre_llm_verdict(150, 100, 0.0) == "pass", (
        "reloaded threshold applies immediately"
    )


def test_yaml_inline_comments_stripped_issue_377():
    text = (
        "pre_llm:\n"
        "  max_budget_tokens: 400000  # hard cap\n"
        "tool_admit:\n"
        "  default: deny  # fail closed\n"
        "  allow:\n"
        "    - read_file  # safe\n"
        "    - grep_files\n"
    )
    path = tempfile.mktemp(suffix=".yaml")
    with open(path, "w") as fh:
        fh.write(text)
    policy = HarnessPolicy.load(path)
    assert policy.pre_llm["max_budget_tokens"] == 400000, "numeric field parses, not a string"
    assert policy.tool_admit["default"] == "deny"
    assert policy.tool_admit["allow"] == ["read_file", "grep_files"]
    assert policy.tool_admit_verdict("read_file") == "pass"
    assert policy.tool_admit_verdict("grep_files") == "pass"


def test_yaml_quoted_hash_preserved_issue_377():
    text = 'pre_llm:\n  note: "keep # this"  # real comment\n'
    path = tempfile.mktemp(suffix=".yaml")
    with open(path, "w") as fh:
        fh.write(text)
    data = load_yaml_policy(path)
    assert data["pre_llm"]["note"] == "keep # this"


def test_yaml_key_line_inline_comment_issue_377():
    text = "tool_admit:  # comment on the key line\n  default: deny\n"
    path = tempfile.mktemp(suffix=".yaml")
    with open(path, "w") as fh:
        fh.write(text)
    data = load_yaml_policy(path)
    assert data["tool_admit"] == {"default": "deny"}
