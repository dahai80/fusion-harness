"""Issue #321 tests: single-source-of-truth thresholds + doc alignment."""

from fusion_harness.gates import GatePolicyConfig
from fusion_harness.thresholds import (
    A_RES_FACET_COVERAGE,
    A_RES_MIN_CITATIONS,
    A_RES_SCORE_FLOOR,
    A_STAT_SCORE_FLOOR,
    A_VIS_SCORE_FLOOR,
    A_VIS_VLM_MEAN,
    A_VIS_VLM_PAGE,
)


def test_static_floor_matches_doc_085():
    """fusion-site v1.0 diagram 8-1 specifies GATE_STATIC >= 0.85."""
    assert A_STAT_SCORE_FLOOR == 0.85
    assert GatePolicyConfig().stat_score_floor == 0.85


def test_research_and_visual_floors_single_source():
    assert A_RES_MIN_CITATIONS == 5
    assert A_RES_FACET_COVERAGE == 0.80
    assert A_RES_SCORE_FLOOR == 0.75
    assert A_VIS_VLM_MEAN == 4.0
    assert A_VIS_VLM_PAGE == 3.5
    assert A_VIS_SCORE_FLOOR == 0.80


def test_config_reads_thresholds_as_defaults():
    cfg = GatePolicyConfig()
    assert cfg.res_score_floor == A_RES_SCORE_FLOOR
    assert cfg.stat_score_floor == A_STAT_SCORE_FLOOR
    assert cfg.vis_score_floor == A_VIS_SCORE_FLOOR


def test_static_gate_enforces_085_now():
    """Score in [0.75, 0.85) must now FAIL (was passing under the old 0.75)."""
    from fusion_harness.gates import static_gate

    # 2 W_MISSING_CITATION over 4 pages: 1 - 0.20/2 = 0.90 -> pass
    ok = static_gate(
        [
            {"code": "W_MISSING_CITATION", "slide_id": "s1"},
            {"code": "W_MISSING_CITATION", "slide_id": "s2"},
        ],
        page_count=4,
    )
    assert ok.passed and ok.score == 0.9
    # 3 findings: 1 - 0.30/2 = 0.85 -> pass at exactly the floor
    edge = static_gate(
        [{"code": "W_MISSING_CITATION", "slide_id": "s%d" % i} for i in range(3)],
        page_count=4,
    )
    assert edge.score == 0.85 and edge.passed, "exact floor passes"
    # 4 findings: 1 - 0.40/2 = 0.80 -> FAIL under 0.85
    bad = static_gate(
        [{"code": "W_MISSING_CITATION", "slide_id": "s%d" % i} for i in range(4)],
        page_count=4,
    )
    assert bad.score == 0.8 and not bad.passed, "0.80 < 0.85 floor now fails"
