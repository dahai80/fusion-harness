"""Issue #307 tests: deck quality gates — score formulas, hard assertion
matrix, deterministic-telemetry veto over VLM, patcher-facing outputs."""

import pytest

from fusion_harness.gates import (
    GateInputError,
    GatePolicyConfig,
    deck_harness_gate,
    research_gate,
    static_gate,
    visual_gate,
)

GOOD_CITATIONS = [
    "arxiv.org/abs/2401.12345",
    "doi.org/10.1000/xyz",
    "https://example.com/report",
    "Smith 2023",
    "arxiv.org/abs/2312.00099",
    "https://example.com/bench",
]


def _good_pages(n=4):
    return [
        {
            "slide_id": "slide-%d" % i,
            "estimated_overlap_pairs": 0,
            "margin_violation": False,
            "min_rendered_font_pt": 14.0,
            "whitespace_ratio": 0.4,
            "vlm": {
                "v_readability": 5,
                "v_hierarchy": 5,
                "v_alignment": 5,
                "v_density": 5,
            },
        }
        for i in range(n)
    ]


def test_research_gate_scores_and_passes():
    res = research_gate(
        facets_required=5,
        facets_satisfied=5,
        citations=GOOD_CITATIONS,
        inline_refs=["arxiv.org/abs/2401.12345", "doi.org/10.1000/xyz"],
        quant_metrics=4,
    )
    assert res.r_cov == 1.0 and res.r_cit == 1.0 and res.r_ground == 1.0 and res.r_quant == 1.0
    assert res.score == 1.0 and res.passed and res.gap_queries == []


def test_research_gate_filters_non_verifiable_citations_and_dangling_refs():
    res = research_gate(
        facets_required=4,
        facets_satisfied=2,
        citations=["vague concept paper", "another hand-wave"] + GOOD_CITATIONS[:4],
        inline_refs=["arxiv.org/abs/2401.12345", "[R9]-not-in-registry"],
        quant_metrics=1,
    )
    assert res.r_cit < 1.0, "concept-only citations do not count"
    assert res.r_ground == 0.5, "one dangling ref of two halves R_ground"
    assert not res.passed
    ids = {a.assertion_id for a in res.assertions if not a.passed}
    assert "A_RES_NO_DANGLING_REF" in ids and "A_RES_FACET_COVERAGE" in ids
    assert res.gap_queries == [
        "missing analytical facet 3 of 4 required",
        "missing analytical facet 4 of 4 required",
    ], "gap queries target missing facets only, never full re-search"


def test_static_gate_formula_and_zero_errors():
    findings = [
        {"code": "W_MISSING_CITATION", "slide_id": "s1"},
        {"code": "W_LOW_DENSITY", "slide_id": "s2"},
    ]
    res = static_gate(findings, page_count=9, diversity_ratio=1.0)
    expected = round(min(1.0, 1.0 - (0.10 + 0.05) / 3.0), 4)
    assert res.score == expected
    assert res.passed and res.blocking_slide_ids == []


def test_static_gate_deep_research_upgrades_missing_citation():
    findings = [{"code": "W_MISSING_CITATION", "slide_id": "s1"}]
    direct = static_gate(
        findings, page_count=4, config=GatePolicyConfig(route_mode="direct_authoring")
    )
    deep = static_gate(findings, page_count=4, config=GatePolicyConfig(route_mode="deep_research"))
    assert direct.passed, "warning-only deck passes direct_authoring"
    assert not deep.passed, "deep_research upgrades W_MISSING_CITATION to Error"
    assert deep.blocking_slide_ids == ["s1"]


def test_static_gate_sqrt_normalization_and_worst_slides():
    scattered = [{"code": "W_LOW_DENSITY", "slide_id": "s%d" % i} for i in range(9)]
    res = static_gate(scattered, page_count=36, diversity_ratio=1.0)
    assert res.score == round(min(1.0, 1.0 - 9 * 0.05 / 6.0), 4), "sqrt(N) normalization"
    assert res.passed
    fatal = [{"code": "E_SCHEMA_INVALID", "slide_id": "s%d" % i} for i in range(3)]
    bad = static_gate(fatal, page_count=4)
    assert not bad.passed
    assert bad.blocking_slide_ids == ["s0", "s1", "s2"]
    assert [s for s, _ in bad.worst_slides] == ["s0", "s1", "s2"], (
        "top-3 worst returned for patching"
    )


