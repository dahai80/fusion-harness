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

Gate-level recommendation (T12 cost model): with per-stage gate cost c,
intervention cost C_int and silence cost C_sil, the optimal uniform gate
detection d* solves the first-order condition

    ((1 - q) + q * f * (1 - d*))^(n - 1) = (c + C_int * q * f) / (C_sil * q * f)

with corner solutions d* = 0 (silence cheap: gating never pays) and d* = 1
(silence catastrophic: gate everything). The C_int * q * f numerator term
matters: a caught fabrication is itself an intervention. The encoding choice
still dominates (T3/T5b): fail-visible reports (f = 0) beat any optimally
gated quiet pipeline in every cost regime.

Intervention load alone is NOT a safety metric (T10): the quietest pipeline
has the worst horizon. Always report horizon next to load.

Replica provisioning (T7c/T7f/T7g): for m replicas of one stage under
whole-outcome correlation rho, P(silent | m, rho) = rho*qf + (1-rho)*qf^m.
The correlation floor rho*qf binds at EVERY m — above it no replica budget
reaches the target and only decorrelation or fabrication reduction helps;
below it the optimal replica/decorrelation bundle trades m*replica_cost
against decorrelation_cost*(rho - rho_max(m)).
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


def summarize(stages, epsilon: float = 0.05, cost_params: dict = None) -> dict:
    """One-call metrics dict for dashboards: q_hat, f_hat (+ Wilson CI),
    P(silent), N_max, intervention load. With cost_params {gate_cost,
    intervention_cost, silence_cost} also returns the T12 gate
    recommendation d*."""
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
    if cost_params:
        out["gate_recommendation"] = optimal_gate_level(
            q_hat,
            f_hat,
            len(stages),
            cost_params["gate_cost"],
            cost_params["intervention_cost"],
            cost_params["silence_cost"],
            beta=cost_params.get("false_negative_rate", 0.0),
        )
    logger.info("horizon: summarize %d stages -> %s", len(stages), out)
    return out


def optimal_gate_level(
    q_hat: float,
    f_hat: float,
    n_stages: int,
    gate_cost: float,
    intervention_cost: float,
    silence_cost: float,
    beta: float = 0.0,
) -> dict:
    """T12/T12b cost model: optimal uniform gate detection d* from the FOC

        ((1 - q) * (1 - beta) + q * f * (1 - d*))^(n - 1) = (c + C_int * q * f) / (C_sil * q * f)

    beta is the false-negative report rate on the success channel (T11):
    honest-but-wrong failure flags. Its cry-wolf load n*(1-q)*beta is
    d-independent and does not enter the FOC, but it damps the no-flag base,
    so d* falls as beta rises (T12b: a noisy honest channel is a free partial
    detector and relaxes the paid gate). Corners: rhs >= 1 means gating never
    pays (d* = 0); rhs small enough that the closed form exceeds 1 means gate
    everything (d* = 1). Requires f > 0 (a fail-visible pipeline needs no
    gates at all, T3)."""
    if n_stages < 1:
        raise ValueError("n_stages must be >= 1")
    if gate_cost < 0 or intervention_cost < 0 or silence_cost < 0:
        raise ValueError("costs must be non-negative")
    if beta < 0.0 or beta >= 1.0:
        raise ValueError("beta must be in [0, 1)")
    if f_hat is None or f_hat <= 0.0:
        logger.info("horizon: f=0 (fail-visible), no gates needed")
        return {"d_star": 0.0, "regime": "encoding", "p_silent_at_d_star": 0.0}
    if q_hat <= 0.0:
        logger.info("horizon: q=0, no failures to gate")
        return {"d_star": 0.0, "regime": "no_failures", "p_silent_at_d_star": 0.0}
    if silence_cost <= 0.0:
        logger.info("horizon: silence_cost=0 — silence is free, gating never pays")
        return {"d_star": 0.0, "regime": "silence_cheap", "p_silent_at_d_star": 0.0}
    rhs = (gate_cost + intervention_cost * q_hat * f_hat) / (silence_cost * q_hat * f_hat)
    quiet_ok = (1.0 - q_hat) * (1.0 - beta)
    if rhs >= 1.0:
        d_star = 0.0
        regime = "silence_cheap"
    else:
        x = rhs ** (1.0 / (n_stages - 1)) if n_stages > 1 else 0.0
        d_star = (quiet_ok + q_hat * f_hat - x) / (q_hat * f_hat)
        if d_star >= 1.0:
            d_star = 1.0
            regime = "silence_catastrophic"
        elif d_star < 0.0:
            d_star = 0.0
            regime = "silence_cheap"
        else:
            regime = "interior"
    d_star = min(1.0, max(0.0, d_star))
    no_flag = quiet_ok + q_hat * f_hat * (1.0 - d_star)
    all_ok = quiet_ok**n_stages
    p_silent = max(0.0, no_flag**n_stages - all_ok)
    logger.info(
        "horizon: gate recommendation q=%.4f f=%.4f n=%d c=%.3g C_int=%.3g C_sil=%.3g beta=%.3g "
        "-> d*=%.4f regime=%s P(silent)=%.5f",
        q_hat,
        f_hat,
        n_stages,
        gate_cost,
        intervention_cost,
        silence_cost,
        beta,
        d_star,
        regime,
        p_silent,
    )
    return {"d_star": d_star, "regime": regime, "p_silent_at_d_star": p_silent}


