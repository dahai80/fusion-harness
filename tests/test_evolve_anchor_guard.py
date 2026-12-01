"""Anchor guard for evolve_prompt (incumbent-anchor accumulation, cf.
arXiv 2610.40416 TAME Prop 1): a paired significance gate against the
incumbent bounds only ONE acceptance — candidates that improve the
average while eroding a minority fixture silently accumulate category
loss across accepted rounds. Opt-in anchor check: every fixture's
candidate mean must stay within anchor_tol of a fixed reference level —
"record" = best level ever deployed (strongest, bounds loss below the
best state reached), "start" = the round-1 incumbent level. A candidate
that passes significance but violates the anchor is NOT kept, and the
recorded verdict is rollback (proven regression evidence, not
unproven). Default "none" keeps behavior unchanged.

Fixture arithmetic note: the exact two-sided permutation p floor is
2/2^n, so n=8 with six +0.4 deltas and two small negative deltas lands
at p=0.03125 < 0.05 — the eroding candidate must genuinely pass the
significance gate for the anchor check to be exercised."""

from fusion_harness.prompt_evolution import evolve_prompt


def _fixture(name):
    return {"name": name, "messages": [], "task_markers": [], "rules": []}


BASE = "base prompt"
NAMES = ["fx-a-%d" % i for i in range(6)] + ["fx-b-0", "fx-b-1"]


def _proposer_factory(prompts):
    seq = list(prompts)

    def propose(_incumbent, _failures, _lessons):
        return {
            "prompt": seq.pop(0) if seq else "base prompt (final)",
            "rationale": "trade",
            "predicted_outcomes": ["avg up"],
        }

    return propose


def _score_fn(levels):
    def score(prompt, fixture):
        return levels.get(prompt, {}).get(fixture["name"], 0.5)

    return score


INC = "base prompt"
TRADE = "trade: big win on most, small loss on rare"
MILD = "trade: within tolerance"
STEP1 = "step1: pure gain"
STEP2 = "step2: boost core, pull back rare"


def _fixtures():
    return [_fixture(n) for n in NAMES]


def test_default_none_keeps_eroding_candidate():
    levels = {
        INC: {n: 0.5 for n in NAMES},
        TRADE: {**{n: 0.9 for n in NAMES[:6]}, "fx-b-0": 0.4, "fx-b-1": 0.4},
    }
    out = evolve_prompt(
        INC,
        _fixtures(),
        _proposer_factory([TRADE]),
        _score_fn(levels),
        rounds=1,
        trials=1,
        seed=0,
    )
    assert out["keeps"] == 1
    assert out["final_prompt"] == TRADE


def test_record_anchor_blocks_eroding_candidate():
    levels = {
        INC: {n: 0.5 for n in NAMES},
        TRADE: {**{n: 0.9 for n in NAMES[:6]}, "fx-b-0": 0.4, "fx-b-1": 0.4},
    }
    out = evolve_prompt(
        INC,
        _fixtures(),
        _proposer_factory([TRADE]),
        _score_fn(levels),
        rounds=1,
        trials=1,
        seed=0,
        anchor="record",
        anchor_tol=0.05,
    )
    assert out["keeps"] == 0
    assert out["final_prompt"] == INC
    assert out["rounds"][-1]["verdict"] == "rollback"
    assert sorted(out["rounds"][-1]["anchor_violations"]) == ["fx-b-0", "fx-b-1"]


def test_within_tolerance_erode_passes():
    levels = {
        INC: {n: 0.5 for n in NAMES},
        MILD: {**{n: 0.9 for n in NAMES[:6]}, "fx-b-0": 0.47, "fx-b-1": 0.47},
    }
    out = evolve_prompt(
        INC,
        _fixtures(),
        _proposer_factory([MILD]),
        _score_fn(levels),
        rounds=1,
        trials=1,
        seed=0,
        anchor="record",
        anchor_tol=0.05,
    )
    assert out["keeps"] == 1
    assert out["final_prompt"] == MILD


def test_record_blocks_where_start_allows():
    # fx-b dips below its best-deployed level (0.7) by more than tol but
    # stays above the start level (0.5): record refuses, start allows.
    levels = {
        INC: {n: 0.5 for n in NAMES},
        STEP1: {**{n: 0.9 for n in NAMES[:6]}, "fx-b-0": 0.7, "fx-b-1": 0.7},
        STEP2: {**{n: 1.2 for n in NAMES[:6]}, "fx-b-0": 0.6, "fx-b-1": 0.6},
    }
    common = dict(rounds=2, trials=1, seed=0, anchor_tol=0.05)
    proposer = _proposer_factory([STEP1, STEP2])

    out_record = evolve_prompt(
        INC, _fixtures(), proposer, _score_fn(levels), anchor="record", **common
    )
    assert out_record["keeps"] == 1
    assert out_record["final_prompt"] == STEP1
    assert sorted(out_record["rounds"][-1]["anchor_violations"]) == ["fx-b-0", "fx-b-1"]

    out_start = evolve_prompt(
        INC,
        _fixtures(),
        _proposer_factory([STEP1, STEP2]),
        _score_fn(levels),
        anchor="start",
        **common,
    )
    assert out_start["keeps"] == 2
    assert out_start["final_prompt"] == STEP2
