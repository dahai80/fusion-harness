# Zero-dependency JSONL trace writer for the self-improving data flywheel.
# Every agent trace record is routed at write time by provenance taint:
# records carrying tainted external input or permission denials land in
# quarantine/ and never enter the standard training corpus (traces/).
# fcntl.flock keeps concurrent agent writers on one host safe without a
# lock server; each line is a single compact JSON object.

from __future__ import annotations

import fcntl
import json
import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

TRACES_DIRNAME = "traces"
QUARANTINE_DIRNAME = "quarantine"


class TraceEmitter:
    def __init__(self, root_dir: str | Path = "~/.fusion/flywheel"):
        self.root = Path(root_dir).expanduser()
        self.traces_dir = self.root / TRACES_DIRNAME
        self.quarantine_dir = self.root / QUARANTINE_DIRNAME
        self.traces_dir.mkdir(parents=True, exist_ok=True)
        self.quarantine_dir.mkdir(parents=True, exist_ok=True)
        self.stats = {"emitted": 0, "quarantined": 0}

    def is_quarantined(self, record: dict[str, Any]) -> bool:
        # Taint isolation: traces with untrusted external input or any
        # permission-denied event are excluded from the training stream.
        provenance = record.get("provenance", {})
        if not isinstance(provenance, dict):
            return True
        if bool(provenance.get("has_tainted_input", False)):
            return True
        try:
            denied = int(provenance.get("permission_denied_count", 0) or 0)
        except (TypeError, ValueError):
            return True
        return denied > 0

    def _target_file(self, record: dict[str, Any]) -> Path:
        day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        if self.is_quarantined(record):
            self.stats["quarantined"] += 1
            return self.quarantine_dir / f"{day}.jsonl"
        self.stats["emitted"] += 1
        return self.traces_dir / f"{day}.jsonl"

    def emit(self, record: dict[str, Any]) -> Path:
        target = self._target_file(record)
        line = json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n"
        with open(target, "a", encoding="utf-8") as f:
            fcntl.flock(f.fileno(), fcntl.LOCK_EX)
            try:
                f.write(line)
                f.flush()
            finally:
                fcntl.flock(f.fileno(), fcntl.LOCK_UN)
        if target.parent == self.quarantine_dir:
            logger.info(
                "trace_emitter: quarantined record (tainted input or permission denial) -> %s",
                target.name,
            )
        else:
            logger.debug("trace_emitter: emitted record -> %s", target.name)
        return target
