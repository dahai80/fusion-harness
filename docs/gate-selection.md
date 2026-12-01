---
doc_id: fusion-harness/gate-selection
product: fusion-harness
class: platform
entry: developer
doc_type: guide
title: { zh: "门控选择指南", en: "Gate selection guide" }
audience: developer
status: draft
version: 0.1.0
updated: 2026-11-30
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
