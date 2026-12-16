"""Issue #329 tests: golden seed corpus migration + loader."""

import pytest

from fusion_harness.golden_seeds import GoldenSeedError, load_golden_seeds


def test_load_migrated_corpus_20_seeds():
    seed_set = load_golden_seeds()
    assert len(seed_set.seeds) == 20, "20 golden seeds migrated from fusion-site"
    assert seed_set.sha256, "content SHA locked for run reports"
    ids = seed_set.seed_ids()
    assert "seed-01-rsi-zh" in ids
    assert len(set(ids)) == 20, "unique seed ids"


def test_seed_structure_required_keys():
    seed_set = load_golden_seeds()
    for seed in seed_set.seeds:
        assert seed["id"] and seed["prompt"] and seed["artifact_kind"]
        assert seed["artifact_kind"] in ("pptx", "docx", "pdf", "xlsx", "md")


def test_missing_corpus_raises():
    with pytest.raises(GoldenSeedError):
        load_golden_seeds("/tmp/nonexistent-seeds.json")


def test_sha_deterministic():
    a = load_golden_seeds()
    b = load_golden_seeds()
    assert a.sha256 == b.sha256, "same corpus -> same SHA (zero drift)"
