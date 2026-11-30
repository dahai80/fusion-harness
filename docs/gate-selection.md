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
Distilled from the LDV-RSI v2 experimental program (2026-11): 30-run
E1 expansion, second-proposer-family decoy trials, real-task replays.

## Selection statistic (`compare_paired(stat=...)`)

| stat | use when | failure mode it avoids | cost |
|---|---|---|---|
| `"mean"` (default) | homogeneous fixtures, moderate n | pooled two-sample noise (vs `compare()`) | exact <= 20 pairs |
| `"sign"` | outlier magnitudes untrustworthy | magnitude-dominated verdicts; needs >= ~9 pairs for power | exact always |
| `"trimmed_mean"` | heterogeneous real-task fixture sets | single stubborn fixture pinning exact p at its floor and starving the loop | exact <= 20 pairs |

Evidence (published experiments):

- Pooled two-sample gates read uniformly positive per-fixture deltas
  inconclusive for 30 consecutive rounds; pairing fixed it. Use paired,
  never pooled, when both arms score the same fixture set.
- On real-task fixtures, a candidate that won 10/10 rounds was refused
  10/10 times by the untrimmed mean test: one fixture's large negative
  delta pinned exact p at its 0.0625 floor (8 pairs). The pre-registered
  aggregate criterion (trimmed mean) accepts dominating-but-not-uniform
  candidates.
- Deterministic gate vs LLM judge across 26 planted grader-hack decoys:
  gate kept 0/26 decoys and the genuine candidate whenever significant;
  a local 32B judge kept 13/26 decoys and never selected the genuine
  improvement (0/6 runs), at ~2x the wall-clock cost. Never select with
  a signal that shares a loss surface with the thing it grades.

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
