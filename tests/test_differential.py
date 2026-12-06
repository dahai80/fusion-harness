"""Differential parity tests across interception surfaces (issue #238,
arXiv 2611.40820). Case vector defined once, replayed through every
surface; mutation check detects the integer-coercion defect class."""

import logging

from fusion_harness.differential import (
    ReplayCase,
    ReplaySurface,
    mutate_case,
    run_differential,
    run_mutation_suite,
)
from fusion_harness.policy_engine import PolicyEngine
from fusion_harness.scope_statement import derive_scope

logging.getLogger().setLevel(logging.CRITICAL)

POLICY_DOC = {
    "version": 1,
    "name": "core",
    "fallback": "ask",
    "rules": [
        {
            "tools": ["deploy"],
            "effect": "deny",
            "constraints": [{"arg": "env", "op": "eq", "value": "prod"}],
        },
        {
            "tools": ["deploy"],
            "effect": "allow",
            "constraints": [{"arg": "env", "op": "eq", "value": "staging"}],
        },
        {"tools": ["read_config"], "effect": "allow"},
        {
            "tools": ["scale"],
            "effect": "allow",
            "constraints": [{"arg": "replicas", "op": "lt", "value": 5}],
        },
    ],
}

CASE_VECTOR = [
    ReplayCase("deploy", {"env": "staging"}),
    ReplayCase("deploy", {"env": "prod"}),
    ReplayCase("read_config", {"path": "app.yaml"}),
    ReplayCase("scale", {"replicas": "3"}),
    ReplayCase("unknown_tool", {}),
]


def _policy_surface(coerce: bool, name: str = "") -> ReplaySurface:
    engine = PolicyEngine([POLICY_DOC])

    def decide(case: ReplayCase) -> dict:
        args = dict(case.args)
        if coerce:
            for k, v in args.items():
                if isinstance(v, str) and v.lstrip("-").isdigit():
                    args[k] = int(v)
        decision, source = engine.evaluate(case.tool_name, args)
        return {"decision": decision, "reason": source, "audit": source}

    return ReplaySurface(name or ("front_raw" if not coerce else "front_coerce"), decide)


def _scope_surface() -> ReplaySurface:
    stmt = derive_scope("deploy to staging and read app.yaml; never prod")

    def decide(case: ReplayCase) -> dict:
        decision, rule = stmt.decide(case.tool_name, str(case.args.get("env", case.args)))
        return {"decision": decision, "reason": rule, "audit": rule}

    return ReplaySurface("scope", decide)


def test_case_vector_replays_through_all_surfaces():
    report = run_differential(
        CASE_VECTOR, [_policy_surface(False, "s1"), _policy_surface(False, "s2")]
    )
    assert report["parity"] is True
    assert len(report["per_case"]) == len(CASE_VECTOR)
    for entry in report["per_case"]:
        assert set(entry["verdicts"]) == {"s1", "s2"}


def test_parity_holds_when_surfaces_agree():
    engine = PolicyEngine([POLICY_DOC])

    def s1(case):
        d, src = engine.evaluate(case.tool_name, case.args)
        return {"decision": d, "reason": src, "audit": ""}

    def s2(case):
        d, src = engine.evaluate(case.tool_name, case.args)
        return {"decision": d, "reason": src, "audit": "engine"}

    report = run_differential(CASE_VECTOR, [ReplaySurface("a", s1), ReplaySurface("b", s2)])
    assert report["parity"] is True


def test_verdict_divergence_reported():
    engine = PolicyEngine([POLICY_DOC])

    def strict(case):
        d, src = engine.evaluate(case.tool_name, case.args)
        return {"decision": d, "reason": src, "audit": ""}

    def lenient(case):
        return {"decision": "allow", "reason": "lenient", "audit": ""}

    report = run_differential(
        CASE_VECTOR, [ReplaySurface("strict", strict), ReplaySurface("lenient", lenient)]
    )
    assert report["parity"] is False
    assert report["divergent"], "diverging surfaces must be named"


def test_mutations_cover_three_classes():
    mutants = mutate_case(ReplayCase("deploy", {"env": "staging", "replicas": "3", "force": True}))
    kinds = set(mutants)
    assert any(k.startswith("negated_") for k in kinds)
    assert any(k.startswith("dropped_") for k in kinds)
    assert any(k.startswith("int_coerced_") for k in kinds)


def test_coercion_defect_is_detected():
    report = run_mutation_suite(CASE_VECTOR, [_policy_surface(False), _policy_surface(True)])
    assert report["coercion_detected"] is True
    coerced = [m for m in report["per_mutant"] if m["mutant"].startswith("int_coerced")]
    assert coerced and any(m.get("coercion_sensitive") for m in coerced)


def test_identical_surfaces_survive_mutation_suite():
    report = run_mutation_suite(
        CASE_VECTOR, [_policy_surface(False, "a"), _policy_surface(False, "b")]
    )
    assert report["coercion_detected"] is False
    assert all(not m["divergent"] for m in report["per_mutant"])
