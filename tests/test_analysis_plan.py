"""AnalysisPlan: the enforceable form of Lock-Before-Reveal (arXiv
2611.39123) — our preregistration discipline made mechanical. Reusing
verification outcomes as reported evidence inflates false positives; the
fix is to fix the analysis before outcomes are revealed. A frozen plan
with a content digest is the stdlib version of that lock: record the
digest at registration time, verify it at every verdict."""

import pytest

from fusion_harness.selection import AnalysisPlan, AnalysisPlanMismatch


def test_plan_is_frozen():
    plan = AnalysisPlan(stat="trimmed_mean", trim_frac=0.25)
    with pytest.raises(Exception):
        plan.stat = "mean"  # type: ignore[misc]


def test_digest_stable_and_sensitive():
    a = AnalysisPlan(stat="mean")
    b = AnalysisPlan(stat="mean")
    c = AnalysisPlan(stat="sign")
    assert a.digest == b.digest
    assert a.digest != c.digest
    assert len(a.digest) == 64


def test_evaluate_matches_direct_call_and_stamps_digest():
    from fusion_harness.selection import compare_paired

    plan = AnalysisPlan(stat="trimmed_mean", trim_frac=0.25, seed=3)
    inc = [0.0, 0.0, 1.0, 2.0, 0.5, 1.5]
    cand = [1.0, 1.0, 1.0, 2.0, 0.5, 1.5]
    out = plan.evaluate(inc, cand)
    direct = compare_paired(
        inc,
        cand,
        alpha=plan.alpha,
        band_floor=plan.band_floor,
        seed=plan.seed,
        stat=plan.stat,
        trim_frac=plan.trim_frac,
    )
    assert out["verdict"] == direct["verdict"]
    assert out["p"] == direct["p"]
    assert out["plan_digest"] == plan.digest


def test_require_digest_accepts_match_and_rejects_swap():
    plan = AnalysisPlan(stat="mean", label="round-batch-1")
    plan.require_digest(plan.digest)
    with pytest.raises(AnalysisPlanMismatch, match="round-batch-1"):
        plan.require_digest("0" * 64)


def test_require_digest_rejects_missing_record():
    # None/empty means the caller never recorded a digest — that is a
    # mismatch (designed fail-loud), not a TypeError.
    plan = AnalysisPlan(stat="mean", label="round-batch-2")
    with pytest.raises(AnalysisPlanMismatch, match="round-batch-2"):
        plan.require_digest(None)


def test_swapped_stat_produces_different_digest():
    plan = AnalysisPlan(stat="mean", trim_frac=0.125)
    swapped = AnalysisPlan(stat="trimmed_mean", trim_frac=0.125)
    with pytest.raises(AnalysisPlanMismatch):
        plan.require_digest(swapped.digest)
