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
    prompt). SHA-256 over netstring-encoded fields — length prefixes make
    the encoding injective even when prompts contain NUL or delimiter
    characters."""
    parts = []
    for field_value in (component, incumbent, candidate):
        encoded = field_value.encode("utf-8")
        parts.append(b"%d:%s," % (len(encoded), encoded))
    return hashlib.sha256(b"".join(parts)).hexdigest()


class FalsifiedLedger:
    """Append-only jsonl ledger of falsified hypothesis fingerprints.
    In-memory set plus optional on-disk persistence; reload via a fresh
    instance on the same path."""

    def __init__(self, path: Optional[str] = None) -> None:
        self._path = path
        self._seen = set()
        self._entries: List[Dict[str, Any]] = []
        self.corrupt_lines = 0
        if path:
            self._load(path)

    def _load(self, path: str) -> None:
        try:
            with open(path, "r", encoding="utf-8") as fh:
                lines = fh.readlines()
        except FileNotFoundError:
            logger.info("falsified-ledger: no existing ledger at %s", path)
            return
        corrupt: List[str] = []
        for line in lines:
            line = line.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
                fingerprint = row["fingerprint"]
            except (json.JSONDecodeError, KeyError, TypeError):
                corrupt.append(line)
                logger.warning("falsified-ledger: corrupt line quarantined from %s", path)
                continue
            self._seen.add(fingerprint)
            self._entries.append(row)
        if corrupt:
            self.corrupt_lines = len(corrupt)
            quarantine_path = "%s.corrupt-%d" % (path, int(time.time()))
            with open(quarantine_path, "w", encoding="utf-8") as qh:
                qh.write("\n".join(corrupt) + "\n")
            logger.warning(
                "falsified-ledger: quarantined %d corrupt lines from %s to %s",
                len(corrupt),
                path,
                quarantine_path,
            )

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
        if self._path:
            with open(self._path, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(row, sort_keys=True) + "\n")
        self._seen.add(fingerprint)
        self._entries.append(row)
        logger.info("falsified-ledger: recorded %s (reason=%s)", fingerprint[:12], reason)

    @property
    def entries(self) -> List[Dict[str, Any]]:
        return list(self._entries)
