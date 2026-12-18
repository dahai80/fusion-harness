def test_model_call_meta_privacy_ban_is_recursive_issue_371():
    import pytest

    from fusion_harness.trajectory import TrajectoryRecord, TrajectorySchemaError

    with pytest.raises(TrajectorySchemaError):
        TrajectoryRecord(
            run_id="r",
            node_id="n",
            event="model_call_meta",
            payload={"model": "m", "tokens": 10, "meta": {"prompt": "SECRET PROMPT TEXT"}},
        )
    with pytest.raises(TrajectorySchemaError):
        TrajectoryRecord(
            run_id="r",
            node_id="n",
            event="model_call_meta",
            payload={"outer": [{"messages": [{"role": "user"}]}]},
        )
    ok = TrajectoryRecord(
        run_id="r", node_id="n", event="model_call_meta", payload={"model": "m", "tokens": 3}
    )
    assert ok.to_json()


def test_legacy_non_numeric_ts_skips_not_crashes_issue_371():
    import json as _json
    import tempfile

    from fusion_harness.trajectory import TrajectoryReader

    with tempfile.TemporaryDirectory() as td:
        path = td + "/t.jsonl"
        legacy = {
            "ts": "abc",
            "execution_id": "e1",
            "member": "worker",
            "event": "think",
            "payload": {"tokens": 1},
        }
        good = {"run_id": "r2", "node_id": "n2", "event": "tool_call", "payload": {}}
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(_json.dumps(legacy) + "\n")
            fh.write(_json.dumps(good) + "\n")
        recs = TrajectoryReader(path, skip_corrupt=True).read_all()
        assert len(recs) == 2
        assert recs[0].ts > 0, "wall-clock stamped for unusable legacy ts"
