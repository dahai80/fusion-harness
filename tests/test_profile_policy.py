"""Harness profile variants (C-2 step 2, HarnessPro lite/medium/heavy).

Profiles are stdlib config data mapping onto real harness primitives:
read_only restricts a ToolFunnel to its readonly tool set; total_token_budget
feeds TaskBudgetLedger.balance_max_compute_tokens. Zero model calls.
"""

import pytest

from fusion_harness import (
    HARNESS_PROFILES,
    HarnessProfile,
    TaskBudgetLedger,
    UnknownProfileError,
    get_profile,
    recommend_profile,
)


class TestProfileTable:
    def test_three_named_profiles_exist(self):
        assert set(HARNESS_PROFILES) == {"lite", "medium", "heavy"}

    def test_lite_is_read_only_with_tight_budget(self):
        p = HARNESS_PROFILES["lite"]
        assert p.read_only is True
        assert p.total_token_budget is not None and p.total_token_budget > 0

    def test_medium_is_default_shape(self):
        p = HARNESS_PROFILES["medium"]
        assert p.read_only is False
        assert p.total_token_budget is not None and p.total_token_budget > 0

    def test_heavy_raises_budget_ceiling(self):
        heavy = HARNESS_PROFILES["heavy"]
        medium = HARNESS_PROFILES["medium"]
        assert heavy.read_only is False
        assert (
            heavy.total_token_budget is None or heavy.total_token_budget > medium.total_token_budget
        )


class TestGetProfile:
    def test_known_name_returns_instance(self):
        assert get_profile("lite") is HARNESS_PROFILES["lite"]

    def test_unknown_name_typed_error_never_guess(self):
        with pytest.raises(UnknownProfileError):
            get_profile("turbo")

    def test_error_names_the_offender(self):
        with pytest.raises(UnknownProfileError) as exc:
            get_profile("turbo")
        assert "turbo" in str(exc.value)


class TestRoundTrip:
    def test_to_dict_from_dict_round_trip(self):
        for name, profile in HARNESS_PROFILES.items():
            restored = HarnessProfile.from_dict(profile.to_dict())
            assert restored == profile
            assert restored.name == name

    def test_from_dict_unknown_name_rejected(self):
        with pytest.raises(UnknownProfileError):
            HarnessProfile.from_dict({"name": "ghost", "read_only": False, "total_token_budget": 1})

    def test_from_dict_bad_fields_rejected(self):
        with pytest.raises(UnknownProfileError):
            HarnessProfile.from_dict({"name": "lite", "read_only": "yes", "total_token_budget": 1})


class TestRecommendProfile:
    def test_high_stakes_class_routes_heavy(self):
        assert recommend_profile("verification") == "heavy"

    def test_execution_class_routes_lite(self):
        assert recommend_profile("tool_call") == "lite"

    def test_unknown_class_fails_open_medium(self):
        assert recommend_profile("mystery") == "medium"

    def test_table_consistent_with_tier_policy_axes(self):
        # Same step-kind axes as tier_policy (issue #142); every kind known
        # to the tier table must resolve to a real profile here.
        from fusion_harness import TIER_POLICY

        for kind in TIER_POLICY:
            assert recommend_profile(kind) in HARNESS_PROFILES


class TestProfileAppliesToRealPrimitives:
    def test_budget_maps_to_ledger_cap(self):
        p = HARNESS_PROFILES["medium"]
        ledger = TaskBudgetLedger(
            tenant="t",
            work_item_id="w",
            balance_max_compute_tokens=p.total_token_budget,
        )
        assert ledger.available() == p.total_token_budget

    def test_read_only_maps_to_funnel_readonly_set(self):
        from fusion_harness import ToolFunnel

        p = HARNESS_PROFILES["lite"]
        funnel = ToolFunnel(readonly_tools={"read_file"} if p.read_only else set())
        assert funnel.readonly_tools == {"read_file"}
