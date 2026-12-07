"""Attribution integration in evolve_prompt (P2): opt-in check_fn adds
round-level newly_broken/remaining_gap to the verdict and feeds grouped
attribution to the proposer's failure list next round. Attribution is
evidence only — it never changes the keep decision."""

from fusion_harness.prompt_evolution import evolve_prompt


def _propose_capture(captured):
    def propose(prompt, failures, lessons):
        captured.append(list(failures))
        return {
            "prompt": prompt + "-mutated",
            "rationale": "test mutation",
            "predicted_outcomes": ["improvement"],
        }

    return propose


def _run(check_fn, rounds=1, inc_score=1.0, cand_score=1.2):
    captured = []
    out = evolve_prompt(
        incumbent="seed",
        fixtures=[{"name": "f%d" % i} for i in range(6)],
        propose=_propose_capture(captured),
        score_fn=lambda prompt, fixture: cand_score if prompt.endswith("-mutated") else inc_score,
        rounds=rounds,
        trials=2,
        check_fn=check_fn,
    )
    return out, captured


def test_no_check_fn_verdict_unchanged():
    out, _ = _run(None)
    assert "newly_broken" not in out["rounds"][0]
    assert "remaining_gap" not in out["rounds"][0]


def test_candidate_breaks_incumbent_pass_reported():
    def check_fn(prompt, fixture):
        return {"chk_a": True, "chk_b": not prompt.endswith("-mutated")}

    out, _ = _run(check_fn)
    verdict = out["rounds"][0]
    assert verdict["verdict"] == "keep"
    assert verdict["newly_broken"] == [
        "f0:chk_b",
        "f1:chk_b",
        "f2:chk_b",
        "f3:chk_b",
        "f4:chk_b",
        "f5:chk_b",
    ]
    assert verdict["remaining_gap"] == []


def test_both_arms_fail_reported_as_remaining_gap():
    def check_fn(prompt, fixture):
        return {"chk_a": False}

    out, _ = _run(check_fn)
    verdict = out["rounds"][0]
    assert verdict["remaining_gap"] == [
        "f0:chk_a",
        "f1:chk_a",
        "f2:chk_a",
        "f3:chk_a",
        "f4:chk_a",
        "f5:chk_a",
    ]
    assert verdict["newly_broken"] == []


def test_grouped_attribution_feeds_proposer_next_round():
    def check_fn(prompt, fixture):
        return {"chk_a": False, "chk_b": not prompt.endswith("-mutated")}

    out, captured = _run(check_fn, rounds=2)
    assert captured[0] == []
    failures = captured[1]
    assert "f0 newly broken: chk_b" in failures
    assert "f0 remaining gap: chk_a" in failures
    # every fixture contributes one of each, fixture-qualified
    assert sum(1 for line in failures if "newly broken" in line) == 6
    assert sum(1 for line in failures if "remaining gap" in line) == 6
