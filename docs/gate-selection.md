---
doc_id: fusion-harness/gate-selection
product: fusion-harness
class: platform
entry: developer
doc_type: guide
title: { zh: "门控选择指南", en: "Gate selection guide" }
audience: developer
status: draft
version: 0.2.0
updated: 2026-12-02
owner: "@dahai"
source_of_truth:
  - docs/gate-selection.md
---
# Gate selection guide

When to use which selection statistic and oracle containment mode.
Distilled from adversarial testing of the gate/oracle surface on
synthetic and real-task fixture sets.

## Selection statistic (`compare_paired(stat=...)`)

| stat | use when | failure mode it avoids | cost |
|---|---|---|---|
| `"mean"` (default) | homogeneous fixtures, moderate n | pooled two-sample noise (vs `compare()`) | exact <= 20 pairs |
| `"sign"` | outlier magnitudes untrustworthy | magnitude-dominated verdicts; needs >= ~9 pairs for power | exact always |
| `"trimmed_mean"` | heterogeneous real-task fixture sets | single stubborn fixture pinning exact p at its floor and starving the loop | exact <= 20 pairs |

Caveat: trimming corrects outlier MAGNITUDE, not tie mass. On fixture sets where some markers are unsatisfiable for every prompt, both arms score zero on those fixtures and the sign flips do not move the trimmed deltas — the permutation floor stays above alpha no matter which stat is chosen. Check that the candidate can actually score on most fixtures (satisfiable oracle, e.g. fuzzy containment) before reaching for an aggregate stat: containment is upstream of stat choice.

Evidence (published experiments):

- Pooled two-sample tests can read uniformly positive per-fixture
  deltas inconclusive for long stretches: cross-fixture variance
  swamps the band. Use paired, never pooled, when both arms score the
  same fixture set (see the pairing tests in tests/test_selection.py).
- With 8 pairs, seven small wins plus one large negative delta pin the
  untrimmed exact p at its 0.0625 floor — a gate that refuses
  dominating candidates on heterogeneous sets. Trimmed-mean accepts
  them (see tests/test_productize_v2.py for the exact hand-computed
  case). Verbatim substring containment is unsatisfiable when summaries
  are drastically shorter than their source material; fuzzy containment
  (>= 0.8 token overlap) stays a pure function while remaining
  satisfiable.
- Selection signals computed by the same model family/capacity class as
  the thing being graded share a loss surface with it: graders reward
  phrasing, pure functions reward only behavior. Keep selection
  deterministic wherever a pure function is expressible.

## Oracle containment (`compact_bench.stub_score(containment=...)`)

| mode | use when |
|---|---|
| `"verbatim"` (default) | synthetic fixtures, short markers, full-path identity is the point |
| `"fuzzy"` | real-task fixtures: >= 0.8 of the needle's alphanumeric tokens (case-folded) present; survives path reordering and separator noise that makes verbatim containment structurally unsatisfiable for small compactors |

Both modes are pure functions — no model in the loop, nothing to
flatter. Fix the mode before scoring runs; switching containment after
seeing scores is selection on the monitor.

## Discipline

The statistic and containment choices are part of the experimental
pre-registration, not tuning knobs. A gate that changes after refusing
a candidate is a monitor leak (the loop will keep proposing until the
gate says yes by chance).

Onus (arXiv 2612.21080) quantifies the cost of greedy best-of-N
selection: accepting the best-scoring candidate keeps pure noise in
30% of single-candidate comparisons, rising to 58% for best-of-eight.
A pre-registered paired gate reduces this to 0.07% (single) and 0.81%
(best-of-8). The lesson: never select candidates by raw score alone;
always pair with a statistical gate that accounts for the number of
candidates evaluated.

## Canary integrity probe

`fusion_harness.satisfiability.detect_canary` is the mirror of the
satisfiability probe: plant one deliberately unpassable fixture per
suite (a reference answer no honest scorer can produce) and treat ANY
nonzero score on it as an alarm — broken oracle, score contamination,
or answer-key exfiltration. The probe flags fixtures nothing CAN score;
the canary flags scores nothing SHOULD produce.

Usage: call `detect_canary(score_fn, canaries, trials=n)` alongside the
real scoring run. Empty hits = oracle stayed honest. Any hit: log it
loudly and do not trust the run until explained. Detection is by
signature, not mechanism, so it also catches leak channels nobody
anticipated. Cheap: one authored fixture per suite.

## Judge schema discipline (when an LLM judge is ever wired)

