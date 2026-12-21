"""Issue #419: durable state writes flush + fsync + atomic replace."""

import json
import os

import pytest

from fusion_harness.artifact_scan import ArtifactQuarantine
from fusion_harness.compaction_archive import CompactionArchive
from fusion_harness.human_gate import HumanGate
from fusion_harness.team_runtime import TeamRuntime


@pytest.fixture
def fsync_calls(monkeypatch):
    calls = []
    real_fsync = os.fsync

    def tracking_fsync(fd):
        calls.append(fd)
        return real_fsync(fd)

    monkeypatch.setattr(os, "fsync", tracking_fsync)
    return calls


def test_human_gate_ask_fsyncs_state(tmp_path, fsync_calls):
    gate = HumanGate(str(tmp_path))
    gate.ask("s1", "what next?", requester="lead")
    assert fsync_calls, "human gate state write must fsync"
    assert not os.path.exists(str(tmp_path / "questions.json.tmp"))


def test_artifact_quarantine_add_fsyncs(tmp_path, fsync_calls):
    q = ArtifactQuarantine(str(tmp_path / "q.json"))
    q.add(_report(), "preview text")
    assert fsync_calls, "quarantine write must fsync"
    assert json.loads(open(str(tmp_path / "q.json"), encoding="utf-8").read())


def test_compaction_archive_append_fsyncs_new_and_append(tmp_path, fsync_calls):
    arch = CompactionArchive(str(tmp_path / "arc.jsonl"))
    arch.append([{"role": "user", "content": "hi"}])
    first = len(fsync_calls)
    assert first, "new-file write must fsync"
    arch.append([{"role": "user", "content": "again"}])
    assert len(fsync_calls) > first, "append write must fsync too"


def test_team_runtime_inbox_persist_fsyncs(tmp_path, fsync_calls):
    rt = TeamRuntime.__new__(TeamRuntime)
    rt.state_dir = str(tmp_path)
    rt._inboxes = {"alice": [{"id": 1}]}
    assert rt._persist_inbox("alice") is True
    assert fsync_calls, "inbox write must fsync"


def _report():
    from fusion_harness.artifact_scan import ScanReport

    return ScanReport(
        clean=True,
        source="unit-test",
        findings=[],
    )
