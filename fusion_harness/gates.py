"""Deck quality gates (issue #307, intelligent-office spec §gates).

Deterministic pass/fail for deck runs: GATE_RESEARCH / GATE_STATIC /
GATE_VISUAL over fusion-office compiler `diagnostics` + `visual_telemetry`.
Core principle: hard assertions decide pass/fail; continuous scores drive
cowork's high-water-mark rollback and marginal-gain stop-loss. Deterministic
pixel telemetry holds one-vote veto over VLM scores — a page with a single
overlapping element pair fails the visual gate no matter what a VLM claims.

Pure stdlib, deterministic, zero model calls.
"""

import logging
import math
import re
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

from fusion_harness.thresholds import (
    A_RES_FACET_COVERAGE,
    A_RES_MIN_CITATIONS,
    A_RES_SCORE_FLOOR,
    A_STAT_CONSECUTIVE_CAP,
    A_STAT_SCORE_FLOOR,
    A_VIS_SCORE_FLOOR,
    A_VIS_VLM_MEAN,
    A_VIS_VLM_PAGE,
)

logger = logging.getLogger(__name__)

ROUTE_MODES = ("deep_research", "direct_authoring")

A_RES_NO_DANGLING_REF = "A_RES_NO_DANGLING_REF"

ERROR_WEIGHTS = {
    "E_SCHEMA_INVALID": 0.40,
    "E_RENDER_OVERLAP": 0.35,
    "E_FONT_BELOW_FLOOR": 0.25,
    "E_TABLE_DIM_EXCEEDED": 0.25,
}
WARNING_WEIGHTS = {
    "W_MISSING_CITATION": 0.10,
    "W_CHAR_BUDGET_OVERFLOW": 0.08,
    "W_CONSECUTIVE_LAYOUT": 0.06,
    "W_LOW_DENSITY": 0.05,
}
DEEP_RESEARCH_WARNING_UPGRADES = {"W_MISSING_CITATION": 0.25}

CITATION_IDENTITY_RE = re.compile(
    r"(arxiv\.org|doi\.org|10\.\d{4,}/|https?://|\b(19|20)\d{2}\b)", re.IGNORECASE
)
QUANT_RE = re.compile(
    r"(\d+(\.\d+)?\s*%|\d+(\.\d+)?\s*[x×]\b|\d+\s*ms\b|\d+(\.\d+)?\s*s\b|p\s*[<=]\s*0?\.\d+|\b\d+(\.\d+)?\b\s*(fps|tok/s|qps))",
    re.IGNORECASE,
)
DIAGNOSTIC_CODE_RE = re.compile(r"^[EW]_[A-Z0-9_]{2,40}$")

VETO_OVERLAP = 0.50
VETO_MARGIN = 0.35
VETO_FONT = 0.35
VETO_WHITESPACE = 0.20
WHITESPACE_RANGE = (0.18, 0.68)
MIN_FONT_PT = 11.0
CRITICAL_VLM_DEFECTS = ("text_truncated", "element_occluded", "unreadable_contrast")


class GateInputError(Exception):
    pass


@dataclass
class AssertionRecord:
    assertion_id: str
    passed: bool
    severity: str
    actual: Any
    expected: str
    message: str = ""


@dataclass
class GatePolicyConfig:
    route_mode: str = "direct_authoring"
    res_min_citations: int = A_RES_MIN_CITATIONS
    res_facet_coverage: float = A_RES_FACET_COVERAGE
    res_score_floor: float = A_RES_SCORE_FLOOR
    stat_score_floor: float = A_STAT_SCORE_FLOOR
    vis_vlm_mean: float = A_VIS_VLM_MEAN
    vis_vlm_page: float = A_VIS_VLM_PAGE
    vis_score_floor: float = A_VIS_SCORE_FLOOR
    min_citations: int = 5
    min_metrics: int = 3

    def __post_init__(self) -> None:
        if self.route_mode not in ROUTE_MODES:
            raise GateInputError(
                "unknown route_mode %r; expected one of %s" % (self.route_mode, ROUTE_MODES)
            )


def _assert(
    records: List[AssertionRecord],
    aid: str,
    passed: bool,
    actual: Any,
    expected: str,
    message: str = "",
) -> None:
    records.append(AssertionRecord(aid, bool(passed), "hard", actual, expected, message))


@dataclass
class ResearchGateResult:
    score: float
    r_cov: float
    r_cit: float
    r_ground: float
    r_quant: float
    passed: bool
    assertions: List[AssertionRecord] = field(default_factory=list)
    gap_queries: List[str] = field(default_factory=list)


