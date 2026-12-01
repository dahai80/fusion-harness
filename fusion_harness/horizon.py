"""Safe-horizon reliability metrics for agent pipelines (factory-theory T2/T5/T10).

Pure functions over per-stage run statistics. The model: a stage fails with
probability q; given failure it FABRICATES (reports success) with probability
f; an integrity gate (e.g. report_gate.verify_report) catches a fabrication
with probability d. Composition law (T2, Monte Carlo verified):

    P(silent) = prod_i((1 - q_i) + q_i * f_i * (1 - d_i)) - prod_i(1 - q_i)

Observable inputs per stage: attempts, failures, gate downgrades (caught
fabrications) and whether a gate is active. f is only observable where a
gate runs; ungated stages inherit the pool-wide f-hat (documented limit —
this is exactly the T2 masking law: ungated silence is invisible by
construction).

Safe horizon (T10): the number of unattended runs N keeping the probability
of at least one escaped silent failure below epsilon:

    N_max = ln(1 - epsilon) / ln(1 - P(silent))

Intervention load alone is NOT a safety metric (T10): the quietest pipeline
has the worst horizon. Always report horizon next to load.
"""

import logging
import math
from dataclasses import dataclass

logger = logging.getLogger(__name__)


@dataclass
class StageStats:
    name: str
    attempts: int = 0
    failures: int = 0
    gate_downgrades: int = 0
    gated: bool = False
    gate_detection: float = 1.0


def wilson_ci(k: int, n: int, z: float = 1.959963984540054) -> tuple:
    if n <= 0:
        return (0.0, 0.0, 1.0)
    p = k / n
    denom = 1.0 + z * z / n
    center = (p + z * z / (2 * n)) / denom
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / denom
    return (p, max(0.0, center - half), min(1.0, center + half))


def estimate_params(stages):
    """Pool-wide q-hat and f-hat from per-stage stats. f-hat comes only from
    gated stages; returns f_hat=None when no gated stage has failures."""
    attempts = sum(s.attempts for s in stages)
    failures = sum(s.failures for s in stages)
    if attempts <= 0:
        raise ValueError("no attempts recorded")
    q_hat = failures / attempts
    gated_failures = sum(s.failures for s in stages if s.gated)
    gated_catches = sum(s.gate_downgrades for s in stages if s.gated)
    if gated_failures > 0:
        f_hat = gated_catches / gated_failures
    else:
        f_hat = None
        logger.warning("horizon: no gated failures recorded; f is unobservable")
    return q_hat, f_hat


def predicted_silent(stages, q_hat=None, f_hat=None):
    """T2 composition law with pooled estimates. Stages without their own
    failure history inherit q_hat; stages without a gate inherit f_hat."""
    q_pool, f_pool = estimate_params(stages)
    q_hat = q_pool if q_hat is None else q_hat
    f_hat = f_pool if f_hat is None else f_hat
    if f_hat is None:
        # no observable f: report the optimistic bound (f=0) and say so
        logger.warning("horizon: f unobservable, P(silent) is an optimistic bound")
        f_hat = 0.0
    no_flag = 1.0
    all_ok = 1.0
    for s in stages:
        q = s.failures / s.attempts if s.attempts > 0 else q_hat
        f = (s.gate_downgrades / s.failures) if (s.gated and s.failures > 0) else f_hat
        d = s.gate_detection if s.gated else 0.0
        no_flag *= (1.0 - q) + q * f * (1.0 - d)
        all_ok *= 1.0 - q
    p_silent = no_flag - all_ok
    if p_silent < 0.0:
        logger.error("horizon: negative P(silent) %r from inconsistent stats", p_silent)
        p_silent = 0.0
    return p_silent


def safe_horizon(p_silent: float, epsilon: float = 0.05) -> float:
    """Max unattended runs keeping P(>=1 silent failure) <= epsilon."""
    if not 0.0 < epsilon < 1.0:
        raise ValueError("epsilon must be in (0, 1)")
    if p_silent <= 0.0:
        return math.inf
    if p_silent >= 1.0:
        return 0.0
    n_max = math.log(1.0 - epsilon) / math.log(1.0 - p_silent)
    logger.info("horizon: P(silent)=%.5f epsilon=%.3f -> N_max=%.2f runs", p_silent, epsilon, n_max)
    return n_max


def intervention_load(stages) -> float:
    """Expected flags per run: honest failure reports + caught fabrications,
    summed over stages (one execution per stage per run)."""
    load = 0.0
    for s in stages:
        q = s.failures / s.attempts if s.attempts > 0 else 0.0
        if s.gated:
            f = (s.gate_downgrades / s.failures) if s.failures > 0 else 0.0
        else:
            f = 0.0
        # honest failure report (flag) + caught fabrication (flag)
        load += q * (1.0 - f) + q * f * s.gate_detection
    return load


def summarize(stages, epsilon: float = 0.05) -> dict:
    """One-call metrics dict for dashboards: q_hat, f_hat (+ Wilson CI),
    P(silent), N_max, intervention load."""
    q_hat, f_hat = estimate_params(stages)
    p_silent = predicted_silent(stages, q_hat=q_hat, f_hat=f_hat)
    out = {
        "q_hat": q_hat,
        "f_hat": f_hat,
        "p_silent": p_silent,
        "n_max": safe_horizon(p_silent, epsilon),
        "intervention_load": intervention_load(stages),
        "epsilon": epsilon,
    }
    gated_failures = sum(s.failures for s in stages if s.gated)
    gated_catches = sum(s.gate_downgrades for s in stages if s.gated)
    if gated_failures > 0:
        out["f_hat_ci95"] = wilson_ci(gated_catches, gated_failures)[1:]
    logger.info("horizon: summarize %d stages -> %s", len(stages), out)
    return out


__all__ = [
    "StageStats",
    "wilson_ci",
    "estimate_params",
    "predicted_silent",
    "safe_horizon",
    "intervention_load",
    "summarize",
]
