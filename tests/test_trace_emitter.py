import json
import threading
from datetime import datetime, timezone

import pytest

from fusion_harness import TraceEmitter


@pytest.fixture
def emitter(tmp_path):
    return TraceEmitter(root_dir=tmp_path / "flywheel")


def _day_name():
    return datetime.now(timezone.utc).strftime("%Y-%m-%d") + ".jsonl"


def test_clean_record_goes_to_traces(emitter):
    path = emitter.emit({"session_id": "s1", "steps": 3})
    assert path == emitter.traces_dir / _day_name()
    assert path.exists()
    rec = json.loads(path.read_text(encoding="utf-8").strip())
    assert rec["session_id"] == "s1"
    assert emitter.stats == {"emitted": 1, "quarantined": 0}


def test_tainted_input_quarantined(emitter):
    path = emitter.emit(
        {
            "session_id": "s2",
            "provenance": {"has_tainted_input": True, "permission_denied_count": 0},
        }
    )
    assert path == emitter.quarantine_dir / _day_name()
    assert not (emitter.traces_dir / _day_name()).exists()
    assert emitter.stats == {"emitted": 0, "quarantined": 1}


def test_permission_denial_quarantined(emitter):
    path = emitter.emit(
        {
            "session_id": "s3",
            "provenance": {"has_tainted_input": False, "permission_denied_count": 2},
        }
    )
    assert path.parent == emitter.quarantine_dir


def test_missing_provenance_goes_to_traces(emitter):
    path = emitter.emit({"session_id": "s4"})
    assert path.parent == emitter.traces_dir


def test_non_dict_provenance_quarantined(emitter):
    path = emitter.emit({"session_id": "s5", "provenance": "garbage"})
    assert path.parent == emitter.quarantine_dir


def test_non_int_denied_count_quarantined(emitter):
    path = emitter.emit({"session_id": "s6", "provenance": {"permission_denied_count": "many"}})
    assert path.parent == emitter.quarantine_dir


def test_zero_denials_not_quarantined(emitter):
    path = emitter.emit(
        {
            "session_id": "s7",
            "provenance": {"has_tainted_input": False, "permission_denied_count": 0},
        }
    )
    assert path.parent == emitter.traces_dir


def test_jsonl_compact_and_utf8(emitter):
    emitter.emit({"session_id": "s8", "text": "中文 content", "ok": True})
    raw = (emitter.traces_dir / _day_name()).read_text(encoding="utf-8")
    assert raw.endswith("\n")
    assert ", " not in raw and '": ' not in raw
    rec = json.loads(raw)
    assert rec["text"] == "中文 content"


def test_appends_across_emits(emitter):
    emitter.emit({"n": 1})
    emitter.emit({"n": 2})
    lines = (emitter.traces_dir / _day_name()).read_text(encoding="utf-8").splitlines()
    assert [json.loads(line)["n"] for line in lines] == [1, 2]


def test_concurrent_writers_no_corruption(emitter):
    def worker(base):
        for i in range(25):
            emitter.emit({"worker": base, "i": i})

    threads = [threading.Thread(target=worker, args=(t,)) for t in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    lines = (emitter.traces_dir / _day_name()).read_text(encoding="utf-8").splitlines()
    assert len(lines) == 200
    parsed = [json.loads(line) for line in lines]
    assert sum(1 for p in parsed if p["worker"] < 8) == 200


def test_is_quarantined_predicate(emitter):
    assert emitter.is_quarantined({"provenance": {"has_tainted_input": True}})
    assert not emitter.is_quarantined({"provenance": {}})
    # no provenance block = unclassified, routes to traces like emit() does
    assert not emitter.is_quarantined({})


def test_custom_root_expands_home():
    e = TraceEmitter(root_dir="~/fusion-trace-emitter-test")
    try:
        assert e.root.is_absolute()
        assert e.traces_dir.exists() and e.quarantine_dir.exists()
    finally:
        import shutil

        shutil.rmtree(e.root, ignore_errors=True)
