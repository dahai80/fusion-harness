"""Noise-margin estimation for evolve_prompt (arXiv 2610.40416 TAME T1:
a margin above the estimation noise keeps the average from falling and
excludes cycling — a margin of zero accepts churn that only looks like
progress). estimate_noise=True derives the band from the per-trial
dispersion the loop already paid for: per-fixture variance of both
arms' trial scores, propagated to the SEM of the mean delta across
fixtures, scaled by noise_k. The band lands in the verdict's
noise_band via compare_paired(band_floor=...), so a delta must clear
REAL measurement noise, not just zero. Default off: band_floor stays
0.0 and behavior is unchanged. trials == 1 carries no dispersion
information: estimation is a no-op there."""

import random
import zlib

from fusion_harness.prompt_evolution import evolve_prompt
from fusion_harness.selection import noise_band_from_trials


NAMES = ["fx-%d" % i for i in range(8)]


def _fixture(name):
    return {"name": name, "messages": [], "task_markers": [], "rules": []}


BASE = "base prompt"
CAND = "base prompt plus: copy every marker verbatim"


def _proposer(_incumbent, _failures, _lessons):
    return {"prompt": CAND, "rationale": "r", "predicted_outcomes": ["up"]}


def _make_noisy(base_for):
    # Seeded per call index: repeated trials of the same (prompt,
    # fixture) must differ, else the estimated dispersion is 0.
    state = {}

    def score(prompt, fixture):
        key = (prompt, fixture["name"])
        n = state.get(key, 0)
        state[key] = n + 1
        seed = zlib.crc32(("%s|%s|%d" % (prompt, fixture["name"], n)).encode())
        return base_for(prompt) + random.Random(seed).random() * 0.1

    return score


def test_default_off_band_zero():
    out = evolve_prompt(
        BASE,
        [_fixture(n) for n in NAMES],
        _proposer,
        _make_noisy(lambda _p: 0.5),
        rounds=1,
        trials=5,
        seed=0,
    )
    assert out["rounds"][-1]["noise_band"] == 0.0


def test_estimate_noise_refuses_churn_below_band():
    out = evolve_prompt(
        BASE,
        [_fixture(n) for n in NAMES],
        _proposer,
        _make_noisy(lambda _p: 0.5),
        rounds=1,
        trials=5,
        seed=0,
        estimate_noise=True,
        noise_k=5.0,
    )
    verdict = out["rounds"][-1]
    assert verdict["verdict"] == "inconclusive"
    assert verdict["noise_band"] > 0.0
    assert out["keeps"] == 0


def test_estimate_noise_keeps_real_gains():
    out = evolve_prompt(
        BASE,
        [_fixture(n) for n in NAMES],
        _proposer,
        _make_noisy(lambda p: 0.5 if p == BASE else 1.0),
        rounds=1,
        trials=5,
        seed=0,
        estimate_noise=True,
        noise_k=2.0,
    )
    assert out["keeps"] == 1
    assert out["rounds"][-1]["verdict"] == "keep"


def test_estimate_noise_with_single_trial_is_noop():
    out = evolve_prompt(
        BASE,
        [_fixture(n) for n in NAMES],
        _proposer,
        _make_noisy(lambda p: 0.5 if p == BASE else 1.0),
        rounds=1,
        trials=1,
        seed=0,
        estimate_noise=True,
        noise_k=2.0,
    )
    assert out["rounds"][-1]["noise_band"] == 0.0


def test_noise_band_helper_computes_known_sem():
    inc = [[0.4, 0.6], [0.4, 0.6]]
    cand = [[0.5, 0.7], [0.5, 0.7]]
    # per-fixture population variance 0.01 per arm; total 0.04 over 2
    # fixtures; SEM = sqrt(0.04/2)/2 = 0.0707; band = 2 * SEM
    band = noise_band_from_trials(inc, cand, noise_k=2.0)
    assert abs(band - 2.0 * (0.04 / 2) ** 0.5 / 2) < 1e-12


def test_noise_band_helper_single_trial_and_empty_are_zero():
    assert noise_band_from_trials([[0.5]], [[0.7]]) == 0.0
    assert noise_band_from_trials([], []) == 0.0


def test_noise_band_helper_validates_inputs():
    try:
        noise_band_from_trials([[0.5, 0.6]], [[0.5, 0.6], [0.4, 0.5]])
        raise AssertionError("expected ValueError")
    except ValueError:
        pass
    try:
        noise_band_from_trials([[0.5, 0.6], [0.4]], [[0.5, 0.6], [0.4, 0.5]])
        raise AssertionError("expected ValueError")
    except ValueError:
        pass
