---
doc_id: fusion-harness/office-golden-e2e
product: fusion-harness
class: platform
entry: developer
doc_type: architecture
title: { zh: "智慧办公端到端 Golden Seed 数据集", en: "Office end-to-end golden seed corpus" }
audience: engineer
status: draft
version: 0.1.0
updated: 2026-12-16
owner: "@dahai"
source_of_truth:
  - golden/office_e2e/seeds.json
---

# Office E2E Golden Seed Corpus

20 deterministic seed tasks that exercise the full cowork-driven
"research + authoring + compile" pipeline end-to-end. Each seed is a plain
user prompt plus the expected artifact kind — Phase 8 will record a
golden artifact and a Jaeger trace per seed so future runs can be replayed
and compared byte-for-byte.

The corpus is intentionally diverse along five axes:

- **Locale**: zh / en / mixed.
- **Artifact kind**: pptx / docx / xlsx.
- **Density**: short outline request vs. "越详细越好" deep research.
- **Citation sensitivity**: prompts that require real external citations vs.
  prompts that are pure formatting.
- **Layout pressure**: prompts that naturally produce card grids, timelines,
  comparison matrices, KPI grids, architecture flows, two-column splits,
  chart callouts.

**Ownership (issue #329):** the corpus migrated from fusion-site to
fusion-harness — the regression baseline for harness GATE_* and Offline
Judge calibration belongs with the harness, not the GUI shell. Load via
`fusion_harness.golden_seeds.load_golden_seeds()`; the content SHA-256 is
locked into every run report (anti-Goodhart). fusion-site CI pulls the
golden set from this repo read-only, version-pinned.
