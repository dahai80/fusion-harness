"""Late-step decision-time availability eval (issue #254, arXiv 2611.10240).

Retention rate is not decision-time availability: information retained in
the store can still be absent from the context the decision actually saw.
Probes compact the decision-time prefix, not the final store. Deterministic,
zero model calls.
"""

import logging
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from bench.compaction_eval import compacted_text, run_availability_eval  # noqa: E402
from fusion_harness.compactor import Compactor, CompactionConfig  # noqa: E402

logging.getLogger().setLevel(logging.CRITICAL)


def _trajectory():
    return {
        "name": "availability-basic",
        "messages": [
            {"role": "user", "content": "API_TOKEN=sk-test-123 is required for deploys"},
            {"role": "assistant", "content": "noted, deploying"},
            {"role": "user", "content": "rollback plan: revert to v1.2.3 if health check fails"},
            {"role": "assistant", "content": "rollback noted"},
            {"role": "user", "content": "deploy now"},
        ],
        "checkpoints": [
            {"turn": 3, "id": "deploy-decision", "needles": ["sk-test-123"]},
            {"turn": 5, "id": "rollback-decision", "needles": ["v1\\.2\\.3"]},
        ],
    }


def _compactor(**kwargs):
    return Compactor(CompactionConfig(**kwargs))


def test_available_information_scores_full_rate():
    result = run_availability_eval(_trajectory(), _compactor(keep_recent_rounds=8))
    assert result["probes"] == 2
    assert result["availability_rate"] == 1.0
    assert result["missed"] == []


def test_evicted_information_fails_decision_time_probe():
    class _TailOnlyCompactor:
        def compact(self, messages, level="warning"):
            return messages[-1:]

    traj = _trajectory()
    result = run_availability_eval(traj, _TailOnlyCompactor())
    assert result["probes"] == 2
    assert result["availability_rate"] == 0.0
    assert result["missed"], "evicted tokens must be reported as decision-time misses"
    full_text = compacted_text(traj["messages"])
    assert "sk-test-123" in full_text and "v1.2.3" in full_text


def test_per_level_breakdown_reported():
    traj = _trajectory()
    traj["levels"] = ["warning", "error"]
    result = run_availability_eval(traj, _compactor(keep_recent_rounds=8))
    assert set(result["per_level"]) == {"warning", "error"}
    assert result["probes"] == 4
    for entry in result["missed"]:
        assert set(entry) == {"turn", "id", "needle", "level"}


def test_no_checkpoints_is_neutral():
    traj = _trajectory()
    traj["checkpoints"] = []
    result = run_availability_eval(traj, _compactor())
    assert result["probes"] == 0
    assert result["availability_rate"] == 1.0


def test_per_checkpoint_records_level_verdicts():
    result = run_availability_eval(_trajectory(), _compactor(keep_recent_rounds=8))
    cps = {cp["id"]: cp for cp in result["per_checkpoint"]}
    assert cps["deploy-decision"]["available"]["warning"] is True
    assert cps["rollback-decision"]["available"]["warning"] is True
