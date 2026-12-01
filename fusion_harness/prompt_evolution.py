"""Prompt-evolution loop (rsi/prompt-evolution, productized from the E1
experiment in rsi-research/bench). Reflective prompt mutation gated by
selection.compare_paired with verdict-gated evolution memory (issue #185
line). Model-facing pieces (proposer, scorer) are injectable callables so
the loop itself is pure stdlib and CI-safe.

Usage sketch:
    out = evolve_prompt(incumbent, fixtures, propose, score_fn, memory=mem)
    out["final_prompt"], out["keeps"]
"""

import logging
from typing import Any, Callable, Dict, List, Optional

from fusion_harness.evolution_memory import EvolutionMemory, EvolutionRecord
from fusion_harness.satisfiability import partition_satisfiability
from fusion_harness.selection import compare_paired

logger = logging.getLogger(__name__)


def oracle_score(messages: List[Dict[str, Any]], fixture: Dict[str, Any]) -> float:
    """Continuous deterministic score: task-marker recall + pinned-rule
    recall, each 0..1. Same continuous oracle E1's v4 amendment adopted
    after binary scoring quantization masked real deltas."""
    from compact_bench import stub_score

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
    from compact_bench import stub_score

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
) -> Dict[str, Any]:
    """Run the propose -> score -> paired-gate -> record loop for `rounds`.
    Returns {"final_prompt", "keeps", "rounds": [verdict dicts],
    "excluded_fixtures"}.

    satisfiability_trials > 0 enables a per-round satisfiability
    partition (arXiv 2610.37651 probe, motivated by the E4b replay):
    before scoring, fixtures where BOTH the incumbent and this round's
    candidate score ~0 across `satisfiability_trials` repeats are
    structural zeros — tie mass no aggregate stat can lift — and are
    excluded from the gate. Exclusions are reported in
    "excluded_fixtures" (union across rounds), never hidden; the
    all-excluded case aborts the round loudly (near-certain scorer
    wiring error). Default 0 keeps behavior and shape unchanged."""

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
    for r in range(rounds):
        failures = _failures_for(final_prompt, fixtures)
        lessons = ""
        if memory is not None:
            lessons = memory.summarize_for(component)
        proposal = propose(final_prompt, failures, lessons)
        candidate = proposal.get("prompt") or final_prompt
        round_fixtures = list(fixtures)
        if satisfiability_trials > 0:
            satisfiable, zeros = partition_satisfiability(
                lambda arm, fx: score_fn(
                    final_prompt if arm == "incumbent" else candidate, fx
                ),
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
                            "p": 1.0,
                            "excluded_fixtures": zero_names,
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
        for fixture in round_fixtures:
            inc_means.append(sum(score_fn(final_prompt, fixture) for _ in range(trials)) / trials)
            cand_means.append(sum(score_fn(candidate, fixture) for _ in range(trials)) / trials)
        verdict = compare_paired(inc_means, cand_means, alpha=alpha, seed=seed + r)
        kept = verdict["verdict"] == "keep"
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
                    ],
                    verdict=verdict["verdict"],
                    eval_context={"round": r + 1, "trials": trials, "fixtures": len(fixtures)},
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
    }
