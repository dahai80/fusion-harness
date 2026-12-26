"""Issue #486: harness-side integration-acceptance profile.

Office v1.4 architecture requires capability + quantitative acceptance,
not unit-test evidence alone. This profile owns the harness-ownable slice
of the cross-repository acceptance suite: every scenario drives a REAL
harness primitive through its production contract (approval expiry,
rejection, idempotent retry, tenant-scoped denial, attachment fencing,
injection-payload flagging, event-replay integrity) and emits
machine-readable evidence. Deployed-environment runs and the external
golden seeds are declared out of scope here — never silently absent.
"""

import json

from fusion_harness.acceptance import (
    SCENARIO_NAMES,
    run_acceptance_profile,
    run_scenario,
)


def test_all_scenarios_pass():
    evidence = run_acceptance_profile()
    assert evidence["schema"] == 1
    assert evidence["profile"] == "harness-integration-acceptance"
    assert set(SCENARIO_NAMES) == {
        "approval_expiry",
        "approval_rejection",
        "idempotent_retry",
        "cross_tenant_denial",
        "attachment_fencing",
        "injection_payload_flagged",
        "replay_integrity",
    }
    verdicts = {s["name"]: s["verdict"] for s in evidence["scenarios"]}
    assert set(verdicts) == set(SCENARIO_NAMES)
    assert all(v == "pass" for v in verdicts.values()), verdicts
    assert evidence["failed"] == 0
    assert evidence["passed"] == len(SCENARIO_NAMES)
    # Out-of-scope items are declared, never silently dropped.
    assert evidence["out_of_scope"]
    assert all("deployed" in item or "golden seeds" in item for item in evidence["out_of_scope"])


def test_each_scenario_runs_and_passes_individually():
    for name in SCENARIO_NAMES:
        scenario = run_scenario(name)
        assert scenario["name"] == name
        assert scenario["verdict"] == "pass", (name, scenario)
        assert scenario["primitive"], name
        assert isinstance(scenario["evidence"], dict) and scenario["evidence"], name


def test_evidence_is_machine_readable_json():
    evidence = run_acceptance_profile()
    dumped = json.dumps(evidence, sort_keys=True)
    reloaded = json.loads(dumped)
    assert reloaded["passed"] == evidence["passed"]
    for scenario in reloaded["scenarios"]:
        assert scenario["verdict"] in ("pass", "fail")


def test_failing_scenario_fails_the_profile(monkeypatch):
    import fusion_harness.acceptance as acceptance_mod

    def broken():
        return {
            "name": "approval_expiry",
            "verdict": "fail",
            "primitive": "test",
            "evidence": {"reason": "injected failure"},
        }

    monkeypatch.setitem(acceptance_mod._SCENARIOS, "approval_expiry", broken)
    evidence = acceptance_mod.run_acceptance_profile()
    assert evidence["failed"] == 1
    assert evidence["passed"] == len(SCENARIO_NAMES) - 1
    by_name = {s["name"]: s for s in evidence["scenarios"]}
    assert by_name["approval_expiry"]["verdict"] == "fail"


def test_cli_main_exit_codes(monkeypatch, capsys):
    from fusion_harness import acceptance as acceptance_mod

    assert acceptance_mod.main([]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["failed"] == 0

    def broken():
        return {
            "name": "idempotent_retry",
            "verdict": "fail",
            "primitive": "test",
            "evidence": {},
        }

    monkeypatch.setitem(acceptance_mod._SCENARIOS, "idempotent_retry", broken)
    assert acceptance_mod.main([]) == 1