def p_silent_replicas(qf: float, rho: float, m: int) -> float:
    """T7c closed form: P(silent) for m replicas of one stage under
    whole-outcome correlation rho:

        P(silent | m, rho) = rho * qf + (1 - rho) * qf^m

    qf = q * f is the stage's quiet-failure mass (probability the stage both
    fails the goal and fabricates). rho = 0 recovers full independence
    (qf^m); rho = 1 collapses parallel redundancy to series (qf)."""
    if not 0.0 <= qf <= 1.0:
        raise ValueError("qf must be in [0, 1]")
    if not 0.0 <= rho <= 1.0:
        raise ValueError("rho must be in [0, 1]")
    if m < 1:
        raise ValueError("m must be >= 1")
    return rho * qf + (1.0 - rho) * qf**m


def optimal_replicas(qf: float, rho: float, p_target: float) -> dict:
    """T7f correlation floor: minimum replica count m* reaching a silence
    target under whole-outcome correlation rho.

    The floor law P(silent | m, rho) >= rho * qf holds for EVERY m: when
    rho * qf > p_target no replica budget reaches the target and the only
    levers are decorrelation (rho down) or fabrication reduction (f down).
    When reachable, m* = ceil(log((p_target - rho*qf)/(1 - rho)) / log(qf))
    and the replica bill grows like log(1/(1 - rho)) as correlation
    worsens. Measure rho before provisioning replicas; spend on evidence
    diversity rather than count (R7/R8)."""
    if not 0.0 <= qf <= 1.0:
        raise ValueError("qf must be in [0, 1]")
    if not 0.0 <= rho < 1.0:
        raise ValueError("rho must be in [0, 1)")
    if not 0.0 < p_target < 1.0:
        raise ValueError("p_target must be in (0, 1)")
    floor = rho * qf
    if qf <= 0.0:
        logger.info("horizon: replicas qf=0 (fail-visible), no redundancy needed")
        return {
            "m_star": 1,
            "regime": "fail_visible",
            "floor": 0.0,
            "p_silent_at_m_star": 0.0,
        }
    if qf >= 1.0:
        logger.warning("horizon: replicas qf=1, silence certain at every m")
        return {
            "m_star": None,
            "regime": "qf_saturated",
            "floor": max(floor, 1.0),
            "p_silent_at_m_star": 1.0,
        }
    if floor > p_target + 1e-12:
        logger.warning(
            "horizon: correlation floor rho*qf=%.4f > p_target=%.4f: no replica budget works",
            floor,
            p_target,
        )
        return {
            "m_star": None,
            "regime": "floor_unreachable",
            "floor": floor,
            "p_silent_at_m_star": None,
        }
    # reachable: m* from the inverted closed form (m >= 1)
    if qf <= p_target:
        m_star = 1
    else:
        m_star = math.ceil(math.log((p_target - floor) / (1.0 - rho)) / math.log(qf))
        m_star = max(1, m_star)
    while p_silent_replicas(qf, rho, m_star) > p_target + 1e-12:
        m_star += 1
    p_at = p_silent_replicas(qf, rho, m_star)
    logger.info(
        "horizon: replicas qf=%.4f rho=%.4f p_target=%.4f -> m*=%d P(silent)=%.5f floor=%.5f",
        qf,
        rho,
        p_target,
        m_star,
        p_at,
        floor,
    )
    return {
        "m_star": m_star,
        "regime": "reachable",
        "floor": floor,
        "p_silent_at_m_star": p_at,
    }


