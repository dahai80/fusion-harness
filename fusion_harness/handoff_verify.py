"""Handoff verification: replay the sender's permission ledger (issue #53).

arXiv 2611.06545: when one agent hands off to another, the receiver
replays the sender's permission ledger against the claims in the
handoff payload — guards against handoff hallucination (sender claiming
actions it never performed or was denied). A mismatch surfaces as a
verification failure, never a silent accept. Ledger segments ride the
existing handoff transport (SpawnBrief.metadata / message payloads);
no new transport. The engine records every evaluate() outcome, so an
honest handoff costs only the replay pass.
"""

import hashlib
import hmac
import json
import logging
import time
from dataclasses import dataclass, field

logger = logging.getLogger(__name__)


class HandoffVerifyError(ValueError):
    """Malformed ledger or claims."""


@dataclass
class HandoffVerification:
    ok: bool
    failures: list = field(default_factory=list)
    checked: int = 0

    def report(self) -> dict:
        return {"ok": self.ok, "checked": self.checked, "failures": self.failures}


def verify_handoff(claims: list, ledger: list) -> HandoffVerification:
    """Replay claims against the sender's ledger segment.

    claims: [{"tool": "..."}] — actions the sender says it performed.
    ledger: [{"tool": "...", "decision": "allow"|"deny"|"ask", ...}].
    A claim passes only if the ledger records an ALLOW for that tool.
    Absent = fabricated; deny/ask = unauthorized. Both fail loudly.
    """
    if not isinstance(claims, list) or not isinstance(ledger, list):
        raise HandoffVerifyError("claims and ledger must be lists")
    allowed: dict = {}
    for entry in ledger:
        if not isinstance(entry, dict) or not entry.get("tool"):
            raise HandoffVerifyError("ledger entry missing 'tool'")
        if entry.get("decision") == "allow":
            allowed[entry["tool"]] = True
    out = HandoffVerification(ok=True)
    for claim in claims:
        if not isinstance(claim, dict) or not claim.get("tool"):
            raise HandoffVerifyError("claim missing 'tool'")
        tool = claim["tool"]
        out.checked += 1
        if tool not in allowed:
            recorded = any(e.get("tool") == tool for e in ledger)
            reason = "denied" if recorded else "not recorded"
            out.ok = False
            out.failures.append({"tool": tool, "reason": reason})
            logger.warning("handoff claim rejected tool=%s reason=%s", tool, reason)
    if out.ok:
        logger.info("handoff verified claims=%d", out.checked)
    return out


def ledger_for_transport(ledger: list) -> dict:
    """Wrap a ledger segment for the handoff payload (metadata field)."""
    return {"permission_ledger": list(ledger or [])}


def claims_for_transport(claims: list) -> dict:
    return {"handoff_claims": list(claims or [])}


def _canonical(obj) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode(
        "utf-8"
    )


def _envelope_mac(envelope: dict, key) -> str:
    payload = {
        "ledger": envelope.get("ledger"),
        "sender": envelope.get("sender", ""),
        "issued_at": envelope.get("issued_at", 0),
    }
    key_bytes = key.encode("utf-8") if isinstance(key, str) else bytes(key)
    return hmac.new(key_bytes, _canonical(payload), hashlib.sha256).hexdigest()


def seal_ledger(ledger: list, key, sender: str = "") -> dict:
    """Wrap a ledger segment in an HMAC-SHA256 integrity envelope so a
    receiver can verify provenance independently of the brief's editable
    metadata (issue #405: a caller-forged ledger must not verify)."""
    envelope = {
        "algorithm": "hmac-sha256",
        "ledger": list(ledger or []),
        "sender": str(sender or ""),
        "issued_at": time.time(),
    }
    envelope["mac"] = _envelope_mac(envelope, key)
    return envelope


def open_ledger(envelope, key) -> list:
    """Verify a sealed ledger envelope; returns the ledger on success,
    raises HandoffVerifyError on tampering or malformed input."""
    if not isinstance(envelope, dict) or "ledger" not in envelope or "mac" not in envelope:
        raise HandoffVerifyError("malformed ledger envelope")
    expected = _envelope_mac(envelope, key)
    if not hmac.compare_digest(expected, str(envelope.get("mac", ""))):
        logger.warning("ledger envelope integrity check failed — possible forgery")
        raise HandoffVerifyError("ledger envelope integrity check failed")
    ledger = envelope["ledger"]
    if not isinstance(ledger, list):
        raise HandoffVerifyError("ledger envelope must carry a list")
    return ledger


def verify_spawn_brief(brief, ledger_key=None) -> HandoffVerification:
    """Receiver side for SpawnBrief-style metadata: both the ledger and
    the claims ride in brief.metadata; missing either is a failure, not
    a silent accept. Issue #405: with a ledger_key wired, the ledger must
    arrive inside an integrity-sealed envelope (seal_ledger) — an
    unsealed or tampered ledger fails closed instead of trusting
    caller-authored metadata."""
    metadata = getattr(brief, "metadata", None) or {}
    claims = metadata.get("handoff_claims")
    if ledger_key is not None:
        envelope = metadata.get("permission_ledger_sealed")
        if envelope is None:
            logger.warning("sealed ledger required but missing — verification fails")
            return HandoffVerification(ok=False, failures=[{"reason": "missing sealed ledger"}])
        try:
            ledger = open_ledger(envelope, ledger_key)
        except HandoffVerifyError as exc:
            return HandoffVerification(ok=False, failures=[{"reason": str(exc)}])
        if claims is None:
            logger.warning("handoff payload missing ledger or claims — verification fails")
            return HandoffVerification(ok=False, failures=[{"reason": "missing ledger or claims"}])
        return verify_handoff(claims, ledger)
    ledger = metadata.get("permission_ledger")
    if ledger is None or claims is None:
        logger.warning("handoff payload missing ledger or claims — verification fails")
        return HandoffVerification(ok=False, failures=[{"reason": "missing ledger or claims"}])
    return verify_handoff(claims, ledger)


__all__ = [
    "HandoffVerifyError",
    "HandoffVerification",
    "claims_for_transport",
    "ledger_for_transport",
    "open_ledger",
    "seal_ledger",
    "verify_handoff",
    "verify_spawn_brief",
]
