"""Static harness-audit: detect stale anti-patterns in harness text
artifacts (skills, playbooks, system-prompt fragments, runbooks).

Motivation: Anthropic's engineering guidance "Unhobbling agent harnesses"
(2026-12) documents nine anti-patterns in three classes that accumulate in
harnesses as models improve — patches for shortcomings the model no longer
has, prescriptions of how to solve problems, and hiding of resource
signals. Their measurement: deleting >80% of Claude Code's system prompt
across two model generations with no eval drop; an audited production
harness cut cost ~23% while accuracy rose 99.1% -> 99.9%.

This module is the deterministic, stdlib-only first pass of that audit:
rule-based scan of text artifacts with line-level findings and fix hints.
It flags candidates for human review; it does not rewrite anything.
Known limitation, stated plainly: prose patterns are heuristic. Expect
false positives on legitimately strict runbooks (e.g. safety-critical
checklists that really do require re-verification) — severity and fix
hints are advisory, findings are not verdicts.

Run: python -m fusion_harness.harness_audit PATH [PATH ...] -> JSON
report on stdout. Exit code is always 0 when the report is produced
(findings are advisory); file-read errors are reported in "errors".
"""

import json
import logging
import re
import sys
from dataclasses import dataclass
from typing import Dict, List, Optional

logger = logging.getLogger(__name__)

MAX_INPUT_CHARS = 262144

# Severity: "high" = near-certain stale patch (verification rituals),
# "medium" = plausible over-constraint (procedure mandates), "low" =
# advisory (resource-signal suppression may be intentional for UX).
_RULES = [
    {
        "rule_id": "A1_verification_ritual",
        "severity": "high",
        "fix_hint": (
            "Modern models self-check unprompted; remove the ritual or "
            "replace with a concrete artifact check (e.g. run the test suite)."
        ),
        "patterns": [
            r"double[- ]check your work",
            r"check your work before",
            r"review your work (again|before|to be sure)",
            r"re[- ]read your (changes|work|output)",
            r"verify your work before",
            r"(仔细|再)检查(一?遍|你的?)",
        ],
    },
    {
        "rule_id": "A2_step_cadence_review",
        "severity": "medium",
        "fix_hint": (
            "Per-step mandatory review adds tokens without adding signal "
            "unless a checkable artifact exists; require evidence, not cadence."
        ),
        "patterns": [
            r"after (each|every) (step|tool call|action), (please )?"
            r"(re[- ]?)?(check|review|verify|inspect)",
            r"(check|review|verify) after (each|every) (step|tool call|action)",
        ],
    },
    {
        "rule_id": "B1_rigid_procedure",
        "severity": "medium",
        "fix_hint": (
            "Prescribing the exact route caps the model on tasks where a "
            "better route exists; state the outcome and constraints instead."
        ),
        "patterns": [
            r"always follow these (exact )?steps",
            r"follow these exact steps",
            r"you must (always )?(use|follow) the following (exact )?(steps|procedure)",
        ],
    },
    {
        "rule_id": "C1_resource_signal_hiding",
        "severity": "low",
        "fix_hint": (
            "Hiding budget/context signals distorts the model's own "
            "planning; if the concern is UX, filter at the presentation "
            "layer, not in the harness."
        ),
        "patterns": [
            r"(never|do not|don't) (mention|tell the user (about )?|surface)"
            r"[^.\n]{0,40}(token|context|cost|budget)",
            r"(不要?|禁止?)(向用户)?(提到?|提及?|透露?)[^.\n]{0,20}"
            r"(token|上下文|成本|预算)",
        ],
    },
]

_COMPILED = [(rule, [re.compile(p, re.IGNORECASE) for p in rule["patterns"]]) for rule in _RULES]


@dataclass
class Finding:
    rule_id: str
    severity: str
    line: int
    snippet: str
    fix_hint: str

    def as_dict(self) -> Dict[str, object]:
        return {
            "rule_id": self.rule_id,
            "severity": self.severity,
            "line": self.line,
            "snippet": self.snippet,
            "fix_hint": self.fix_hint,
        }


def audit_text(text: str, source: str = "") -> List[Finding]:
    if not text:
        return []
    if len(text) > MAX_INPUT_CHARS:
        logger.info(
            "harness audit truncated subject len=%d cap=%d source=%s",
            len(text),
            MAX_INPUT_CHARS,
            source,
        )
        text = text[:MAX_INPUT_CHARS]
    findings: List[Finding] = []
    for lineno, line in enumerate(text.splitlines(), start=1):
        for rule, compiled_list in _COMPILED:
            for compiled in compiled_list:
                m = compiled.search(line)
                if m is None:
                    continue
                findings.append(
                    Finding(
                        rule_id=rule["rule_id"],
                        severity=rule["severity"],
                        line=lineno,
                        snippet=line.strip()[:160],
                        fix_hint=rule["fix_hint"],
                    )
                )
                break
    return findings


def audit_paths(paths: List[str]) -> Dict[str, object]:
    findings: Dict[str, List[Dict[str, object]]] = {}
    errors: List[str] = []
    files_scanned = 0
    for raw in paths:
        try:
            with open(raw, "r", encoding="utf-8", errors="replace") as fh:
                text = fh.read()
        except OSError as exc:
            logger.warning("harness audit cannot read %s: %s", raw, exc)
            errors.append("%s: %s" % (raw, exc))
            continue
        files_scanned += 1
        found = audit_text(text, source=raw)
        if found:
            findings[raw] = [f.as_dict() for f in found]
    report = {
        "files_scanned": files_scanned,
        "findings": findings,
        "errors": errors,
        "summary": summary_counts({"findings": findings, "files_scanned": files_scanned}),
    }
    return report


def summary_counts(report: Dict[str, object]) -> Dict[str, int]:
    per_file = report.get("findings", {}) or {}
    total = sum(len(v) for v in per_file.values()) if isinstance(per_file, dict) else 0
    files_with = sum(1 for v in per_file.values() if v) if isinstance(per_file, dict) else 0
    scanned = report.get("files_scanned", 0)
    if isinstance(scanned, dict):
        scanned = scanned.get("files_scanned", 0)
    return {
        "findings": total,
        "files_with_findings": files_with,
        "files_scanned": scanned if isinstance(scanned, int) else 0,
    }


def main(argv: Optional[List[str]] = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if not args:
        print(json.dumps({"error": "usage: harness_audit PATH [PATH ...]"}))
        return 2
    logging.basicConfig(level=logging.WARNING)
    report = audit_paths(args)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
