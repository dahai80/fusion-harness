"""Issue #238: per-parameter deny rules — param_patterns narrows a rule to
matching parameter values; deny-first still wins across layers; kill switch
FUSION_PERMISSION_PARAM_RULES=0 drops deployed param rules on load."""

import pytest

from fusion_harness.permissions import (
    PermissionEngine,
    PermissionRule,
)


def test_param_deny_beats_layer_allow_on_match():
    engine = PermissionEngine()
    engine.add_rule(PermissionRule(action="allow", tool="Bash"), layer="global")
    engine.add_rule(
        PermissionRule(
            action="deny",
            tool="Bash",
            description="no forced deploys",
            param_patterns={"command": [r"--force\b"]},
        ),
        layer="node",
    )
    decision = engine.evaluate("Bash", {"command": "deploy --force prod"})
    assert decision.decision == "deny"
    assert decision.rule_source.startswith("rule:node")


def test_param_deny_skipped_on_non_matching_value():
    engine = PermissionEngine()
    engine.add_rule(PermissionRule(action="allow", tool="Bash"), layer="global")
    engine.add_rule(
        PermissionRule(action="deny", tool="Bash", param_patterns={"command": [r"--force\b"]}),
        layer="node",
    )
    decision = engine.evaluate("Bash", {"command": "deploy prod"})
    assert decision.decision == "allow"


def test_param_rule_skipped_when_key_absent():
    engine = PermissionEngine()
    engine.add_rule(PermissionRule(action="allow", tool="fetch"), layer="global")
    engine.add_rule(
        PermissionRule(action="deny", tool="fetch", param_patterns={"url": [r"\.internal\."]}),
        layer="node",
    )
    # No url key: the param-restricted deny rule must not broaden to this call
    decision = engine.evaluate("fetch", {"path": "/tmp/report.html"})
    assert decision.decision == "allow"


def test_param_rule_denies_when_key_present_and_matching():
    engine = PermissionEngine()
    engine.add_rule(
        PermissionRule(action="deny", tool="fetch", param_patterns={"url": [r"\.internal\."]}),
        layer="node",
    )
    decision = engine.evaluate("fetch", {"url": "https://db.internal.corp/export"})
    assert decision.decision == "deny"


def test_non_string_param_matched_via_json():
    engine = PermissionEngine()
    engine.add_rule(
        PermissionRule(
            action="deny",
            tool="api_call",
            param_patterns={"payload": [r'"role"\s*:\s*"admin"']},
        ),
        layer="global",
    )
    denied = engine.evaluate("api_call", {"payload": {"role": "admin", "id": 1}})
    assert denied.decision == "deny"
    allowed = engine.evaluate("api_call", {"payload": {"role": "viewer", "id": 1}})
    assert allowed.decision != "deny"


def test_all_keys_must_match():
    engine = PermissionEngine()
    engine.add_rule(
        PermissionRule(
            action="deny",
            tool="Bash",
            param_patterns={"command": [r"rm\b"], "flag": [r"-rf"]},
        ),
        layer="global",
    )
    assert engine.evaluate("Bash", {"command": "rm x", "flag": "-rf"}).decision == "deny"
    assert engine.evaluate("Bash", {"command": "rm x", "flag": "-r"}).decision != "deny"


def test_empty_param_patterns_match_everything():
    rule = PermissionRule(action="deny", tool="Bash")
    assert rule.matches_params({"command": "anything"}) is True
    assert rule.matches_params({}) is True
    assert rule.matches_params(None) is True


def test_param_patterns_never_match_non_dict_args():
    rule = PermissionRule(action="deny", tool="Bash", param_patterns={"command": ["rm"]})
    assert rule.matches_params("rm -rf") is False
    assert rule.matches_params(None) is False


def test_to_dict_from_dict_roundtrip():
    rule = PermissionRule(
        action="deny",
        tool="Bash",
        param_patterns={"command": [r"--force\b"], "flag": ["-rf"]},
    )
    restored = PermissionRule.from_dict(rule.to_dict())
    assert restored.param_patterns == {"command": [r"--force\b"], "flag": ["-rf"]}


def test_from_dict_defaults_empty():
    rule = PermissionRule.from_dict({"action": "deny", "tool": "Bash"})
    assert rule.param_patterns == {}


def test_kill_switch_drops_param_patterns(monkeypatch):
    monkeypatch.setenv("FUSION_PERMISSION_PARAM_RULES", "0")
    rule = PermissionRule.from_dict(
        {"action": "deny", "tool": "Bash", "param_patterns": {"command": ["rm"]}}
    )
    assert rule.param_patterns == {}
    assert rule.matches_params({"command": "rm -rf"}) is True


def test_kill_switch_no_warning_without_patterns(monkeypatch):
    monkeypatch.setenv("FUSION_PERMISSION_PARAM_RULES", "0")
    rule = PermissionRule.from_dict({"action": "deny", "tool": "Bash"})
    assert rule.param_patterns == {}


def test_from_dict_rejects_malformed_patterns():
    rule = PermissionRule.from_dict(
        {"action": "deny", "tool": "Bash", "param_patterns": {"command": [1, 2]}}
    )
    assert rule.param_patterns == {}
    rule2 = PermissionRule.from_dict(
        {"action": "deny", "tool": "Bash", "param_patterns": {"command": {"a": 1}}}
    )
    assert rule2.param_patterns == {}


def test_single_string_pattern_accepted():
    rule = PermissionRule.from_dict(
        {"action": "deny", "tool": "Bash", "param_patterns": {"command": "rm"}}
    )
    assert rule.param_patterns == {"command": ["rm"]}
    assert rule.matches_params({"command": "rm x"}) is True


def test_rules_without_param_patterns_behave_unchanged():
    engine = PermissionEngine()
    engine.add_rule(PermissionRule(action="deny", tool="write_file"), layer="global")
    assert engine.evaluate("write_file", {}).decision == "deny"
    assert engine.evaluate("write_file", {"path": "/tmp/x"}).decision == "deny"


@pytest.mark.parametrize(
    "pattern,text,expected",
    [
        (r"--force\b", "deploy --force prod", True),
        (r"--force\b", "deploy --forced", False),
        (r"^safe_", "safe_operation", True),
    ],
)
def test_guard_search_semantics(pattern, text, expected):
    rule = PermissionRule(action="deny", tool="Bash", param_patterns={"command": [pattern]})
    assert rule.matches_params({"command": text}) is expected