def research_gate(
    facets_required: int,
    facets_satisfied: int,
    citations: List[str],
    inline_refs: List[str],
    quant_metrics: int,
    config: Optional[GatePolicyConfig] = None,
    citation_lookup: Optional[Any] = None,
    citation_records: Optional[List[Any]] = None,
) -> ResearchGateResult:
    """GATE_RESEARCH: S_res = 0.35·R_cov + 0.30·R_cit + 0.20·R_ground + 0.15·R_quant.

    citations counts only entries with verifiable identity (arXiv id / DOI /
    URL / year+author). R_ground catches `[R9]` markers absent from the
    citation registry. Failed assertions emit targeted gap_queries for the
    missing facets only — never a full re-search."""
    config = config or GatePolicyConfig()
    if facets_required < 1:
        raise GateInputError("facets_required must be >= 1")
    if facets_satisfied < 0 or quant_metrics < 0:
        raise GateInputError("counts must be >= 0")
    r_cov = min(1.0, facets_satisfied / facets_required)
    valid_citations = [c for c in citations if CITATION_IDENTITY_RE.search(c or "")]
    r_cit = min(1.0, len(valid_citations) / max(1, config.min_citations))
    registry = {c.strip().lower() for c in citations}
    dangling = [r for r in inline_refs if r.strip().lower() not in registry]
    r_ground = 1.0 - len(dangling) / max(1, len(inline_refs))
    r_quant = min(1.0, quant_metrics / max(1, config.min_metrics))
    score = round(0.35 * r_cov + 0.30 * r_cit + 0.20 * r_ground + 0.15 * r_quant, 4)

    assertions: List[AssertionRecord] = []
    gap_queries: List[str] = []
    _assert(
        assertions,
        "A_RES_MIN_CITATIONS",
        len(valid_citations) >= config.res_min_citations,
        len(valid_citations),
        ">= %d verifiable citations" % config.res_min_citations,
    )
    _assert(
        assertions,
        A_RES_NO_DANGLING_REF,
        not dangling,
        len(dangling),
        "0 dangling inline refs",
        "dangling: %s" % dangling[:5],
    )
    _assert(
        assertions,
        "A_RES_FACET_COVERAGE",
        r_cov >= config.res_facet_coverage,
        r_cov,
        ">= %.2f" % config.res_facet_coverage,
    )
    _assert(
        assertions,
        "A_RES_SCORE_FLOOR",
        score >= config.res_score_floor,
        score,
        ">= %.2f" % config.res_score_floor,
    )
    for i in range(facets_satisfied, facets_required):
        gap_queries.append("missing analytical facet %d of %d required" % (i + 1, facets_required))
    # Issue #327: citation fact-check — when a lookup is wired, every pool
    # entry must verify against the source API; fail-closed.
    if citation_lookup is not None and citation_records is not None:
        from fusion_harness.citation_check import verify_citation_pool

        report = verify_citation_pool(citation_records, citation_lookup)
        _assert(
            assertions,
            "A_RES_CITATION_VERIFIED",
            report.passed,
            report.pass_rate,
            "all citations verified against source API",
            "unverified: %s" % [r.ref_id for r in report.results if not r.verified],
        )
    passed = all(a.passed for a in assertions)
    if not passed:
        logger.info(
            "GATE_RESEARCH failed score=%s assertions=%s",
            score,
            [a.assertion_id for a in assertions if not a.passed],
        )
    return ResearchGateResult(
        score, r_cov, r_cit, r_ground, r_quant, passed, assertions, gap_queries
    )


@dataclass
class StaticGateResult:
    score: float
    passed: bool
    assertions: List[AssertionRecord] = field(default_factory=list)
    blocking_slide_ids: List[str] = field(default_factory=list)
    worst_slides: List[Tuple[str, float]] = field(default_factory=list)


