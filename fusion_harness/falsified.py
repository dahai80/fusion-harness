"""Falsified-hypothesis ledger: negative-asset blacklist for evolution loops.

A measured refutation (gate rollback, anchor violation, cost violation) is
compounding capital: recording the hypothesis fingerprint prevents the loop
from re-proposing and re-paying for the same refuted mutation. An
UNMEASURABLE round (invalid environment, underpowered n) is never recorded —
the hypothesis keeps its right to re-run. Pure stdlib (repo constraint).
"""

import hashlib
import json
import logging
import time
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)


def hypothesis_fingerprint(component: str, incumbent: str, candidate: str) -> str:
    """Deterministic identity of an evolution hypothesis: what is being
    changed (component), from what (incumbent prompt), to what (candidate
    prompt). SHA-256 over NUL-joined fields — prompts may contain any
    separator characters."""
    payload = "\x00".join([component, incumbent, candidate])
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


class FalsifiedLedger:
    """Append-only jsonl ledger of falsified hypothesis fingerprints.
    In-memory set plus optional on-disk persistence; reload via a fresh
    instance on the same path."""

    def __init__(self, path: Optional[str] = None) -> None:
        self._path = path
        self._seen = set()
        self._entries: List[Dict[str, Any]] = []
        if path:
            try:
                with open(path, "r", encoding="utf-8") as fh:
                    for line in fh:
                        line = line.strip()
                        if not line:
                            continue
                        row = json.loads(line)
                        self._seen.add(row["fingerprint"])
                        self._entries.append(row)
            except FileNotFoundError:
                logger.info("falsified-ledger: no existing ledger at %s", path)

    def seen(self, fingerprint: str) -> bool:
        return fingerprint in self._seen

    def add(
        self,
        fingerprint: str,
        reason: str = "unspecified",
        **fields: Any,
    ) -> None:
        if self.seen(fingerprint):
            return
        row: Dict[str, Any] = {
            "fingerprint": fingerprint,
            "reason": reason,
            "ts": time.time(),
        }
        row.update(fields)
        self._seen.add(fingerprint)
        self._entries.append(row)
        if self._path:
            with open(self._path, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(row, sort_keys=True) + "\n")
        logger.info("falsified-ledger: recorded %s (reason=%s)", fingerprint[:12], reason)

    @property
    def entries(self) -> List[Dict[str, Any]]:
        return list(self._entries)