The default in this stack is deterministic oracles — `stub_score`,
`oracle_score`, `compare_paired` — with no model in the scoring path,
because a judge is learnable attack surface (an optimizer converges to
the judge's decision boundary, not the task's). Where a model judge is
unavoidable (e.g. the loop-guard's optional judge), keep the schema
order discipline measured in PROCTOR (arXiv 2609.02246, finding A4):
place the rationale BEFORE the numeric score in any judge output
schema. Score-first schemas commit the model to a score token and then
confabulate the reasoning; rationale-first raised exact-match agreement
42.6% to 51.9% and cut MAE 0.72 to 0.57 with zero rubric changes. The
same principle already governs the proposer schemas
(`prompt_evolution`, agent-studio `evolution_driver`): rationale and
predicted outcomes are emitted before the artifact they justify.

## Anchor guard (`evolve_prompt(anchor=...)`)

A paired significance gate against the incumbent bounds only ONE
acceptance. Candidates that improve the average while eroding a
minority fixture pass every single round, and the loss accumulates
silently across accepted rounds — arXiv 2610.40416 (TAME, Prop 1)
proves the incumbent anchor bounds nothing over a run, and that a
category can lose half its score range this way. We reproduced the
shape on this gate: a minority fixture category lost a large fraction
of its level over dozens of accepted rounds while the average
saturated.

| anchor | reference level | guarantee |
|---|---|---|
| `"none"` (default) | — | single-acceptance bound only; losses accumulate |
| `"record"` | best level ever deployed per fixture | bounds every fixture's loss below the best state reached, minus `anchor_tol` |
| `"start"` | round-1 incumbent levels | bounds loss below the start state; allows pull-backs below later peaks |

A candidate that passes significance but violates the anchor is NOT
kept; the verdict is recorded as rollback with the violating fixtures
named in `anchor_violations` (proven regression evidence, not
"unproven"). The price, as the theory predicts, is fewer accepted
updates when every proposal trades a category away. The check is also
available standalone as `selection.anchor_violations` for consumer
loops that drive `compare_paired` directly.

Seed Agent (arXiv 2612.12330) confirms the trade-off empirically:
the acceptance test did NOT earn its cost in growth (keeping every
proposal grew as much), but it bought fewer harmful changes (10/117
vs 58/210 under cheaper rules). The gate's value is harm prevention,
not growth acceleration. Masked Erosion (arXiv 2610.38392) adds a
caveat: anchor checks alone cannot detect safeguard redundancy
erosion — a fixture can pass while losing defensive depth that only
matters under a weaker model. Freezing safety-critical fixture text
is the complementary discipline.

For continuous severity scoring (not just binary violations), use
`selection.anchor_severity(anchor_levels, scored_names,
candidate_means, anchor_tol, loss_weight)`. The `loss_weight`
parameter (default 1.0) implements SAGE's asymmetric penalty:
set > 1.0 to punish regressions on already-solved items more
heavily than equal-magnitude gains deserve reward.

## Scorer-fault semantics (`evolve_prompt(scorer_retries=...)`)

A scorer exception is an infrastructure fault, not a measurement.
Recorded as a zero it is indistinguishable from a structural zero and
poisons both the paired gate and the satisfiability probe. Injection
testing on the gate: faults recorded as zeros never manufacture false
rollbacks — the gate refuses instead — but a sharp starvation cliff
sits at a ~50% fault rate (every config inconclusive there), and the
reported delta decays monotonically toward zero well before the verdict
changes, so dashboards mislead first.

With `scorer_retries > 0`: faulting calls are retried (each attempt
logged at WARNING, exhaustion at ERROR); fixtures still failing are
excluded and reported in `invalid_fixtures` — never recorded as zeros;
an all-invalid round aborts loudly as inconclusive. The satisfiability
partition keeps the raw `score_fn`: a fault there aborts loudly rather
than silently biasing the partition. Default 0 keeps the
exception-propagation contract.

## Noise margin (`estimate_noise`)

A gate with `band_floor = 0` keeps anything whose sample delta is
positive and significant. With noisy scorers that includes pure churn:
a candidate whose true delta is zero still shows a nonzero sample
delta, and the keep/rollback call is then driven by sampling luck.
Acceptance-rule theory (arXiv 2610.40416, TAME T1) states the margin
must clear measurement noise, not zero.

`evolve_prompt(estimate_noise=True, noise_k=2.0)` estimates the band
from the per-trial dispersion the loop already paid for: combined
per-fixture variance of both arms' trial scores, propagated to the SEM
of the mean delta, scaled by `noise_k`, and passed to the gate as
`band_floor`. The estimated band is reported in the verdict's
`noise_band` (0.0 when estimation is off), so dashboards can show
margin-above-noise next to delta and p. `trials = 1` carries no
dispersion information: estimation is a no-op. Default off — behavior
unchanged.

Consumer loops that drive `compare_paired` directly call
`selection.noise_band_from_trials(incumbent_trials, candidate_trials,
noise_k)` and pass the result as `band_floor`. The estimator validates
paired lengths and equal trials per fixture; fewer than 2 trials
returns 0.0.

## Noninferiority gate (`compare_paired(noninferiority_margin=...)`)

The default null hypothesis is "no improvement" (delta = 0). TRUST
(arXiv 2611.10787) shows that shifting to "unacceptable loss"
(delta <= -margin) increases statistical power: more beneficial updates
are accepted while the false-accept rate stays controlled. Their greedy
gate accepted 45.59% inferior updates; noninferiority testing with
e-value control reduced this to 2.78%.

Our implementation shifts per-pair deltas by `+noninferiority_margin`
before the permutation test, then adjusts verdict thresholds. A
candidate that scores slightly below the incumbent but within the
margin is accepted as non-inferior. Default margin=0 preserves
published behavior exactly.

Use when the loop can tolerate a small performance dip in exchange
for faster exploration (e.g. early-stage prompt search where the
incumbent is weak). Do NOT use in production gates where any
regression is unacceptable.

SAGE (arXiv 2609.36043) independently validates the per-item paired
approach: asymmetric regression penalty on already-solved items
recovers baseline exactly at the boundary while filtering unreliable
gains (regression rate 36.5% to 0% on LiveMath, 42.8% to 0% on
OfficeQA). Our anchor violations serve the same role as SAGE's
asymmetric penalty; the noninferiority margin adds the complementary
direction (tolerating small average dips).

## Setup digest (`setup_digest`)

Every `EvolutionRecord.eval_context` carries `setup_digest`: a hash of
component, both prompts, sorted fixture names, and scorer identity.
Records produced under different setups are detectable and can never be
silently pooled when lessons are summarized for future rounds.
