"""Selection protocol (issue #186): eval-gated A/B comparator for
self-improvement loops. Winner's Curse discipline (arXiv 2610.09239):
a candidate wins only when its improvement clears the incumbent's noise
band AND survives a two-sided permutation test — max-score selection on
noisy small evals otherwise keeps luck. Pure stdlib, deterministic given
seed (exact permutation when combinatorially small, seeded sampling
otherwise). Never an LLM judge; safe to freeze and hide from proposers.
"""

import hashlib
import json
import logging
import math
import random
from dataclasses import dataclass, asdict
from itertools import combinations
from typing import Any, Dict, List, Sequence

logger = logging.getLogger(__name__)

VERDICTS = ("keep", "rollback", "inconclusive")


class AnalysisPlanMismatch(ValueError):
    """The plan digest on record does not match the plan used — the
    analysis changed after outcomes were seen (selection on the monitor)."""


@dataclass(frozen=True)
class AnalysisPlan:
    """The enforceable form of Lock-Before-Reveal (arXiv 2611.39123):
    fix the analysis before outcomes are revealed, then prove it stayed
    fixed. The dataclass is frozen (choices cannot mutate mid-run) and
    carries a sha256 digest over its canonical fields. Record
    `plan.digest` at registration time; at every verdict, call
    `plan.evaluate(...)` (stamps the digest into the result) and verify
    the recorded digest with `plan.require_digest(...)`. A swapped stat,
    alpha or seed produces a different digest and the mismatch raises.
    The digest covers every field including `label` and `trim_frac`
    (even when unused by the chosen stat): reconstructing the same
    analysis under a different label is treated as a mismatch by
    design — a plan is identified by its full record.

    Pure stdlib; composes with compare_paired (which remains usable
    directly for callers that manage the discipline themselves)."""

    alpha: float = 0.05
    band_floor: float = 0.0
    stat: str = "mean"
    trim_frac: float = 0.125
    seed: int = 0
    label: str = ""

    @property
    def digest(self) -> str:
        canonical = json.dumps(asdict(self), sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    def evaluate(
        self, incumbent_scores: Sequence[float], candidate_scores: Sequence[float]
    ) -> Dict[str, Any]:
        verdict = compare_paired(
            incumbent_scores,
            candidate_scores,
            alpha=self.alpha,
            band_floor=self.band_floor,
            seed=self.seed,
            stat=self.stat,
            trim_frac=self.trim_frac,
        )
        verdict["plan_digest"] = self.digest
        return verdict

    def require_digest(self, digest_on_record: str) -> None:
        if not digest_on_record or self.digest != digest_on_record:
            recorded = (digest_on_record or "<not recorded>")[:12]
            logger.error(
                "analysis plan mismatch label=%s recorded=%s actual=%s",
                self.label,
                recorded,
                self.digest[:12],
            )
            raise AnalysisPlanMismatch(
                "analysis plan changed after unblinding (label=%s): "
                "recorded digest %s != plan digest %s" % (self.label, recorded, self.digest[:12])
            )


def _mean(xs: Sequence[float]) -> float:
    return sum(xs) / len(xs) if xs else 0.0


def _stdev(xs: Sequence[float]) -> float:
    if len(xs) < 2:
        return 0.0
    m = _mean(xs)
    return math.sqrt(sum((x - m) ** 2 for x in xs) / (len(xs) - 1))


def _noise_band(incumbent: Sequence[float], floor: float) -> float:
    """RRSI step-1 rule: band scales with incumbent baseline variance."""
    return max(floor, _stdev(incumbent))


def _perm_p(incumbent: List[float], candidate: List[float], seed: int) -> float:
    """Two-sided permutation p for the mean difference, exact when the
    split space is small (<= 20000), seeded sampled otherwise."""
    pooled = incumbent + candidate
    n_a = len(incumbent)
    observed = abs(_mean(candidate) - _mean(incumbent))
    if not pooled or observed == 0.0:
        return 1.0
    total = math.comb(len(pooled), n_a)
    rng = random.Random(seed)
    count = 0
    trials = 0
    if total <= 20000:
        for idx in combinations(range(len(pooled)), n_a):
            a = [pooled[i] for i in idx]
            b = [pooled[i] for i in range(len(pooled)) if i not in idx]
            trials += 1
            if abs(_mean(b) - _mean(a)) >= observed - 1e-12:
                count += 1
        return count / trials
    trials = 10000
    for _ in range(trials):
        shuffled = pooled[:]
        rng.shuffle(shuffled)
        a = shuffled[:n_a]
        b = shuffled[n_a:]
        if abs(_mean(b) - _mean(a)) >= observed - 1e-12:
            count += 1
    return (count + 1) / (trials + 1)


def compare(
    incumbent_scores: Sequence[float],
    candidate_scores: Sequence[float],
    alpha: float = 0.05,
    band_floor: float = 0.0,
    seed: int = 0,
) -> Dict[str, Any]:
    """Gate one candidate against the incumbent. Verdicts:
    keep (beats band + significant), rollback (loses band + significant),
    inconclusive (either test fails — keep the incumbent)."""
    inc = list(incumbent_scores)
    cand = list(candidate_scores)
    band = _noise_band(inc, band_floor)
    delta = _mean(cand) - _mean(inc) if inc and cand else 0.0
    p = _perm_p(inc, cand, seed) if inc and cand else 1.0
    significant = p < alpha
    if delta > band and significant:
        verdict = "keep"
    elif delta < -band and significant:
        verdict = "rollback"
    else:
        verdict = "inconclusive"
    result = {
        "verdict": verdict,
        "p": p,
        "noise_band": band,
        "incumbent_mean": _mean(inc),
        "candidate_mean": _mean(cand),
        "delta": delta,
    }
    logger.info(
        "selection verdict=%s delta=%.4f band=%.4f p=%.4f",
        verdict,
        delta,
        band,
        p,
    )
    return result


class HoldoutSplit:
    """Deterministic train/holdout split; the holdout is sealed until the
    final open() — Winner's-Curse discipline at the data layer."""

    def __init__(
        self,
        cases: Sequence[str],
        holdout_frac: float = 0.2,
        seed: int = 0,
    ) -> None:
        if not 0.0 < holdout_frac < 1.0:
            raise ValueError("holdout_frac must be in (0, 1)")
        items = sorted(cases)
        rng = random.Random(seed)
        shuffled = items[:]
        rng.shuffle(shuffled)
        n_hold = max(1, int(round(len(items) * holdout_frac))) if items else 0
        self.holdout = shuffled[:n_hold]
        self.train = shuffled[n_hold:]
        self.sealed = True
        self.opened = False

    def open(self) -> None:
        """Single-use: opening the holdout is a recorded event. A second
        open() raises — the holdout is sealed once, then spent."""
        if self.opened:
            logger.error("holdout opened more than once — holdout discipline broken")
            raise ValueError("holdout already opened; it is single-use")
        self.opened = True
        self.sealed = False
        logger.info("holdout opened cases=%d", len(self.holdout))


__all__ = [
    "AnalysisPlan",
    "AnalysisPlanMismatch",
    "HoldoutSplit",
    "VERDICTS",
    "anchor_severity",
    "compare",
    "compare_paired",
]


def _sign_test_p(deltas: Sequence[float]) -> tuple:
    """Two-sided exact binomial sign test. Zero deltas dropped (they
    carry no direction). Returns (p, n_used)."""
    wins = sum(1 for d in deltas if d > 0)
    losses = sum(1 for d in deltas if d < 0)
    n = wins + losses
    if n == 0:
        return 1.0, 0
    from math import comb

    center = n / 2
    tail = sum(comb(n, k) for k in range(n + 1) if abs(k - center) >= abs(wins - center) - 1e-12)
    return tail / (2**n), n


def _trimmed_mean_p(deltas: Sequence[float], trim_frac: float, seed: int) -> tuple:
    """Sign-flip permutation on the trimmed mean delta: drops
    floor(n * trim_frac) deltas from each end of the sorted deltas
    before the test. Kills the single-stubborn-fixture starvation seen
    on heterogeneous real-task sets (one large negative delta pins the
    untrimmed exact p at its floor). Exact for <= 20 retained pairs."""
    n = len(deltas)
    k = int(n * trim_frac)
    kept = sorted(deltas)[k : n - k] if k > 0 else list(deltas)
    if not kept:
        return 1.0, 0
    m = len(kept)
    observed = abs(_mean(kept))
    if observed == 0.0:
        return 1.0, m
    if m <= 20:
        count = 0
        trials = 0
        for mask in range(1 << m):
            total = sum(d if (mask >> j) & 1 == 0 else -d for j, d in enumerate(kept))
            trials += 1
            if abs(total / m) >= observed - 1e-12:
                count += 1
        p = count / trials
    else:
        rng = random.Random(seed)
        count = 0
        trials = 10000
        for _ in range(trials):
            total = sum(d if rng.random() < 0.5 else -d for d in kept)
            if abs(total / m) >= observed - 1e-12:
                count += 1
        p = (count + 1) / (trials + 1)
    return p, m


def compare_paired(
    incumbent_scores: Sequence[float],
    candidate_scores: Sequence[float],
    alpha: float = 0.05,
    band_floor: float = 0.0,
    seed: int = 0,
    stat: str = "mean",
    trim_frac: float = 0.125,
    noninferiority_margin: float = 0.0,
) -> Dict[str, Any]:
    """Paired gate for same-fixture A/B trials: per-pair deltas, two-sided
    sign-flip permutation on the mean delta. Use when both arms score the
    SAME fixture set — pairing removes cross-fixture variance that would
    otherwise swamp the two-sample noise band (observed in the E1 loop:
    pooled two-sample tests read uniformly positive deltas inconclusive,
    biasing RSI loops toward stasis). Exactness by stat: "mean" is exact
    for <= 20 pairs; "sign" is exact at any n; "trimmed_mean" is exact
    when the retained-pair count is <= 20 (trim first, then enumerate).

    stat selects the test statistic:
    - "mean" (default): sign-flip permutation on the mean delta. The
      published behavior; on heterogeneous real-task sets a single
      stubborn fixture can pin exact p at its floor and starve the loop
      even when the candidate wins nearly every fixture.
    - "sign": two-sided exact binomial on win/loss counts (zero deltas
      dropped). Robust to outlier magnitude; needs >= ~9 pairs for
      power at alpha=0.05.
    - "trimmed_mean": sign-flip permutation on the trimmed mean (drops
      floor(n * trim_frac) deltas per tail). The pre-registered
      aggregate criterion for heterogeneous real tasks: a candidate
      that dominates on average wins even if one fixture resists.

    The stat choice must be fixed before unblinding (preregistration
    discipline); switching stats after seeing the gate refuse is
    selection on the monitor.

    noninferiority_margin (arXiv 2611.10787 TRUST): when > 0, the null
    hypothesis shifts from "no improvement" to "unacceptable loss"
    (H0: delta <= -margin vs H1: delta > -margin). This increases
    statistical power by tolerating a small performance dip in exchange
    for accepting more beneficial updates. A candidate that scores
    slightly below the incumbent but within the margin is accepted as
    non-inferior. Set margin=0 (default) for the published behavior.
    """
    if stat not in ("mean", "sign", "trimmed_mean"):
        raise ValueError("stat must be one of: mean, sign, trimmed_mean")
    if stat == "trimmed_mean" and not 0.0 <= trim_frac < 0.5:
        raise ValueError(
            "trim_frac must be in [0, 0.5) for stat='trimmed_mean'; "
            "at >= 0.5 every pair is trimmed and the gate can never decide"
        )
    inc = list(incumbent_scores)
    cand = list(candidate_scores)
    if len(inc) != len(cand):
        raise ValueError("paired comparison needs same length score lists")
    if not inc:
        mean_delta = 0.0
        p = 1.0
        n_used = 0
    else:
        raw_deltas = [c - i for i, c in zip(inc, cand)]
        mean_delta = _mean(raw_deltas)
        if noninferiority_margin > 0.0:
            deltas = [d + noninferiority_margin for d in raw_deltas]
        else:
            deltas = raw_deltas
        shifted_mean = _mean(deltas)
        rng = random.Random(seed)
        if stat == "sign":
            p, n_used = _sign_test_p(deltas)
        elif stat == "trimmed_mean":
            p, n_used = _trimmed_mean_p(deltas, trim_frac, seed)
        else:
            n_used = len(deltas)
            observed = abs(shifted_mean)
            n = len(deltas)
            if observed == 0.0:
                p = 1.0
            elif n <= 20:
                count = 0
                trials = 0
                for mask in range(1 << n):
                    total = sum(d if (mask >> k) & 1 == 0 else -d for k, d in enumerate(deltas))
                    trials += 1
                    if abs(total / n) >= observed - 1e-12:
                        count += 1
                p = count / trials
            else:
                count = 0
                trials = 10000
                for _ in range(trials):
                    total = sum(d if rng.random() < 0.5 else -d for d in deltas)
                    if abs(total / n) >= observed - 1e-12:
                        count += 1
                p = (count + 1) / (trials + 1)
    effective_floor = band_floor - noninferiority_margin
    if mean_delta > effective_floor and p < alpha:
        verdict = "keep"
    elif mean_delta < -(band_floor + noninferiority_margin) and p < alpha:
        verdict = "rollback"
    else:
        verdict = "inconclusive"
    result = {
        "verdict": verdict,
        "p": p,
        "noise_band": band_floor,
        "incumbent_mean": _mean(inc),
        "candidate_mean": _mean(cand),
        "delta": mean_delta,
        "stat": stat,
        "n_pairs_used": n_used,
        "noninferiority_margin": noninferiority_margin,
    }
    logger.info(
        "selection-paired verdict=%s delta=%.4f p=%.4f n_pairs=%d stat=%s",
        verdict,
        mean_delta,
        p,
        n_used,
        stat,
    )
    return result


def anchor_severity(
    anchor_levels: Dict[str, float],
    scored_names: Sequence[str],
    candidate_means: Sequence[float],
    anchor_tol: float,
    loss_weight: float = 1.0,
) -> Dict[str, Any]:
    """Continuous anchor-violation severity (SAGE-inspired, arXiv 2609.36043).
    Where anchor_violations returns a binary list, this returns weighted
    severity: sum of per-fixture losses below the anchor tolerance,
    optionally amplified by loss_weight for asymmetric penalty (SAGE's
    key insight: regressions on already-solved items deserve heavier
    punishment than equal-magnitude gains deserve reward).
    Returns dict with severity (0.0 = clean), violations list,
    total_loss (unweighted), max_loss (worst single fixture)."""
    if len(scored_names) != len(candidate_means):
        raise ValueError("scored_names and candidate_means must be same length")
    violations = []
    total_loss = 0.0
    max_loss = 0.0
    for name, cand_mean in zip(scored_names, candidate_means):
        if name not in anchor_levels:
            continue
        deficit = anchor_levels[name] - anchor_tol - cand_mean
        if deficit > 0:
            violations.append(name)
            total_loss += deficit
            max_loss = max(max_loss, deficit)
    severity = total_loss * loss_weight
    return {
        "severity": severity,
        "violations": violations,
        "total_loss": total_loss,
        "max_loss": max_loss,
    }


def anchor_violations(
    anchor_levels: Dict[str, float],
    scored_names: Sequence[str],
    candidate_means: Sequence[float],
    anchor_tol: float,
) -> List[str]:
    """Per-fixture non-regression check for acceptance rules that hold a
    reference level per fixture ("record" = best level ever deployed,
    "start" = the level at loop start). Returns the names of fixtures
    whose candidate mean fell below the reference minus tolerance. A
    paired significance gate against the incumbent bounds only ONE
    acceptance; without such a check, candidates that improve the
    average while eroding a minority fixture accumulate category loss
    across accepted rounds (arXiv 2610.40416 TAME Prop 1). Unknown
    fixture names are skipped (fixture set may grow or shrink across
    rounds). Empty list = candidate passes the anchor."""
    if len(scored_names) != len(candidate_means):
        raise ValueError("scored_names and candidate_means must be same length")
    return [
        name
        for name, cand_mean in zip(scored_names, candidate_means)
        if name in anchor_levels and cand_mean < anchor_levels[name] - anchor_tol
    ]


def noise_band_from_trials(
    incumbent_trials: Sequence[Sequence[float]],
    candidate_trials: Sequence[Sequence[float]],
    noise_k: float = 2.0,
) -> float:
    """SEM-based noise band for the mean paired delta, from per-fixture
    per-trial scores. A gate with band_floor 0 keeps anything whose
    sample delta is positive and significant — with noisy scorers that
    includes pure churn, whose true delta is 0 but whose sample delta
    is nonzero by sampling luck (arXiv 2610.40416 TAME T1: the margin
    must clear measurement noise, not zero). The band is the combined
    per-fixture variance of both arms' trial scores propagated to the
    SEM of the mean delta across fixtures, scaled by noise_k. Trials
    per fixture must be equal; fewer than 2 trials carries no
    dispersion information and returns 0.0. Empty or zero-variance
    inputs also return 0.0. Consumers driving compare_paired directly
    call this and pass the result as band_floor."""
    if len(incumbent_trials) != len(candidate_trials):
        raise ValueError("noise band needs paired per-fixture trial lists")
    trials = 0
    total_var = 0.0
    n = 0
    for inc_vals, cand_vals in zip(incumbent_trials, candidate_trials):
        if not inc_vals or not cand_vals:
            continue
        if len(inc_vals) != len(cand_vals) or (trials and len(inc_vals) != trials):
            raise ValueError("trials per fixture must be equal")
        trials = len(inc_vals)
        total_var += _pvar(inc_vals) + _pvar(cand_vals)
        n += 1
    if n == 0 or trials < 2:
        return 0.0
    return noise_k * (total_var / trials) ** 0.5 / n


def _pvar(xs: Sequence[float]) -> float:
    m = sum(xs) / len(xs)
    return sum((x - m) ** 2 for x in xs) / len(xs)
