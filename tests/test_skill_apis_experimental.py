import logging


from fusion_harness.skill_coverage import CoverageLedger
from fusion_harness.skill_retrieval import SkillRetriever


def test_skill_retriever_construction_warns_experimental(caplog):
    library = [{"id": "s1", "title": "t", "body": "b"}]

    with caplog.at_level(logging.WARNING, logger="fusion_harness.skill_retrieval"):
        SkillRetriever(library=library)

    assert any(
        "experimental" in r.message and "SkillRetriever" in r.message
        for r in caplog.records
    ), [r.message for r in caplog.records]


def test_coverage_ledger_construction_warns_experimental(caplog):
    with caplog.at_level(logging.WARNING, logger="fusion_harness.skill_coverage"):
        CoverageLedger()

    assert any(
        "experimental" in r.message and "CoverageLedger" in r.message
        for r in caplog.records
    ), [r.message for r in caplog.records]


def test_skill_retriever_still_functions_after_warning():
    library = [{"id": "s1", "title": "t", "body": "b"}]
    retriever = SkillRetriever(library=library)

    assert retriever._library == library
    assert retriever.last_injection_audit is None