def static_gate(
    findings: List[Dict[str, Any]],
    page_count: int,
    diversity_ratio: float = 1.0,
    config: Optional[GatePolicyConfig] = None,
) -> StaticGateResult:
    """GATE_STATIC: S_stat = clamp[0,1](1 − Σw(d)/max(1, √N) − P_div).

    Page-count square-root normalization keeps long decks alive when warnings
    are scattered. In deep_research mode W_MISSING_CITATION upgrades to an
    Error at weight 0.25. Failed A_STAT_ZERO_ERRORS returns blocking_slide_ids;
    failed A_STAT_SCORE_FLOOR returns the top-3 worst slides for patching."""
    config = config or GatePolicyConfig()
    if page_count < 1:
        raise GateInputError("page_count must be >= 1")
    for f in findings:
        code = str(f.get("code", ""))
        if not DIAGNOSTIC_CODE_RE.match(code):
            raise GateInputError("diagnostic code %r does not match ^[EW]_[A-Z0-9_]{2,40}$" % code)
    weights = dict(WARNING_WEIGHTS)
    if config.route_mode == "deep_research":
        weights.update(DEEP_RESEARCH_WARNING_UPGRADES)
    total_weight = 0.0
    blocking: List[str] = []
    consecutive = 0
    penalty_denominator = max(1.0, math.sqrt(page_count))
    for f in findings:
        code = str(f.get("code", ""))
        slide = str(f.get("slide_id", ""))
        if code in ERROR_WEIGHTS:
            total_weight += ERROR_WEIGHTS[code]
            blocking.append(slide)
        elif code in weights:
            total_weight += weights[code]
            if code == "W_MISSING_CITATION" and config.route_mode == "deep_research":
                blocking.append(slide)
            if code == "W_CONSECUTIVE_LAYOUT":
                consecutive += 1
    p_div = max(0.0, 0.45 - diversity_ratio) * 0.40 if page_count >= 6 else 0.0
    score = round(min(1.0, max(0.0, 1.0 - total_weight / penalty_denominator - p_div)), 4)

    assertions: List[AssertionRecord] = []
    _assert(
        assertions,
        "A_STAT_ZERO_ERRORS",
        not blocking,
        len(blocking),
        "0 effective errors",
        "blocking slides: %s" % blocking[:10],
    )
    _assert(
        assertions,
        "A_STAT_CONSECUTIVE_CAP",
        consecutive <= A_STAT_CONSECUTIVE_CAP,
        consecutive,
        "<= %d" % A_STAT_CONSECUTIVE_CAP,
    )
    _assert(
        assertions,
        "A_STAT_SCORE_FLOOR",
        score >= config.stat_score_floor,
        score,
        ">= %.2f" % config.stat_score_floor,
    )
    passed = all(a.passed for a in assertions)
    worst: List[Tuple[str, float]] = []
    if not assertions[2].passed:
        per_slide: Dict[str, float] = {}
        for f in findings:
            code = str(f.get("code", ""))
            slide = str(f.get("slide_id", ""))
            w = ERROR_WEIGHTS.get(code) or weights.get(code) or 0.0
            per_slide[slide] = per_slide.get(slide, 0.0) + w
        worst = sorted(per_slide.items(), key=lambda kv: -kv[1])[:3]
        logger.info("GATE_STATIC failed score=%s worst=%s", score, worst)
    return StaticGateResult(score, passed, assertions, sorted(set(blocking)), worst)


def _page_telemetry_score(page: Dict[str, Any]) -> float:
    overlap = int(page.get("estimated_overlap_pairs", 0))
    margin = bool(page.get("margin_violation", False))
    font = float(page.get("min_rendered_font_pt", MIN_FONT_PT))
    ws = float(page.get("whitespace_ratio", 0.5))
    ws_bad = not (WHITESPACE_RANGE[0] <= ws <= WHITESPACE_RANGE[1])
    raw = (
        1.0
        - VETO_OVERLAP * (1 if overlap > 0 else 0)
        - VETO_MARGIN * (1 if margin else 0)
        - VETO_FONT * (1 if font < MIN_FONT_PT else 0)
        - VETO_WHITESPACE * (1 if ws_bad else 0)
    )
    return min(1.0, max(0.0, raw))


def _page_vlm_score(page: Dict[str, Any]) -> float:
    v = page.get("vlm") or {}
    raw = (
        0.35 * float(v.get("v_readability", 0))
        + 0.25 * float(v.get("v_hierarchy", 0))
        + 0.20 * float(v.get("v_alignment", 0))
        + 0.20 * float(v.get("v_density", 0))
    ) / 5.0
    return min(1.0, max(0.0, raw))


@dataclass
class VisualGateResult:
    score: float
    passed: bool
    per_page_scores: List[float] = field(default_factory=list)
    assertions: List[AssertionRecord] = field(default_factory=list)
    failed_slide_defects: List[Dict[str, Any]] = field(default_factory=list)


