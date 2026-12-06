"""Issue #252: effort-tier fanout cap enforcement — enforce_fanout pure
decision + validate_brief chokepoint behind FUSION_HARNESS_FANOUT_ENFORCE=1
(default OFF = advisory warnings only, unchanged behavior)."""

import pytest

from fusion_harness.spawn_protocol import (
    EffortTierConfig,
    FanoutCapError,
    FanoutDecision,
    SpawnBrief,
    SpawnBriefError,
    enforce_fanout,
    fanout_enforce_enabled,
    validate_brief,
)


def _brief(calls: int, concurrency: int) -> SpawnBrief:
    return SpawnBrief(
        objective="ship the release notes",
        output_format="markdown bullet list",
        tool_guidance="use repo grep, no network",
        boundaries="do not touch main branch",
        token_budget=4000,
        concurrency=concurrency,
        depth=1,
        metadata={"estimated_tool_calls": calls},
    )


class TestEnforceFanout:
    def test_within_cap_allowed(self):
        d = enforce_fanout(_brief(calls=5, concurrency=1))
        assert d.allowed is True
        assert d.tier.name == "small_team"

    def test_over_cap_denied(self):
        d = enforce_fanout(_brief(calls=5, concurrency=3))
        assert d.allowed is False
        assert d.tier.workers >= 2

    def test_no_estimate_is_advisory(self):
        b = _brief(calls=0, concurrency=10)
        d = enforce_fanout(b)
        assert d.allowed is True
        assert d.tier is None
        assert "advisory" in d.reason

    def test_custom_config_respected(self):
        cfg = EffortTierConfig(single_agent_max_calls=10)
        d = enforce_fanout(_brief(calls=8, concurrency=1), config=cfg)
        assert d.tier.name == "single"
        assert d.allowed is True


class TestValidateBriefChokepoint:
    def test_env_off_default_advisory(self, monkeypatch):
        monkeypatch.delenv("FUSION_HARNESS_FANOUT_ENFORCE", raising=False)
        assert fanout_enforce_enabled() is False
        assert validate_brief(_brief(calls=5, concurrency=3)) == []

    def test_env_on_over_cap_raises(self, monkeypatch):
        monkeypatch.setenv("FUSION_HARNESS_FANOUT_ENFORCE", "1")
        with pytest.raises(FanoutCapError) as exc:
            validate_brief(_brief(calls=5, concurrency=3))
        assert "fanout cap" in str(exc.value)

    def test_env_on_within_cap_passes(self, monkeypatch):
        monkeypatch.setenv("FUSION_HARNESS_FANOUT_ENFORCE", "1")
        assert validate_brief(_brief(calls=5, concurrency=1)) == []

    def test_env_on_no_estimate_never_raises(self, monkeypatch):
        monkeypatch.setenv("FUSION_HARNESS_FANOUT_ENFORCE", "1")
        b = _brief(calls=0, concurrency=10)
        assert validate_brief(b) == []

    def test_env_value_other_than_1_is_off(self, monkeypatch):
        monkeypatch.setenv("FUSION_HARNESS_FANOUT_ENFORCE", "true")
        assert fanout_enforce_enabled() is False

    def test_spawn_brief_constructor_env_off(self, monkeypatch):
        monkeypatch.delenv("FUSION_HARNESS_FANOUT_ENFORCE", raising=False)
        assert _brief(calls=5, concurrency=3).concurrency == 3

    def test_spawn_brief_constructor_env_on(self, monkeypatch):
        monkeypatch.setenv("FUSION_HARNESS_FANOUT_ENFORCE", "1")
        with pytest.raises(SpawnBriefError):
            _brief(calls=5, concurrency=3)


class TestFanoutDecisionContract:
    def test_decision_fields(self):
        d = enforce_fanout(_brief(calls=2, concurrency=1))
        assert isinstance(d, FanoutDecision)
        assert d.tier.name == "single"
        assert d.reason
