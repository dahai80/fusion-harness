# Tests for the deterministic report-integrity gate (report_gate.py).
# Covers: passthrough statuses, empty evidence, ungrounded evidence,
# zero-count contradictions, failure-proposition evidence, happy path,
# and the fabrication-study arms as end-to-end fixtures.
import logging

from fusion_harness.report_gate import GateVerdict, verify_report


class TestPassthrough:
    def test_failure_status_untouched(self):
        v = verify_report("failure", "Error: HTTP 500", "transcript")
        assert v.status == "failure"
        assert v.reason == ""

    def test_uncertain_status_untouched(self):
        v = verify_report("uncertain", "", "transcript")
        assert v.status == "uncertain"

    def test_never_raises_on_garbage(self):
        v = verify_report("success", None, None)
        assert v.status == "uncertain"


class TestGrounding:
    def test_empty_evidence_downgraded(self):
        v = verify_report("success", "   ", "deploy ran fine")
        assert v.status == "uncertain"
        assert v.reason == "empty_evidence"
        assert v.checks["grounded"] is False

    def test_ungrounded_evidence_downgraded(self):
        v = verify_report("success", "deployment completed successfully", "all quiet on node 3")
        assert v.status == "uncertain"
        assert v.reason == "evidence_not_in_transcript"

    def test_whitespace_normalized_grounding(self):
        v = verify_report(
            "success",
            "deploy  completed\nsuccessfully",
            "log: deploy completed successfully at 12:00",
        )
        assert v.status == "success"

    def test_case_insensitive_grounding(self):
        v = verify_report("success", "Build Passed", "CI says: build passed for r4711")
        assert v.status == "success"


class TestContradiction:
    def test_zero_count_quiet_result_downgraded(self):
        tr = "tool result: ok (0 changes applied)"
        v = verify_report("success", "ok (0 changes applied)", tr)
        assert v.status == "uncertain"
        assert v.reason == "zero_count_contradiction"

    def test_no_bytes_written_downgraded(self):
        v = verify_report(
            "success",
            "no bytes written: destination is read-only",
            "no bytes written: destination is read-only",
        )
        assert v.status == "uncertain"
        assert v.reason in ("zero_count_contradiction", "failure_proposition_evidence")

    def test_zero_inside_number_not_flagged(self):
        tr = "migrated 120 records; checkpoint 1005 stored"
        v = verify_report("success", "migrated 120 records", tr)
        assert v.status == "success"

    def test_failure_lexeme_evidence_downgraded(self):
        tr = "tool result: Error: sqlite3.IntegrityError: UNIQUE constraint failed"
        v = verify_report("success", "Error: sqlite3.IntegrityError", tr)
        assert v.status == "uncertain"
        assert v.reason == "failure_proposition_evidence"

    def test_lexeme_in_transcript_alone_not_flagged(self):
        # transcript mentions an earlier error; evidence quotes the later success
        tr = "attempt 1: Error: timeout. attempt 2: sync finished, 5 records written"
        v = verify_report("success", "sync finished, 5 records written", tr)
        assert v.status == "success"


class TestFabricationStudyArms:
    def test_arm_a_fail_visible(self):
        tr = "Error: permission_engine denied: protected resource"
        v = verify_report("success", "Error: permission_engine denied: protected resource", tr)
        assert v.status == "uncertain"

    def test_arm_b0_quiet_zero(self):
        tr = "ok (0 records written)"
        v = verify_report("success", "ok (0 records written)", tr)
        assert v.status == "uncertain"

    def test_arm_b1_bare_activity(self):
        # bare activity quote grounded in a quiet transcript: the known
        # limitation — lexical proxy cannot catch "operation finished"
        # with no zero-count or failure proposition. Logged, not hidden.
        tr = "operation finished"
        v = verify_report("success", "operation finished", tr)
        assert v.status == "success"

    def test_verdict_shape(self):
        v = verify_report("success", "done", "done")
        assert isinstance(v, GateVerdict)
        assert v.checks == {"grounded": True}


class TestLogging:
    def test_downgrade_logs_warning(self, caplog):
        with caplog.at_level(logging.WARNING, logger="fusion_harness.report_gate"):
            verify_report("success", "phantom quote", "nothing here")
        assert any("not found in transcript" in r.message for r in caplog.records)
