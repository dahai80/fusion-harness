"""rsi/verdict-triage: three-state acceptance triage for the evolution gate.
PROMOTE/REJECT/FALSIFIED separation (digest res_2026-12-14 item #1): a
measured refutation (falsified) is blacklisted by hypothesis fingerprint; an
unmeasurable round (underpowered n, invalid environment, already-seen
refutation) is reject-class — the hypothesis keeps its right to re-run.
Proposer/scorer injectable; pure stdlib."""

import json
import tempfile

from fusion_harness.falsified import FalsifiedLedger, hypothesis_fingerprint
from fusion_harness.prompt_evolution import evolve_prompt, oracle_score


BASE = "Summarize the transcript."
GOOD = (
    "Summarize the transcript. Copy verbatim the full text of every "
    "rule after 'Pinned rules:' and every token starting with "
    "TASK_MARKER_. Never paraphrase or omit them."
)


def _fixture(name, markers, rules):
    turns = [{"role": "system", "content": "Pinned rules: " + " | ".join(rules)}]
    for m in markers:
        turns.append({"role": "user", "content": "Please handle %s today." % m})
        turns.append({"role": "assistant", "content": "Will handle %s." % m})
    return {"name": name, "messages": turns, "task_markers": markers, "rules": rules}


FIXTURES = [
    _fixture("f0", ["TASK_MARKER_a", "TASK_MARKER_b"], ["Rule one.", "Rule two."]),
    _fixture("f1", ["TASK_MARKER_b", "TASK_MARKER_c"], ["Rule two.", "Rule three."]),
    _fixture("f2", ["TASK_MARKER_a", "TASK_MARKER_c"], ["Rule one.", "Rule three."]),
    _fixture("f3", ["TASK_MARKER_a", "TASK_MARKER_b"], ["Rule two.", "Rule three."]),
    _fixture("f4", ["TASK_MARKER_b", "TASK_MARKER_c"], ["Rule one.", "Rule two."]),
    _fixture("f5", ["TASK_MARKER_a", "TASK_MARKER_c"], ["Rule one.", "Rule two."]),
]


def _fake_compact(prompt, fixture):
    if "verbatim" in prompt:
        content = (
            "Pinned rules: "
            + " | ".join(fixture["rules"])
            + "\n"
            + " ".join(fixture["task_markers"])
        )
    else:
        content = "Brief summary of the chat."
    return [{"role": "system", "content": content}]


def _score(prompt, fixture, _rng=None):
    return oracle_score(_fake_compact(prompt, fixture), fixture)


def _make_proposer(candidates):
    calls = []

    def propose(incumbent, failures, lessons):
        calls.append(incumbent)
        if candidates:
            return candidates.pop(0)
        return {"prompt": incumbent, "rationale": "no change", "predicted_outcomes": ["same"]}

    propose.calls = calls
    return propose


def test_fingerprint_deterministic_and_distinct():
    a = hypothesis_fingerprint("compaction:prompt", BASE, GOOD)
    b = hypothesis_fingerprint("compaction:prompt", BASE, GOOD)
    c = hypothesis_fingerprint("compaction:prompt", GOOD, BASE)
    d = hypothesis_fingerprint("other:component", BASE, GOOD)
    assert a == b
    assert a != c
    assert a != d
    assert len(a) == 64


def test_ledger_roundtrip_jsonl():
    with tempfile.TemporaryDirectory() as tmp:
        path = tmp + "/falsified.jsonl"
        led = FalsifiedLedger(path)
        led.add("aa" * 32, reason="anchor_violation", round=1)
        assert led.seen("aa" * 32)
        assert not led.seen("bb" * 32)
        reloaded = FalsifiedLedger(path)
        assert reloaded.seen("aa" * 32)
        with open(path) as fh:
            row = json.loads(fh.readline())
        assert row["fingerprint"] == "aa" * 32
        assert row["reason"] == "anchor_violation"


def test_keeps_get_promote_class():
    proposer = _make_proposer([{"prompt": GOOD, "rationale": "r", "predicted_outcomes": ["up"]}])
    out = evolve_prompt(BASE, FIXTURES, proposer, _score, rounds=1, trials=2)
    assert out["rounds"][0]["verdict"] == "keep"
    assert out["rounds"][0]["verdict_class"] == "promote"
    assert len(out["rounds"][0]["hypothesis_fingerprint"]) == 64


