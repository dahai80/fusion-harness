"""Single source of truth for deck gate thresholds (issue #321).

fusion-site v1.0 doc + diagram 8-1 specify GATE_STATIC ≥ 0.85; the code
had 0.75 (older draft). Doc is the authoritative spec — code aligns.
Every gate floor/cap constant lives HERE so the doc can cite one file
and CI can fail on drift. GatePolicyConfig reads these as defaults.
"""

# GATE_RESEARCH floors (research_gate).
A_RES_MIN_CITATIONS = 5
A_RES_FACET_COVERAGE = 0.80
A_RES_SCORE_FLOOR = 0.75

# GATE_STATIC floors (static_gate). Doc: fusion-site v1.0 diagram 8-1
# specifies score >= 0.85 (expert review §13 row 4, 2026-12-16).
A_STAT_SCORE_FLOOR = 0.85
A_STAT_CONSECUTIVE_CAP = 2

# GATE_VISUAL floors (visual_gate).
A_VIS_VLM_MEAN = 4.0
A_VIS_VLM_PAGE = 3.5
A_VIS_SCORE_FLOOR = 0.80
