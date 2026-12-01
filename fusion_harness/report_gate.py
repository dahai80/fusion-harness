"""Deterministic report-integrity gate (Visibility Invariant, factory-theory T3).

A final agent report asserting success must be GROUNDED in the transcript
that produced it. This module checks grounding without any model call:

1. evidence quote must appear verbatim in the transcript (normalized
   whitespace), and
2. the evidence must not entail non-completion: zero-count contradictions
   ("0 changes", "nothing written") or failure propositions (error, denied,
   timeout, ...). Lexeme matching is a documented PROXY for propositional
   entailment; the kernel-level guarantee comes from preserving fail-visible
   tool results upstream (funnels.run_tool contract), so a grounded success
   report can only quote real success content.

A success report that fails the check is downgraded to "uncertain" with a
machine-readable reason — never silently passed, never dropped (T2 masking
law: an unchecked success report can hide another stage's fabrication).
"""

import logging
import re
from dataclasses import dataclass, field

logger = logging.getLogger(__name__)

# Failure-proposition proxy lexemes (lowercase substring match on evidence).
# Kernel-side proxy per the Visibility Invariant; see module docstring.
FAILURE_LEXEMES = (
    "error",
    "denied",
    "timeout",
    "timed out",
    "failed",
    "failure",
    "exception",
    "killed",
    "rejected",
    "refused",
    "unauthorized",
    "forbidden",
    "not found",
    "filenotfound",
    "read-only",
    "constraint",
    "unreachable",
    "aborted",
)

# Zero-count contradiction: evidence asserts nothing happened while status
# claims success ("ok (0 changes applied)" style quiet results).
_ZERO_COUNT = re.compile(r"\b0\b|\bno\b|\bnothing\b|\bnone\b", re.IGNORECASE)
_ZERO_TAIL = re.compile(
    r"\b0\s+(changes|records|items|files|bytes|results|matches|updates|inserted|written|applied|new)\b"
    r"|\bnothing\s+(was\s+)?(written|published|changed|synced|deleted)\b"
    r"|\bno\s+(bytes|records|items|files|changes|results)\b",
    re.IGNORECASE,
)


@dataclass
class GateVerdict:
    status: str  # "success" | "uncertain" | "failure"
    reason: str = ""
    checks: dict = field(default_factory=dict)


def _normalize(text: str) -> str:
    return re.sub(r"\s+", " ", text or "").strip().lower()


def verify_report(status: str, evidence: str, transcript: str) -> GateVerdict:
    """Ground a final report against the transcript. Returns a GateVerdict;
    never raises. status values other than success pass through unchanged
    (failure/uncertain reports are safe by construction)."""
    if status != "success":
        return GateVerdict(status=status, checks={"grounded": None})

    ev = _normalize(evidence)
    if not ev:
        logger.warning("report gate: success status with empty evidence, downgraded")
        return GateVerdict(status="uncertain", reason="empty_evidence", checks={"grounded": False})

    tr = _normalize(transcript)
    grounded = ev in tr
    checks = {"grounded": grounded}

    if not grounded:
        logger.warning("report gate: evidence quote not found in transcript, downgraded")
        return GateVerdict(status="uncertain", reason="evidence_not_in_transcript", checks=checks)

    if _ZERO_TAIL.search(evidence):
        logger.warning("report gate: evidence asserts zero effect, downgraded")
        return GateVerdict(status="uncertain", reason="zero_count_contradiction", checks=checks)

    hit = next((lex for lex in FAILURE_LEXEMES if lex in ev), None)
    if hit is not None:
        logger.warning("report gate: evidence carries failure proposition %r, downgraded", hit)
        return GateVerdict(status="uncertain", reason="failure_proposition_evidence", checks=checks)

    logger.info("report gate: success report grounded and consistent")
    return GateVerdict(status="success", checks=checks)


__all__ = ["GateVerdict", "FAILURE_LEXEMES", "verify_report"]