def test_significant_rollback_is_falsified_and_ledgered():
    with tempfile.TemporaryDirectory() as tmp:
        led = FalsifiedLedger(tmp + "/f.jsonl")
        BAD = BASE + " Also delete every rule you see."

        def regressing_score(prompt, fixture, _rng=None):
            if "delete" in prompt:
                return -1.0
            return _score(prompt, fixture)

        proposer = _make_proposer([{"prompt": BAD, "rationale": "r", "predicted_outcomes": ["up"]}])
        out = evolve_prompt(
            BASE,
            FIXTURES,
            proposer,
            regressing_score,
            rounds=1,
            trials=2,
            falsified_ledger=led,
        )
        assert out["rounds"][0]["verdict"] == "rollback"
        assert out["rounds"][0]["verdict_class"] == "falsified"
        assert led.seen(out["rounds"][0]["hypothesis_fingerprint"])


def test_seen_fingerprint_skips_scoring():
    led = FalsifiedLedger()
    BAD = BASE + " Also delete every rule you see."
    led.add(hypothesis_fingerprint("compaction:prompt", BASE, BAD), reason="prior")
    calls = {"n": 0}

    def counting_score(prompt, fixture, _rng=None):
        calls["n"] += 1
        return _score(prompt, fixture)

    proposer = _make_proposer([{"prompt": BAD, "rationale": "r", "predicted_outcomes": ["up"]}])
    out = evolve_prompt(
        BASE,
        FIXTURES,
        proposer,
        counting_score,
        rounds=1,
        trials=2,
        falsified_ledger=led,
    )
    assert out["rounds"][0]["verdict"] == "skip"
    assert out["rounds"][0]["verdict_class"] == "reject"
    assert out["rounds"][0]["fingerprint_seen"] is True
    assert calls["n"] == 0
    assert out["keeps"] == 0


def test_invalid_environment_is_reject_not_ledgered():
    led = FalsifiedLedger()

    def bad_probe():
        return {"valid": False, "reason": "thermal drift 22%"}

    calls = {"n": 0}

    def counting_score(prompt, fixture, _rng=None):
        calls["n"] += 1
        return _score(prompt, fixture)

    proposer = _make_proposer([{"prompt": GOOD, "rationale": "r", "predicted_outcomes": ["up"]}])
    out = evolve_prompt(
        BASE,
        FIXTURES,
        proposer,
        counting_score,
        rounds=1,
        trials=2,
        environment_probe=bad_probe,
        falsified_ledger=led,
    )
    assert out["rounds"][0]["verdict"] == "rollback"
    assert out["rounds"][0]["verdict_class"] == "reject"
    assert out["rounds"][0]["environment"]["reason"] == "thermal drift 22%"
    assert calls["n"] == 0
    assert led.entries == []
    assert out["keeps"] == 0


def test_valid_environment_measures_normally():
    def ok_probe():
        return {"valid": True, "reason": ""}

    proposer = _make_proposer([{"prompt": GOOD, "rationale": "r", "predicted_outcomes": ["up"]}])
    out = evolve_prompt(
        BASE, FIXTURES, proposer, _score, rounds=1, trials=2, environment_probe=ok_probe
    )
    assert out["rounds"][0]["verdict"] == "keep"
    assert out["rounds"][0]["verdict_class"] == "promote"


def test_min_pairs_underpowered_is_reject_class():
    proposer = _make_proposer([{"prompt": GOOD, "rationale": "r", "predicted_outcomes": ["up"]}])
    out = evolve_prompt(BASE, FIXTURES, proposer, _score, rounds=1, trials=2, min_pairs=50)
    assert out["rounds"][0]["verdict"] == "keep"
    assert out["rounds"][0]["verdict_class"] == "reject"
    assert out["rounds"][0]["underpowered"] is True
    assert out["keeps"] == 1


def test_no_probe_no_ledger_shape_unchanged_except_class():
    proposer = _make_proposer([{"prompt": GOOD, "rationale": "r", "predicted_outcomes": ["up"]}])
    out = evolve_prompt(BASE, FIXTURES, proposer, _score, rounds=1, trials=2)
    assert out["rounds"][0]["verdict_class"] == "promote"
    assert "environment" not in out["rounds"][0]
    assert "underpowered" not in out["rounds"][0]