def visual_gate(
    pages: List[Dict[str, Any]], config: Optional[GatePolicyConfig] = None
) -> VisualGateResult:
    """GATE_VISUAL: per-page s_vis,k = 0.45·s_tel + 0.55·s_vlm; deck
    S_vis = 0.75·mean + 0.25·min (weakest link). Deterministic telemetry
    holds one-vote veto: any page with overlap > 0, margin violation,
    font < 11pt, or a critical VLM defect fails the gate regardless of the
    fused score. Failed assertions produce per-slide defect instructions
    consumed by the patcher."""
    config = config or GatePolicyConfig()
    if not pages:
        raise GateInputError("visual gate requires at least one page")
    per_page: List[float] = []
    defects: List[Dict[str, Any]] = []
    assertions: List[AssertionRecord] = []
    for idx, page in enumerate(pages):
        slide_id = str(page.get("slide_id", "slide-%d" % idx))
        s_tel = _page_telemetry_score(page)
        s_vlm = _page_vlm_score(page)
        per_page.append(round(0.45 * s_tel + 0.55 * s_vlm, 4))
        page_defects: List[str] = []
        overlap = int(page.get("estimated_overlap_pairs", 0))
        if overlap > 0:
            page_defects.append("estimated_overlap_pairs=%d (must be 0)" % overlap)
        if page.get("margin_violation", False):
            page_defects.append(
                "margin_violation=true (all elements must sit inside the safe margin)"
            )
        font = float(page.get("min_rendered_font_pt", MIN_FONT_PT))
        if font < MIN_FONT_PT:
            page_defects.append("min_rendered_font_pt=%.1f (must be >= %.1f)" % (font, MIN_FONT_PT))
        vlm = page.get("vlm") or {}
        for defect in CRITICAL_VLM_DEFECTS:
            if vlm.get(defect):
                page_defects.append("critical vlm defect: %s" % defect)
        vlm_mean_page = float(vlm.get("overall", 0.0)) or (
            0.35 * float(vlm.get("v_readability", 0))
            + 0.25 * float(vlm.get("v_hierarchy", 0))
            + 0.20 * float(vlm.get("v_alignment", 0))
            + 0.20 * float(vlm.get("v_density", 0))
        )
        if vlm_mean_page < config.vis_vlm_page:
            page_defects.append("vlm page score %.2f < %.2f" % (vlm_mean_page, config.vis_vlm_page))
        if page_defects:
            defects.append(
                {
                    "slide_id": slide_id,
                    "instructions": ["fix: %s" % d for d in page_defects],
                }
            )
    if per_page:
        mean_vlm = sum(_page_vlm_score(p) for p in pages) / len(pages) * 5.0
        _assert(
            assertions,
            "A_VIS_TELEMETRY_VETO",
            not defects,
            len(defects),
            "0 pages with telemetry/critical defects",
        )
        _assert(
            assertions,
            "A_VIS_VLM_MEAN",
            mean_vlm >= config.vis_vlm_mean,
            round(mean_vlm, 2),
            ">= %.1f" % config.vis_vlm_mean,
        )
        score = round(0.75 * (sum(per_page) / len(per_page)) + 0.25 * min(per_page), 4)
        _assert(
            assertions,
            "A_VIS_SCORE_FLOOR",
            score >= config.vis_score_floor,
            score,
            ">= %.2f" % config.vis_score_floor,
        )
    else:
        score = 0.0
    passed = all(a.passed for a in assertions)
    if not passed:
        logger.info(
            "GATE_VISUAL failed score=%s defects_on=%s", score, [d["slide_id"] for d in defects]
        )
    return VisualGateResult(score, passed, per_page, assertions, defects)


@dataclass
class DeckHarnessGateResult:
    harness_score: float
    research: ResearchGateResult
    static: StaticGateResult
    visual: VisualGateResult
    passed: bool


def deck_harness_gate(
    research_input: Dict[str, Any],
    static_input: Dict[str, Any],
    visual_pages: List[Dict[str, Any]],
    config: Optional[GatePolicyConfig] = None,
) -> DeckHarnessGateResult:
    """Composite harness score = 0.5·static_score + 0.5·visual_score (round 4).
    The research gate runs under its own floor; overall pass requires ALL
    three gates to pass."""
    config = config or GatePolicyConfig()
    research = research_gate(config=config, **research_input)
    static = static_gate(config=config, **static_input)
    visual = visual_gate(visual_pages, config)
    harness_score = round(0.5 * static.score + 0.5 * visual.score, 4)
    passed = research.passed and static.passed and visual.passed
    return DeckHarnessGateResult(harness_score, research, static, visual, passed)