def test_static_gate_diversity_penalty_only_for_large_decks():
    low_div_small = static_gate([], page_count=5, diversity_ratio=0.2)
    low_div_big = static_gate([], page_count=6, diversity_ratio=0.2)
    assert low_div_small.score == 1.0, "N < 6: no diversity penalty"
    assert low_div_big.score == round(1.0 - (0.45 - 0.2) * 0.40, 4)


def test_visual_gate_veto_beats_perfect_vlm():
    """Deterministic telemetry holds one-vote veto: VLM 5.0 everywhere +
    one overlapping pair on one page -> gate FAILS."""
    pages = _good_pages(4)
    pages[2]["estimated_overlap_pairs"] = 2
    res = visual_gate(pages)
    assert not res.passed, "VLM 5.0 + overlap 2 -> gate fails (one-vote veto)"
    veto = {a.assertion_id for a in res.assertions if not a.passed}
    assert "A_VIS_TELEMETRY_VETO" in veto
    assert res.failed_slide_defects[0]["slide_id"] == "slide-2"
    assert any(
        "estimated_overlap_pairs=2" in ins for ins in res.failed_slide_defects[0]["instructions"]
    )


def test_visual_gate_weakest_link_drags_deck_score():
    pages = _good_pages(4)
    pages[3]["min_rendered_font_pt"] = 9.0
    res = visual_gate(pages)
    assert not res.passed
    ids = {a.assertion_id for a in res.assertions if not a.passed}
    assert "A_VIS_TELEMETRY_VETO" in ids
    assert res.score < 0.95, "0.25 weight on min_k drags the deck score below the mean"
    instructions = [ins for d in res.failed_slide_defects for ins in d["instructions"]]
    assert any("min_rendered_font_pt=9.0" in ins for ins in instructions), "actionable patcher text"


def test_visual_gate_single_broken_page_drops_score_below_floor():
    pages = _good_pages(1)
    pages[0]["estimated_overlap_pairs"] = 1
    pages[0]["min_rendered_font_pt"] = 9.0
    res = visual_gate(pages)
    assert not res.passed
    ids = {a.assertion_id for a in res.assertions if not a.passed}
    assert "A_VIS_SCORE_FLOOR" in ids, "single broken page drags deck below the floor"


def test_visual_gate_clean_deck_passes():
    res = visual_gate(_good_pages(6))
    assert res.passed and res.score == 1.0
    assert res.failed_slide_defects == []


def test_visual_gate_critical_vlm_defect_fails():
    pages = _good_pages(2)
    pages[1]["vlm"]["text_truncated"] = True
    res = visual_gate(pages)
    assert not res.passed
    assert any(
        "text_truncated" in ins for d in res.failed_slide_defects for ins in d["instructions"]
    )


def test_deck_harness_gate_composite_and_overall_pass():
    research_in = {
        "facets_required": 3,
        "facets_satisfied": 3,
        "citations": GOOD_CITATIONS,
        "inline_refs": ["arxiv.org/abs/2401.12345"],
        "quant_metrics": 3,
    }
    static_in = {"findings": [], "page_count": 4, "diversity_ratio": 1.0}
    res = deck_harness_gate(research_in, static_in, _good_pages(4))
    assert res.harness_score == 1.0
    assert res.passed
    pages = _good_pages(4)
    pages[0]["margin_violation"] = True
    blocked = deck_harness_gate(research_in, static_in, pages)
    assert not blocked.passed, "visual veto fails the composite gate"
    assert blocked.harness_score < 1.0


def test_gate_input_validation():
    with pytest.raises(GateInputError):
        GatePolicyConfig(route_mode="yolo")
    with pytest.raises(GateInputError):
        research_gate(
            facets_required=0, facets_satisfied=0, citations=[], inline_refs=[], quant_metrics=0
        )
    with pytest.raises(GateInputError):
        static_gate([{"code": "BAD_CODE", "slide_id": "s1"}], page_count=1)
    with pytest.raises(GateInputError):
        visual_gate([])
