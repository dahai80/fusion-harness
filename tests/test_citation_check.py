"""Issue #327 tests: citation fact-check — real passes, hallucinated blocked,
fuzzy matching, fail-closed pool."""

import pytest

from fusion_harness.citation_check import (
    CitationCheckError,
    CitationRecord,
    verify_citation,
    verify_citation_pool,
)

FAKE_DB = {
    "arxiv:2401.12345": {
        "title": "Attention Is All You Need",
        "authors": ["Vaswani", "Shazeer"],
        "year": 2017,
    },
    "doi:10.1000/xyz": {"title": "Deep Learning for NLP", "authors": ["Goodfellow"], "year": 2016},
}


def _lookup(source_id):
    return FAKE_DB.get(source_id)


def test_real_citation_passes():
    rec = CitationRecord("R1", "Attention Is All You Need", ["Vaswani"], 2017, "arxiv:2401.12345")
    result = verify_citation(rec, _lookup)
    assert result.verified


def test_hallucinated_arxiv_id_blocked():
    rec = CitationRecord("R2", "Fake Paper", ["Nobody"], 2025, "arxiv:9999.99999")
    result = verify_citation(rec, _lookup)
    assert not result.verified and "hallucination" in result.reason


def test_title_mismatch_blocked():
    rec = CitationRecord("R1", "Completely Different Title", ["Vaswani"], 2017, "arxiv:2401.12345")
    result = verify_citation(rec, _lookup)
    assert not result.verified and "title mismatch" in result.reason


def test_author_mismatch_blocked():
    rec = CitationRecord(
        "R1", "Attention Is All You Need", ["WrongAuthor"], 2017, "arxiv:2401.12345"
    )
    result = verify_citation(rec, _lookup)
    assert not result.verified and "author mismatch" in result.reason


def test_year_mismatch_blocked():
    rec = CitationRecord("R1", "Attention Is All You Need", ["Vaswani"], 2020, "arxiv:2401.12345")
    result = verify_citation(rec, _lookup)
    assert not result.verified and "year mismatch" in result.reason


def test_missing_source_id_blocked():
    rec = CitationRecord("R1", "Some Paper", [], 0, "")
    result = verify_citation(rec, _lookup)
    assert not result.verified and "missing source_id" in result.reason


def test_pool_all_real_passes():
    pool = [
        CitationRecord("R1", "Attention Is All You Need", ["Vaswani"], 2017, "arxiv:2401.12345"),
        CitationRecord("R2", "Deep Learning for NLP", ["Goodfellow"], 2016, "doi:10.1000/xyz"),
    ]
    report = verify_citation_pool(pool, _lookup)
    assert report.passed and report.pass_rate == 1.0


def test_pool_fail_closed_on_one_fake():
    pool = [
        CitationRecord("R1", "Attention Is All You Need", ["Vaswani"], 2017, "arxiv:2401.12345"),
        CitationRecord("R2", "Hallucinated", ["Ghost"], 2025, "arxiv:0000.00000"),
    ]
    report = verify_citation_pool(pool, _lookup)
    assert not report.passed, "fail-closed: one fake fails the whole pool"
    assert report.pass_rate == 0.5
    assert any(not r.verified for r in report.results)


def test_pool_cap_and_empty_validation():
    pool = [CitationRecord("R%d" % i, "t", [], 0, "arxiv:2401.12345") for i in range(13)]
    with pytest.raises(CitationCheckError):
        verify_citation_pool(pool, _lookup)
    with pytest.raises(CitationCheckError):
        verify_citation_pool([], _lookup)


def test_fuzzy_title_allows_minor_rewording():
    rec = CitationRecord("R1", "Attention is all you need!", ["Vaswani"], 2017, "arxiv:2401.12345")
    result = verify_citation(rec, _lookup)
    assert result.verified, "punctuation/case variations tolerated"


def test_partial_record_metadata_fails_closed():
    rec = CitationRecord("R1", "", [], 0, "arxiv:2401.12345")
    result = verify_citation(rec, _lookup)
    assert not result.verified and "missing metadata" in result.reason


def test_partial_lookup_metadata_fails_closed():
    rec = CitationRecord("R1", "Attention Is All You Need", ["Vaswani"], 2017, "arxiv:partial")
    result = verify_citation(rec, lambda sid: {"title": "Attention Is All You Need"})
    assert not result.verified and "partial metadata" in result.reason


def test_malformed_year_fails_closed_not_crash():
    rec = CitationRecord("R1", "Attention Is All You Need", ["Vaswani"], "20x7", "arxiv:2401.12345")
    result = verify_citation(rec, _lookup)
    assert not result.verified and "year" in result.reason