def min_decorrelation(qf: float, p_target: float, m: int = None) -> dict:
    """T7g decorrelation requirement: the maximum whole-outcome correlation
    rho the silence target tolerates.

    Asymptotic (m=None): rho_max = p_target / qf, never lower at any replica
    count — if the workflow's natural correlation exceeds it, some
    decorrelation is unavoidable at ANY replica budget. Per-count form:
    rho_max(m) = (p_target - qf^m) / (qf - qf^m), the cheapest rho allowed
    by exactly m replicas (T7g per-m boundary)."""
    if not 0.0 <= qf <= 1.0:
        raise ValueError("qf must be in [0, 1]")
    if not 0.0 < p_target < 1.0:
        raise ValueError("p_target must be in (0, 1)")
    if qf <= p_target:
        logger.info("horizon: decorrelation qf=%.4f <= target, none needed", qf)
        return {"rho_max": 1.0, "regime": "no_decorrelation_needed"}
    if qf >= 1.0:
        logger.warning("horizon: decorrelation qf=1, target unreachable at any rho<1")
        return {"rho_max": p_target, "regime": "qf_saturated"}
    if m is None:
        rho_max = p_target / qf
        logger.info(
            "horizon: decorrelation asymptotic rho_max=%.4f (qf=%.4f, p_target=%.4f)",
            rho_max,
            qf,
            p_target,
        )
        return {"rho_max": rho_max, "regime": "asymptotic_floor"}
    if m < 1:
        raise ValueError("m must be >= 1")
    qf_m = qf**m
    if m == 1:
        # P(silent | 1, rho) = qf regardless of rho
        rho_max = 1.0 if qf_m <= p_target else 0.0
    else:
        denom = qf - qf_m
        rho_max = 0.0 if denom <= 0.0 else max(0.0, min(1.0, (p_target - qf_m) / denom))
    logger.info(
        "horizon: decorrelation m=%d rho_max=%.4f (qf=%.4f, p_target=%.4f)",
        m,
        rho_max,
        qf,
        p_target,
    )
    return {"rho_max": rho_max, "regime": "per_count"}


def optimal_replica_bundle(
    qf: float,
    rho: float,
    p_target: float,
    replica_cost: float,
    decorrelation_cost: float,
    m_cap: int = 64,
) -> dict:
    """T7g cost-optimal replica/decorrelation bundle: minimize
    m * replica_cost + decorrelation_cost * max(0, rho - rho_max(m))
    subject to the silence constraint P(silent | m, rho_effective) <=
    p_target. The discrete optimum sits at or one step past the feasibility
    boundary m_min = ceil(ln p_target / ln qf): replicas are bought first,
    decorrelation relaxed only as far as they allow. Infeasible counts
    (floor or per-m boundary violated) are skipped; if NO count works the
    floor is binding and the bundle is unreachable without reducing f."""
    if not 0.0 <= qf <= 1.0:
        raise ValueError("qf must be in [0, 1]")
    if not 0.0 <= rho < 1.0:
        raise ValueError("rho must be in [0, 1)")
    if not 0.0 < p_target < 1.0:
        raise ValueError("p_target must be in (0, 1)")
    if replica_cost < 0 or decorrelation_cost < 0:
        raise ValueError("costs must be non-negative")
    if qf <= 0.0:
        logger.info("horizon: bundle qf=0 (fail-visible), single replica")
        return {
            "m": 1,
            "decorrelation_needed": 0.0,
            "total_cost": replica_cost,
            "regime": "fail_visible",
        }
    best = None
    for m in range(1, m_cap + 1):
        qf_m = qf**m
        # constraint P(m, rho_eff) <= p_target holds iff rho_eff <= rho_max(m);
        # negative rho_max means unreachable at this m even at rho = 0
        if m == 1:
            rho_max_m = 1.0 if qf_m <= p_target else -1.0
        else:
            denom = qf - qf_m
            rho_max_m = (p_target - qf_m) / denom if denom > 0.0 else -1.0
        if rho_max_m < 0.0:
            continue
        dec = max(0.0, rho - min(1.0, rho_max_m))
        cost = m * replica_cost + decorrelation_cost * dec
        if best is None or cost < best["total_cost"] - 1e-12:
            best = {
                "m": m,
                "decorrelation_needed": dec,
                "total_cost": cost,
                "regime": "optimal",
            }
        # decorrelation already free: more replicas only add cost
        if dec <= 0.0:
            break
    if best is None:
        floor = rho * qf
        logger.warning(
            "horizon: bundle infeasible within m_cap=%d (qf=%.4f, p_target=%.4f, floor=%.4f)",
            m_cap,
            qf,
            p_target,
            floor,
        )
        return {
            "m": None,
            "decorrelation_needed": None,
            "total_cost": None,
            "regime": "floor_unreachable",
            "floor": floor,
        }
    logger.info(
        "horizon: bundle qf=%.4f rho=%.4f p_target=%.4f c_r=%.3g kappa=%.3g -> m=%d dec=%.4f cost=%.4g",
        qf,
        rho,
        p_target,
        replica_cost,
        decorrelation_cost,
        best["m"],
        best["decorrelation_needed"],
        best["total_cost"],
    )
    return best


__all__ = [
    "StageStats",
    "wilson_ci",
    "estimate_params",
    "predicted_silent",
    "safe_horizon",
    "intervention_load",
    "optimal_gate_level",
    "optimal_replicas",
    "min_decorrelation",
    "optimal_replica_bundle",
    "summarize",
]
