"""Regression tests for issues #464/#465/#466/#471."""

import json
from types import SimpleNamespace

from fusion_harness import SkillRetriever, label_instruction
from fusion_harness.cache_discipline import compaction_placement_report
from fusion_harness.trajectory import TrajectoryReader


def _library():
    return [
        {
            "schema_version": 2,
            "skill_id": "s1",
            "tools": ["grep"],
            "chain": [],
            "success_count": 1,
            "task_ids": ["t1"],
            "evidence": [],
            "example_rollout_id": "r1",
            "admission": {},
        },
        {
            "schema_version": 2,
            "skill_id": "s2",
            "tools": ["doc_create"],
            "chain": [],
            "success_count": 2,
            "task_ids": ["t2"],
            "evidence": [],
            "example_rollout_id": "r2",
            "admission": {},
        },
    ]


def test_issue_464_max_skills_zero_returns_empty():
    # max_skills=0 must mean "inject no skills" — the cap is checked
    # before append, and non-positive caps short-circuit to [].
    for cap in (0, -1):
        retriever = SkillRetriever(library=_library(), max_skills=cap)
        assert retriever.retrieve(task_id="t1") == []
        assert retriever.inject(task_id="t1") == ""


def test_issue_465_label_instruction_generator_input_matches_list():
    # Issue #465: records is Iterable — consuming it twice silently
    # loses action evidence for one-shot iterators and mislabels
    # follow as not-follow.
    text = "search the corpus with grep"
    record = SimpleNamespace(
        event="tool_call",
        payload={"tool": "grep", "command": text, "output": "matched"},
    )
    instruction = {"instruction_id": "i1", "text": text, "tool": "grep"}

    def gen():
        yield record

    as_list = label_instruction(instruction, [record])
    as_gen = label_instruction(instruction, gen())
    assert as_list == "follow"
    assert as_gen == "follow"


LEGACY_LINE = json.dumps(
    {
        "ts": 1700000000.0,
        "event": "workflow_start",
        "execution_id": "exec_1",
        "workflow_id": "wf_1",
        "workflow_name": "demo",
        "session_id": "s1",
        "trace_id": "",
        "node_id": "",
        "node_name": "",
        "status": "",
        "error": None,
        "is_error": False,
        "data": {},
    }
)


def test_issue_466_skip_corrupt_survives_studio_bad_timestamp(tmp_path):
    # Issue #466: a studio-shaped line with a non-numeric timestamp
    # raises a bare ValueError from int() outside TrajectorySchemaError
    # handling — one bad line aborts the whole mixed-pool read even
    # with skip_corrupt=True.
    studio_bad = json.dumps(
        {
            "trace_id": "run-1",
            "agent_id": "alpha",
            "token_usage": {},
            "events": [
                {"type": "model_call", "timestamp": "not-a-number", "detail": "x"},
                {"type": "tool_result", "timestamp": 1700000001000, "detail": "y"},
            ],
        }
    )
    path = tmp_path / "pool.jsonl"
    path.write_text("\n".join([LEGACY_LINE, studio_bad, LEGACY_LINE]) + "\n", encoding="utf-8")
    reader = TrajectoryReader(str(path), skip_corrupt=True)
    records = reader.read_all()
    # The studio line no longer aborts the read: its unusable timestamp
    # coerces to 0 (#371 semantics) and both its events are read — 2
    # legacy + 2 studio events, nothing skipped.
    assert len(records) == 4
    assert reader.skipped == 0
    studio_records = [r for r in records if r.run_id == "run-1"]
    assert len(studio_records) == 2


def test_issue_471_rebuilt_dict_key_order_still_flags_mid_prefix_rewrite():
    # Issue #471: the verbatim-splice check used str(m), which is
    # dict-insertion-order sensitive. A compactor that preserves an
    # original message verbatim but rebuilds the dict with flipped key
    # order must still be flagged as a mid-prefix rewrite.
    before = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "u1"},
        {"role": "assistant", "content": "a1"},
        {"role": "user", "content": "u2"},
        {"role": "assistant", "content": "a2"},
    ]
    after = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "summary of u1/a1/u2/a2"},
        {"content": "u2", "role": "user"},
    ]
    report = compaction_placement_report(before, after)
    assert report["mid_prefix_rewrite"] is True
    assert report["suffix_local"] is False
    assert report["cache_ok"] is False

    # Control: the identical-dict case stays flagged too.
    control_after = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "summary of u1/a1/u2/a2"},
        before[3],
    ]
    control = compaction_placement_report(before, control_after)
    assert control["mid_prefix_rewrite"] is True
