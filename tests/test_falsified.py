import json

import pytest

from fusion_harness.falsified import FalsifiedLedger, hypothesis_fingerprint
from fusion_harness.golden_seeds import GoldenSeedError, load_golden_seeds


def test_fingerprint_encoding_is_injective():
    left = hypothesis_fingerprint("a\x00b", "c", "d")
    right = hypothesis_fingerprint("a", "b\x00c", "d")
    assert left != right


def test_torn_line_is_quarantined_and_valid_entries_survive(tmp_path):
    path = tmp_path / "falsified.jsonl"
    first = {"fingerprint": "known", "reason": "gate", "ts": 1.0}
    path.write_text(json.dumps(first) + "\n{broken\n", encoding="utf-8")
    ledger = FalsifiedLedger(str(path))
    assert ledger.seen("known")
    assert not ledger.seen("unknown")
    assert ledger.corrupt_lines == 1
    assert len(list(tmp_path.glob("falsified.jsonl.corrupt-*"))) == 1


def test_append_failure_rolls_back_memory(tmp_path, monkeypatch):
    import builtins

    path = tmp_path / "falsified.jsonl"
    ledger = FalsifiedLedger(str(path))
    real_open = builtins.open

    def fail_open(file, mode="r", *args, **kwargs):
        if str(file) == str(path) and "a" in mode:
            raise OSError("disk full")
        return real_open(file, mode, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", fail_open)
    with pytest.raises(OSError, match="disk full"):
        ledger.add("new", reason="failed")
    assert not ledger.seen("new")
    assert ledger.entries == []


def test_corrupt_golden_seed_uses_documented_error(tmp_path):
    path = tmp_path / "seeds.json"
    path.write_text("{broken", encoding="utf-8")
    with pytest.raises(GoldenSeedError, match="invalid JSON"):
        load_golden_seeds(str(path))
