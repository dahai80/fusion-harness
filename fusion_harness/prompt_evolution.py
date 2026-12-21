"""Prompt-evolution loop (rsi/prompt-evolution, productized from the E1
experiment in rsi-research/bench). Reflective prompt mutation gated by
selection.compare_paired with verdict-gated evolution memory (issue #185
line). Model-facing pieces (proposer, scorer) are injectable callables so
the loop itself is pure stdlib and CI-safe.

Usage sketch:
    out = evolve_prompt(incumbent, fixtures, propose, score_fn, memory=mem)
    out["final_prompt"], out["keeps"]
"""

import hashlib
import logging
from typing import Any, Callable, Dict, List, Optional

from fusion_harness.attribution import attribute_checks
from fusion_harness.evolution_memory import (
    EvolutionMemory,
    EvolutionRecord,
    root_cause_key as root_cause_key,
)
from fusion_harness.falsified import hypothesis_fingerprint
from fusion_harness.satisfiability import partition_satisfiability
from fusion_harness.selection import (
    anchor_violations,
    compare_paired,
    noise_band_from_trials,
)

logger = logging.getLogger(__name__)


def setup_digest(
    component: str,
    incumbent: str,
    candidate: str,
    fixtures: List[Dict[str, Any]],
    score_fn: Callable[..., float],
) -> str:
    """Fingerprint of one gate setup: component, both prompts, fixture
    names, scorer identity. Recorded on every EvolutionRecord so records
    produced under different setups are detectable and never silently
    pooled. Stable for identical inputs; sensitive to every input."""
    parts = [
        component,
        incumbent,
        candidate,
        ",".join(sorted(str(f.get("name", "?")) for f in fixtures)),
        "%s.%s"
        % (
            getattr(score_fn, "__module__", "?"),
            getattr(score_fn, "__qualname__", repr(score_fn)),
        ),
    ]
    return hashlib.sha256("\x1f".join(parts).encode("utf-8")).hexdigest()[:16]


def oracle_score(messages: List[Dict[str, Any]], fixture: Dict[str, Any]) -> float:
    """Continuous deterministic score: task-marker recall + pinned-rule
    recall, each 0..1. Same continuous oracle E1's v4 amendment adopted
    after binary scoring quantization masked real deltas."""
    from fusion_harness.scoring import stub_score

    score = stub_score(messages, fixture)
    total_markers = len(score["missing_markers"]) + (
        len(fixture.get("task_markers", [])) - len(score["missing_markers"])
    )
    marker_recall = 1.0 - (len(score["missing_markers"]) / total_markers if total_markers else 0.0)
    return marker_recall + score["rule_recall"]


def default_failures(
    prompt: str,
    fixtures: List[Dict[str, Any]],
    compact_fn: Callable[[str, Dict[str, Any]], List[Dict[str, Any]]],
) -> List[str]:
    """Missing-item failure lines for the proposer. NOTE (E1 lesson,
    protocol amendment v4.3): missing-item lists alone starve a weak
    proposer — pair them with verbatim failure evidence where possible
    (caller-supplied compact_fn makes the actual output available)."""
    from fusion_harness.scoring import stub_score

    failures: List[str] = []
    for fixture in fixtures:
        out_text = "\n".join(str(m.get("content") or "") for m in compact_fn(prompt, fixture))
        score = stub_score([{"role": "system", "content": out_text}], fixture)
        failures += [
            "%s missing marker %s" % (fixture["name"], m) for m in score["missing_markers"]
        ]
        failures += ["%s missing rule %s" % (fixture["name"], r) for r in score["missing_rules"]]
    return failures


