"""Citation fact-check job (issue #327, office v1.4-final ch.11).

GATE_RESEARCH enforces citations >= 5 but does not verify they are REAL —
a hallucinated arXiv ID passes the current gate. This job verifies each
citation pool entry against source APIs (arXiv / Crossref / Semantic
Scholar) via an INJECTED lookup callable (network is the caller's
concern; this module is deterministic and offline-testable).

Fail-closed: any entry whose lookup returns not-found or whose metadata
mismatches (title/authors/year beyond fuzzy threshold) marks the pool
as failed — GATE_RESEARCH must not proceed to PLANNING_AST.

Pure stdlib. Telemetry: citation_verification_pass_rate per job.
"""

import logging
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional

logger = logging.getLogger(__name__)

MAX_POOL_SIZE = 12
TITLE_SIMILARITY_FLOOR = 0.60


class CitationCheckError(Exception):
    pass


@dataclass
class CitationRecord:
    ref_id: str
    title: str = ""
    authors: List[str] = field(default_factory=list)
    year: int = 0
    source_id: str = ""


@dataclass
class VerificationResult:
    ref_id: str
    verified: bool
    reason: str = ""


@dataclass
class PoolVerificationReport:
    pass_rate: float
    verified_count: int
    total: int
    passed: bool
    results: List[VerificationResult] = field(default_factory=list)


def _normalize(text: str) -> str:
    return " ".join((text or "").lower().split())


def _title_similarity(a: str, b: str) -> float:
    """Token-overlap Jaccard similarity (deterministic, offline)."""
    ta = set(_normalize(a).split())
    tb = set(_normalize(b).split())
    if not ta or not tb:
        return 0.0
    return len(ta & tb) / len(ta | tb)


def _authors_match(expected: List[str], actual: List[str]) -> bool:
    """Author list match: every expected surname appears in actual."""
    actual_norm = [_normalize(a) for a in actual]
    for author in expected:
        surname = _normalize(author).split()[-1] if author else ""
        if surname and not any(surname in a for a in actual_norm):
            return False
    return True


def verify_citation(
    record: CitationRecord,
    lookup: Callable[[str], Optional[Dict[str, Any]]],
) -> VerificationResult:
    """Verify one citation against the source API via `lookup(source_id)`
    returning {title, authors, year} or None when not found. Fail-closed:
    incomplete metadata on EITHER side, or an unparseable year, is a
    verification failure, never a silent pass (issue #438)."""
    if not record.source_id:
        return VerificationResult(record.ref_id, False, "missing source_id")
    missing = [
        name
        for name, value in (
            ("title", record.title),
            ("authors", record.authors),
            ("year", record.year),
        )
        if not value
    ]
    if missing:
        return VerificationResult(record.ref_id, False, "missing metadata: %s" % ", ".join(missing))
    found = lookup(record.source_id)
    if found is None:
        return VerificationResult(
            record.ref_id, False, "source API returned not-found (possible hallucination)"
        )
    partial = [name for name in ("title", "authors", "year") if not found.get(name)]
    if partial:
        return VerificationResult(
            record.ref_id, False, "source API returned partial metadata: %s" % ", ".join(partial)
        )
    title_sim = _title_similarity(record.title, found.get("title", ""))
    if title_sim < TITLE_SIMILARITY_FLOOR:
        return VerificationResult(
            record.ref_id,
            False,
            "title mismatch (similarity %.2f < %.2f)" % (title_sim, TITLE_SIMILARITY_FLOOR),
        )
    if not _authors_match(record.authors, found.get("authors", [])):
        return VerificationResult(record.ref_id, False, "author mismatch")
    try:
        record_year = int(record.year)
        found_year = int(found["year"])
    except (TypeError, ValueError) as exc:
        return VerificationResult(record.ref_id, False, "malformed year: %s" % exc)
    if record_year != found_year:
        return VerificationResult(
            record.ref_id, False, "year mismatch: %d vs %d" % (record_year, found_year)
        )
    return VerificationResult(record.ref_id, True)


def verify_citation_pool(
    pool: List[CitationRecord],
    lookup: Callable[[str], Optional[Dict[str, Any]]],
) -> PoolVerificationReport:
    """Verify the whole R1..Rk pool (cap 12). Fail-closed: any unverified
    entry fails the pool. Returns pass_rate telemetry + per-ref results."""
    if len(pool) > MAX_POOL_SIZE:
        raise CitationCheckError("citation pool exceeds cap of %d" % MAX_POOL_SIZE)
    if not pool:
        raise CitationCheckError("citation pool is empty")
    results = [verify_citation(r, lookup) for r in pool]
    verified = sum(1 for r in results if r.verified)
    pass_rate = verified / len(pool)
    passed = verified == len(pool)
    if not passed:
        failed = [r.ref_id for r in results if not r.verified]
        logger.warning("citation verification FAILED for %s", failed)
    return PoolVerificationReport(
        pass_rate=round(pass_rate, 4),
        verified_count=verified,
        total=len(pool),
        passed=passed,
        results=results,
    )
