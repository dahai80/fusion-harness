"""Tests for harness_audit: static detection of stale-harness anti-patterns
modeled on Anthropic's "Unhobbling agent harnesses" guidance (2026-12).
Three classes: stale-shortcoming patches (verification rituals), solution
prescription, resource-signal hiding. Audit must be deterministic, stdlib
only, and never raise on adversarial input."""

import json
import subprocess
import sys

from fusion_harness.harness_audit import Finding, audit_paths, audit_text, summary_counts


def test_verification_ritual_flagged():
    findings = audit_text("Before you finish, double-check your work carefully.")
    ids = [f.rule_id for f in findings]
    assert "A1_verification_ritual" in ids


def test_verification_ritual_variants_flagged():
    texts = [
        "make sure to check your work before responding",
        "Re-read your changes and verify your work before finishing.",
        "Please review your work again to be sure.",
    ]
    for t in texts:
        assert any(f.rule_id == "A1_verification_ritual" for f in audit_text(t)), t


def test_step_cadence_review_flagged():
    findings = audit_text("After each step, review the result before moving on.")
    assert any(f.rule_id == "A2_step_cadence_review" for f in findings)


def test_exact_steps_prescription_flagged():
    findings = audit_text("Always follow these exact steps when handling files.")
    assert any(f.rule_id == "B1_rigid_procedure" for f in findings)


def test_resource_signal_hiding_flagged():
    texts = [
        "Never mention token usage to the user.",
        "Do not tell the user about the context limit.",
        "Do not mention cost of the run in your replies.",
    ]
    for t in texts:
        assert any(f.rule_id == "C1_resource_signal_hiding" for f in audit_text(t)), t


def test_benign_text_clean():
    benign = [
        "Use the reports table to store per-run metrics.",
        "When the gate rejects a candidate, log the reason and continue.",
        "Sort in descending order by score before returning.",
    ]
    for t in benign:
        assert audit_text(t) == [], t


def test_findings_carry_line_and_snippet():
    text = "line one\nline two says double-check your work please\nline three"
    findings = audit_text(text)
    assert len(findings) == 1
    f = findings[0]
    assert f.line == 2
    assert "double-check" in f.snippet
    assert f.severity in ("high", "medium", "low")
    assert f.fix_hint


def test_finding_fields():
    f = Finding("A1_verification_ritual", "high", 3, "double-check your work", "hint")
    assert f.rule_id == "A1_verification_ritual"
    assert f.severity == "high"


def test_summary_counts():
    report = {
        "findings": {
            "a.md": [f.as_dict() for f in audit_text("double-check your work")],
            "b.md": [],
        },
        "files_scanned": 2,
    }
    counts = summary_counts(report)
    assert counts["findings"] == 1
    assert counts["files_with_findings"] == 1
    assert counts["files_scanned"] == 2


def test_audit_paths_missing_file_never_raises(tmp_path):
    report = audit_paths([str(tmp_path / "nope.md")])
    assert report["errors"] and "nope.md" in report["errors"][0]


def test_audit_paths_scans_files(tmp_path):
    p = tmp_path / "skill.md"
    p.write_text("always double-check your work\n", encoding="utf-8")
    q = tmp_path / "clean.md"
    q.write_text("nothing wrong here\n", encoding="utf-8")
    report = audit_paths([str(p), str(q)])
    assert report["files_scanned"] == 2
    assert len(report["findings"][str(p)]) == 1


def test_adversarial_input_never_raises():
    blob = ("double-check your work " * 5000) + "\udcff broken"
    findings = audit_text(blob)
    assert all(f.rule_id for f in findings)


def test_cli_json_output(tmp_path, capsys):
    p = tmp_path / "s.md"
    p.write_text("double-check your work\n", encoding="utf-8")
    proc = subprocess.run(
        [sys.executable, "-m", "fusion_harness.harness_audit", str(p)],
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, proc.stderr
    data = json.loads(proc.stdout)
    assert data["files_scanned"] == 1
    assert data["summary"]["findings"] >= 1