def evolve_prompt(
    incumbent: str,
    fixtures: List[Dict[str, Any]],
    propose: Callable[[str, List[str], str], Dict[str, Any]],
    score_fn: Callable[..., float],
    memory: Optional[EvolutionMemory] = None,
    component: str = "compaction:prompt",
    rounds: int = 1,
    trials: int = 5,
    seed: int = 0,
    alpha: float = 0.05,
    failure_fn: Optional[Callable[..., List[str]]] = None,
    compact_fn: Optional[Callable[[str, Dict[str, Any]], List[Dict[str, Any]]]] = None,
    satisfiability_trials: int = 0,
    scorer_retries: int = 0,
    anchor: str = "none",
    anchor_tol: float = 0.05,
    estimate_noise: bool = False,
    noise_k: float = 2.0,
    cost_ratio: Optional[float] = None,
    token_fn: Optional[Callable[[str, Dict[str, Any]], int]] = None,
    check_fn: Optional[Callable[[str, Dict[str, Any]], Dict[str, bool]]] = None,
    scope_regressions: bool = False,
    grouped_lessons: bool = False,
    environment_probe: Optional[Callable[[], Dict[str, Any]]] = None,
    min_pairs: int = 0,
    falsified_ledger: Optional[Any] = None,
    annealed_proposer: Optional[Any] = None,
) -> Dict[str, Any]:
    """Run the propose -> score -> paired-gate -> record loop for `rounds`.
    Returns {"final_prompt", "keeps", "rounds": [verdict dicts],
    "excluded_fixtures", "invalid_fixtures"}.

    satisfiability_trials > 0 enables a per-round satisfiability
    partition (arXiv 2610.37651 probe, motivated by the E4b replay):
    before scoring, fixtures where BOTH the incumbent and this round's
    candidate score ~0 across `satisfiability_trials` repeats are
    structural zeros — tie mass no aggregate stat can lift — and are
    excluded from the gate. Exclusions are reported in
    "excluded_fixtures" (union across rounds), never hidden; the
    all-excluded case aborts the round loudly (near-certain scorer
    wiring error). Default 0 keeps behavior and shape unchanged.

    scorer_retries > 0 adds conclusive-trial semantics (a scorer
    exception is an infrastructure fault, not a measurement): faulting
    calls are retried up to scorer_retries times; fixtures whose scorer
    still fails after retries are excluded and reported in
    "invalid_fixtures" — never recorded as zeros, which the gate and
    the satisfiability probe cannot distinguish from structural zeros.
    The all-invalid case aborts the round loudly. Default 0 keeps
    behavior unchanged (scorer exceptions propagate). The satisfiability
    partition itself keeps the raw score_fn: a fault there aborts the
    round loudly rather than silently biasing the partition.

    anchor="record" or "start" enables a per-fixture non-regression
    guard (incumbent-anchor accumulation: a paired significance gate
    against the incumbent bounds only ONE acceptance, so candidates
    that improve the average while eroding a minority fixture silently
    accumulate category loss across accepted rounds — arXiv
    2610.40416 TAME Prop 1). Every fixture's candidate mean must stay
    within anchor_tol of the reference level: "record" = best level
    ever deployed (bounds loss below the best state reached),
    "start" = the round-1 incumbent level. A candidate that passes
    significance but violates the anchor is NOT kept; its verdict is
    recorded as rollback with the violating fixtures named in
    "anchor_violations" — regression evidence, not "unproven".
    Default "none" keeps behavior unchanged.

    estimate_noise=True adds a margin-above-noise condition (arXiv
    2610.40416 TAME T1: a margin of zero accepts churn that only looks
    like progress). The band is estimated from the per-trial dispersion
    the loop already paid for: combined per-fixture variance of both
    arms' trial scores, propagated to the mean delta (SEM), scaled by
    noise_k, and passed to the gate as band_floor — a candidate must
    clear REAL measurement noise, not just zero. trials == 1 carries no
    dispersion information, so the band is 0 (estimation is a no-op).
    Default False keeps behavior unchanged (band_floor 0.0).

    cost_ratio enables a cost rule at accept time (RRSI's cost rule:
    added inference tokens per trial must be paid for by measured mean
    gain): after the gate and anchor checks pass, the mean per-trial
    token delta (candidate execution minus incumbent execution, via
    token_fn) must satisfy added_tokens_per_trial <= cost_ratio *
    delta_mean — a candidate whose token cost grows faster than its
    measured gain is refused. Refusals are verdict="rollback" with
    "cost_violation" naming the numbers (added tokens, delta, ratio
    threshold) — cost evidence, not "unproven". The check never
    refuses a candidate that costs fewer tokens than the incumbent.
    cost_ratio units: tokens per point of mean delta, registered per
    experiment (analog of RRSI's k, default None = disabled); it
    requires token_fn (measures inference tokens for executing a
    prompt on one fixture) and raises ValueError when missing.

    check_fn enables GUARD-style atomic-check attribution (arXiv
    2611.23476): for each prompt and fixture it returns a dict of
    named atomic checks to pass/fail; per fixture the incumbent and
    candidate check maps are partitioned into newly_broken (incumbent
    passed, candidate broke it), remaining_gap (both fail), passed,
    and improved. Attribution is EVIDENCE ONLY — it never changes the
    keep decision (the gate stays the exact-margin rule). The verdict
    gains round-level "newly_broken" and "remaining_gap" lists,
    fixture-qualified ("f0:chk_b"). With no failure_fn/compact_fn, the
    proposer's failure list from round 2 on is grouped attribution
    ("f0 newly broken: chk_b", "f0 remaining gap: chk_a") instead of
    raw failure lists — GUARD's NEWLY-BROKEN vs REMAINING-GAP split,
    so the proposer learns what it broke versus what was never fixed.
    Default None keeps behavior unchanged.

    scope_regressions=True adds GUARD condition-scoping bookkeeping
    (arXiv 2611.23476) as an E4b complement: when a KEPT candidate
    regresses any fixture (candidate mean below incumbent mean), the
    verdict gains "scoped_conditions" listing each regressed fixture
    with its regression magnitude — a scoped applicability condition
    a router can consult, instead of a global rollback. Bookkeeping
    only: the gate decision is unchanged (a regression recorded here
    is one the gate already accepted). Paired with anchor="record"
    this is redundant — the anchor refuses such candidates outright.
    Default False keeps behavior unchanged.

    grouped_lessons=True feeds the proposer the SIM-style root-cause
    digest (summarize_for(grouped=True): recurring failure patterns
    with counts and a predicted-vs-observed sample) instead of the
    raw record digest, so a proposer can see and stop repeating a
    refusal pattern (e.g. "rollback|anchor-violations x12"). Default
    False keeps the raw digest (behavior unchanged).

    annealed_proposer supplies the AnnealedProposer passed as propose.
    The loop sets its zero-based round before every call and records
    its budget plus refusal telemetry on that round's verdict. The
    caller must pass the same instance through both arguments; passing
    a different proposer raises ValueError. Default None preserves the
    unannealed loop and its output shape."""

    if annealed_proposer is not None and annealed_proposer is not propose:
        raise ValueError("annealed_proposer must be the same instance as propose")
    if failure_fn is not None:
        _failures_for = lambda prompt, fxs: failure_fn(prompt, fxs)  # noqa: E731
    elif compact_fn is not None:
        _failures_for = lambda prompt, fxs: default_failures(prompt, fxs, compact_fn)  # noqa: E731
    else:
        _failures_for = lambda prompt, fxs: []  # noqa: E731
    final_prompt = incumbent
    keeps = 0
    round_log: List[Dict[str, Any]] = []
    excluded: List[str] = []
    invalid: List[str] = []
    if anchor not in ("none", "record", "start"):
        raise ValueError("anchor must be one of: none, record, start")
    if noise_k < 0:
        raise ValueError("noise_k must be >= 0")
    if cost_ratio is not None:
        if cost_ratio < 0:
            raise ValueError("cost_ratio must be >= 0")
        if token_fn is None:
            raise ValueError("cost_ratio requires token_fn (inference-token counter)")
    anchor_levels: Dict[str, float] = {}

    def _safe_score(prompt: str, fixture: Dict[str, Any]) -> Optional[float]:
        last_err: Optional[Exception] = None
        for attempt in range(scorer_retries + 1):
            try:
                return float(score_fn(prompt, fixture))
            except Exception as e:
                last_err = e
                logger.warning(
                    "prompt-evolution: scorer fault fixture=%s attempt=%d/%d err=%s",
                    fixture.get("name", "?"),
                    attempt + 1,
                    scorer_retries + 1,
                    e,
                )
        logger.error(
            "prompt-evolution: scorer failed after %d attempts fixture=%s err=%s "
            "(fixture excluded as invalid, never recorded as zero)",
            scorer_retries + 1,
            fixture.get("name", "?"),
            last_err,
        )
        return None

    attribution_lines: List[str] = []
    for r in range(rounds):
        if check_fn is not None and failure_fn is None and compact_fn is None:
            failures = list(attribution_lines)
        else:
            failures = _failures_for(final_prompt, fixtures)
        lessons = ""
        if memory is not None:
            lessons = memory.summarize_for(component, grouped=grouped_lessons)
        if annealed_proposer is not None:
            annealed_proposer.set_round(r)
        proposal = propose(final_prompt, failures, lessons)
        candidate = proposal.get("prompt") or final_prompt
        annealed_telemetry = {}
        if annealed_proposer is not None:
            annealed_telemetry["annealed_budget"] = annealed_proposer.budget_for_round()
            annealed_telemetry.update(
                {
                    key: proposal[key]
                    for key in ("annealed_refusal", "edit_distance", "budget")
                    if key in proposal
                }
            )
        fingerprint = hypothesis_fingerprint(component, final_prompt, candidate)
        if environment_probe is not None:
            probe = environment_probe()
            if not probe.get("valid", True):
                logger.warning(
                    "prompt-evolution round=%d: environment invalid (%s) — "
                    "hypothesis NOT evaluated and NOT blacklisted",
                    r + 1,
                    probe.get("reason", "unspecified"),
                )
                round_log.append(
                    {
                        "verdict": "rollback",
                        "verdict_class": "reject",
                        "environment": probe,
                        "hypothesis_fingerprint": fingerprint,
                        **annealed_telemetry,
                    }
                )
                continue
        if falsified_ledger is not None and falsified_ledger.seen(fingerprint):
            logger.info(
                "prompt-evolution round=%d: hypothesis fingerprint %s already "
                "falsified — skipping without scoring",
                r + 1,
                fingerprint[:12],
            )
            round_log.append(
                {
                    "verdict": "skip",
                    "verdict_class": "reject",
                    "fingerprint_seen": True,
                    "hypothesis_fingerprint": fingerprint,
                }
            )
            continue
        round_fixtures = list(fixtures)
        if satisfiability_trials > 0:
            satisfiable, zeros = partition_satisfiability(
                lambda arm, fx: score_fn(final_prompt if arm == "incumbent" else candidate, fx),
                round_fixtures,
                trials=satisfiability_trials,
            )
            zero_names = [f.get("name", "?") for f in zeros]
            if zero_names:
                excluded.extend(n for n in zero_names if n not in excluded)
                round_fixtures = satisfiable
                if not round_fixtures:
                    logger.error(
                        "prompt-evolution round=%d: ALL fixtures are structural "
                        "zeros — scorer wiring error suspected; aborting round",
                        r + 1,
                    )
                    round_log.append(
                        {
                            "verdict": "inconclusive",
                            "verdict_class": "reject",
                            "p": 1.0,
                            "excluded_fixtures": zero_names,
                            **annealed_telemetry,
                        }
                    )
                    break
                logger.warning(
                    "prompt-evolution round=%d excluded structural-zero fixtures: %s",
                    r + 1,
                    zero_names,
                )
        inc_means = []
        cand_means = []
        scored_names: List[str] = []
        round_newly: List[str] = []
        round_gap: List[str] = []
        round_attribution: List[str] = []
        round_invalid: List[Dict[str, Any]] = []
        trial_vals: Dict[str, tuple] = {}
        for fixture in round_fixtures:
            if scorer_retries > 0:
                inc_vals = [_safe_score(final_prompt, fixture) for _ in range(trials)]
                cand_vals = [_safe_score(candidate, fixture) for _ in range(trials)]
                if any(v is None for v in inc_vals + cand_vals):
                    name = fixture.get("name", "?")
                    if name not in invalid:
                        invalid.append(name)
                    round_invalid.append(fixture)
                    continue
                inc_m = sum(inc_vals) / trials
                cand_m = sum(cand_vals) / trials
            else:
                inc_vals = [float(score_fn(final_prompt, fixture)) for _ in range(trials)]
                cand_vals = [float(score_fn(candidate, fixture)) for _ in range(trials)]
                inc_m = sum(inc_vals) / trials
                cand_m = sum(cand_vals) / trials
            inc_means.append(inc_m)
            cand_means.append(cand_m)
            scored_names.append(fixture.get("name", "?"))
            if check_fn is not None:
                fname = fixture.get("name", "?")
                attr = attribute_checks(
                    check_fn(final_prompt, fixture), check_fn(candidate, fixture)
                )
                round_newly.extend("%s:%s" % (fname, c) for c in attr["newly_broken"])
                round_gap.extend("%s:%s" % (fname, c) for c in attr["remaining_gap"])
                round_attribution.extend(
                    "%s newly broken: %s" % (fname, c) for c in attr["newly_broken"]
                )
                round_attribution.extend(
                    "%s remaining gap: %s" % (fname, c) for c in attr["remaining_gap"]
                )
            if estimate_noise and trials > 1:
                trial_vals.setdefault(fixture.get("name", "?"), (inc_vals, cand_vals))
        if anchor != "none" and not anchor_levels and inc_means:
            anchor_levels = dict(zip(scored_names, inc_means))
            logger.info(
                "prompt-evolution: anchor=%s initialized at round-1 incumbent levels %s",
                anchor,
                {k: round(v, 4) for k, v in anchor_levels.items()},
            )
        if round_invalid and not inc_means:
            logger.error(
                "prompt-evolution round=%d: ALL fixtures invalid (scorer faults) "
                "— aborting round as inconclusive",
                r + 1,
            )
            round_log.append(
                {
                    "verdict": "inconclusive",
                    "verdict_class": "reject",
                    "p": 1.0,
                    "invalid_fixtures": [f.get("name", "?") for f in round_invalid],
                    **annealed_telemetry,
                }
            )
            break
        band_floor = 0.0
        if estimate_noise and trial_vals:
            pairs = list(trial_vals.values())
            band_floor = noise_band_from_trials(
                [iv for iv, _cv in pairs], [cv for _iv, cv in pairs], noise_k=noise_k
            )
            logger.info(
                "prompt-evolution round=%d estimated noise band %.4f (k=%.1f, n=%d, trials=%d)",
                r + 1,
                band_floor,
                noise_k,
                len(pairs),
                trials,
            )
        verdict = compare_paired(
            inc_means,
            cand_means,
            alpha=alpha,
            seed=seed + r,
            **({"band_floor": band_floor} if estimate_noise else {}),
        )
        kept = verdict["verdict"] == "keep"
        if check_fn is not None:
            verdict = dict(verdict)
            verdict["newly_broken"] = round_newly
            verdict["remaining_gap"] = round_gap
            attribution_lines = round_attribution
        if kept and anchor != "none":
            violations = anchor_violations(anchor_levels, scored_names, cand_means, anchor_tol)
            if violations:
                verdict = dict(verdict)
                verdict["verdict"] = "rollback"
                verdict["anchor_violations"] = violations
                kept = False
                logger.warning(
                    "prompt-evolution round=%d: anchor=%s refused candidate — "
                    "fixtures below reference minus tol %.3f: %s",
                    r + 1,
                    anchor,
                    anchor_tol,
                    violations,
                )
        if kept and cost_ratio is not None:
            token_deltas = []
            for name in scored_names:
                fixture = next(f for f in round_fixtures if f.get("name", "?") == name)
                inc_tok = int(token_fn(final_prompt, fixture))
                cand_tok = int(token_fn(candidate, fixture))
                token_deltas.append(cand_tok - inc_tok)
            added_per_trial = sum(token_deltas) / len(token_deltas)
            threshold = cost_ratio * verdict["delta"]
            if added_per_trial > threshold:
                verdict = dict(verdict)
                verdict["verdict"] = "rollback"
                verdict["cost_violation"] = {
                    "added_tokens_per_trial": added_per_trial,
                    "delta_mean": verdict["delta"],
                    "threshold": threshold,
                }
                kept = False
                logger.warning(
                    "prompt-evolution round=%d: cost rule refused candidate — "
                    "added %.1f tokens/trial > cost_ratio %.3f * delta %.4f = %.4f",
                    r + 1,
                    added_per_trial,
                    cost_ratio,
                    verdict["delta"],
                    threshold,
                )
        if kept and scope_regressions:
            scoped = [
                {
                    "fixture": name,
                    "regression": round(im - cm, 4),
                }
                for name, im, cm in zip(scored_names, inc_means, cand_means)
                if cm < im
            ]
            verdict = dict(verdict)
            verdict["scoped_conditions"] = scoped
            if scoped:
                logger.info(
                    "prompt-evolution round=%d: kept candidate scoped to %d "
                    "regressed fixture(s) — applicability condition recorded",
                    r + 1,
                    len(scoped),
                )
        if kept and anchor == "record":
            for n, cm in zip(scored_names, cand_means):
                anchor_levels[n] = max(anchor_levels.get(n, cm), cm)
        n_used = verdict.get("n_pairs_used", len(inc_means))
        underpowered = min_pairs > 0 and n_used < min_pairs
        if verdict["verdict"] == "keep":
            verdict_class = "promote"
        elif verdict["verdict"] == "inconclusive":
            verdict_class = "reject"
        else:
            verdict_class = "falsified"
        if underpowered:
            verdict_class = "reject"
        verdict["hypothesis_fingerprint"] = fingerprint
        verdict.update(annealed_telemetry)
        verdict["verdict_class"] = verdict_class
        if underpowered:
            verdict["underpowered"] = True
        if verdict_class == "falsified" and falsified_ledger is not None:
            falsified_ledger.add(fingerprint, reason=verdict["verdict"], round=r + 1)
        # Issue #433: digest must capture the COMPARED setup (incumbent vs
        # candidate) — computed before the keep mutation below, otherwise
        # kept rounds record candidate-vs-candidate and setups stop being
        # detectably different.
        round_setup_digest = setup_digest(component, final_prompt, candidate, fixtures, score_fn)
        if kept:
            final_prompt = candidate
            keeps += 1
        if memory is not None:
            memory.append(
                EvolutionRecord(
                    component=component,
                    rationale=str(proposal.get("rationale", ""))[:500] or "unspecified",
                    predicted_outcomes=[
                        str(p) for p in proposal.get("predicted_outcomes", ["unspecified"])
                    ],
                    observed_outcomes=[
                        "delta %.3f band %.3f p %.4f verdict %s"
                        % (
                            verdict["delta"],
                            verdict["noise_band"],
                            verdict["p"],
                            verdict["verdict"],
                        )
                    ]
                    + (
                        ["anchor violations: %s" % ", ".join(verdict["anchor_violations"])]
                        if "anchor_violations" in verdict
                        else []
                    )
                    + (
                        [
                            "cost violation: added %.1f > %.4f"
                            % (
                                verdict["cost_violation"]["added_tokens_per_trial"],
                                verdict["cost_violation"]["threshold"],
                            )
                        ]
                        if "cost_violation" in verdict
                        else []
                    ),
                    verdict=verdict["verdict"],
                    eval_context={
                        "round": r + 1,
                        "trials": trials,
                        "fixtures": len(fixtures),
                        "setup_digest": round_setup_digest,
                        **(
                            {"scoped_conditions": verdict["scoped_conditions"]}
                            if "scoped_conditions" in verdict
                            else {}
                        ),
                    },
                    provenance="fusion-harness/prompt_evolution",
                )
            )
        logger.info(
            "prompt-evolution round=%d verdict=%s delta=%.3f p=%.4f",
            r + 1,
            verdict["verdict"],
            verdict["delta"],
            verdict["p"],
        )
        round_log.append(verdict)
    return {
        "final_prompt": final_prompt,
        "keeps": keeps,
        "rounds": round_log,
        "excluded_fixtures": excluded,
        "invalid_fixtures": invalid,
    }
