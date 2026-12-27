"""Self-HPO moving search set + re-search gate.

Self-HPO's operational rule: re-search harness configuration after
every policy change, against a MOVING search set — the failing-case
library, not a frozen fixture list. This module provides the two
deterministic pieces around the existing `evolve_prompt` loop:

- `FailingCaseLibrary`: recurrence-tracked failing-case keys ranked by
  (recurrence, recency), age-prunable, persisted atomically. Feed
  `refresh()` output into `evolve_prompt(fixtures=...)`.
- `ReSearchGate`: fingerprint bookkeeping — `mark_policy_change`
  invalidates the last accepted search; `is_stale` is the deterministic
  trigger deciding WHEN to re-run it.

No model calls, stdlib only.
"""

from __future__ import annotations

import json
import logging
import os
import time
from typing import List, Optional, Tuple

logger = logging.getLogger(__name__)

_LIBRARY_SCHEMA = 1
_GATE_SCHEMA = 1


class FailingCaseLibrary:
    def __init__(self, path: Optional[str] = None, clock=None) -> None:
        self.path = path
        self._clock = clock or time.time
        self._cases: dict = {}
        if path:
            self._load()

    def _load(self) -> None:
        if not os.path.exists(self.path):
            return
        with open(self.path, "r", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    data = json.loads(line)
                    if int(data.get("schema_version", 0)) != _LIBRARY_SCHEMA:
                        logger.error(
                            "failing-case library: skipping foreign schema_version %r",
                            data.get("schema_version"),
                        )
                        continue
                    self._cases[str(data["key"])] = {
                        "recurrence": int(data["recurrence"]),
                        "last_seen": float(data["last_seen"]),
                    }
                except (json.JSONDecodeError, KeyError, TypeError, ValueError) as exc:
                    logger.error("failing-case library: skipping corrupt line: %s", exc)
        logger.info("failing-case library loaded path=%s cases=%d", self.path, len(self._cases))

    def _save(self) -> None:
        if not self.path:
            return
        parent = os.path.dirname(os.path.abspath(self.path))
        if parent:
            os.makedirs(parent, exist_ok=True)
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            for key, entry in sorted(self._cases.items()):
                fh.write(
                    json.dumps(
                        {
                            "schema_version": _LIBRARY_SCHEMA,
                            "key": key,
                            "recurrence": entry["recurrence"],
                            "last_seen": entry["last_seen"],
                        },
                        ensure_ascii=False,
                        sort_keys=True,
                    )
                    + "\n"
                )
        os.replace(tmp, self.path)

    def update(self, keys: List[str]) -> None:
        now = self._clock()
        for key in keys:
            if not key or not str(key).strip():
                raise ValueError("failing-case key required")
            entry = self._cases.get(key)
            if entry is None:
                self._cases[key] = {"recurrence": 1, "last_seen": now}
            else:
                entry["recurrence"] += 1
                entry["last_seen"] = now
        if keys:
            self._save()
            logger.info("failing-case library updated new_size=%d", len(self._cases))

    def recurrence(self, key: str) -> int:
        entry = self._cases.get(key)
        return int(entry["recurrence"]) if entry else 0

    def refresh(self, limit: int = 20) -> List[Tuple[str, dict]]:
        # The moving search set: worst cases first (most recurring, then
        # most recent). Ties resolve deterministically by key.
        if limit < 1:
            raise ValueError("limit must be >= 1")
        ranked = sorted(
            self._cases.items(),
            key=lambda item: (-item[1]["recurrence"], -item[1]["last_seen"], item[0]),
        )
        return [(key, dict(entry)) for key, entry in ranked[:limit]]

    def prune(self, max_age_s: float) -> int:
        # Cases unseen for max_age_s are presumed fixed or obsolete.
        if max_age_s < 0:
            raise ValueError("max_age_s must be >= 0")
        cutoff = self._clock() - max_age_s
        stale = [k for k, e in self._cases.items() if e["last_seen"] < cutoff]
        for key in stale:
            del self._cases[key]
        if stale:
            self._save()
            logger.info("failing-case library pruned removed=%d", len(stale))
        return len(stale)

    def clear(self, key: str) -> bool:
        if key in self._cases:
            del self._cases[key]
            self._save()
            logger.info("failing-case cleared key=%r", key[:60])
            return True
        return False


class ReSearchGate:
    def __init__(self, path: Optional[str] = None, clock=None) -> None:
        self.path = path
        self._clock = clock or time.time
        self._state = {"last_searched": None, "pending_policy": None}
        if path:
            self._load()

    def _load(self) -> None:
        if not os.path.exists(self.path):
            return
        try:
            with open(self.path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
            if int(data.get("schema_version", 0)) != _GATE_SCHEMA:
                logger.error(
                    "re-search gate: foreign schema_version %r", data.get("schema_version")
                )
                return
            self._state = {
                "last_searched": data.get("last_searched"),
                "pending_policy": data.get("pending_policy"),
            }
        except (json.JSONDecodeError, OSError, ValueError) as exc:
            logger.error("re-search gate: corrupt state file ignored: %s", exc)

    def _save(self) -> None:
        if not self.path:
            return
        parent = os.path.dirname(os.path.abspath(self.path))
        if parent:
            os.makedirs(parent, exist_ok=True)
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(
                {"schema_version": _GATE_SCHEMA, **self._state},
                fh,
                ensure_ascii=False,
                sort_keys=True,
            )
        os.replace(tmp, self.path)

    def mark_searched(self, fingerprint: str) -> None:
        fp = str(fingerprint).strip()
        if not fp:
            raise ValueError("fingerprint required")
        self._state["last_searched"] = fp
        self._state["pending_policy"] = None
        self._save()
        logger.info("re-search gate: search recorded fp=%s", fp[:32])

    def mark_policy_change(self, fingerprint: str) -> None:
        fp = str(fingerprint).strip()
        if not fp:
            raise ValueError("fingerprint required")
        self._state["pending_policy"] = fp
        self._save()
        logger.info("re-search gate: policy change recorded fp=%s", fp[:32])

    def is_stale(self, current_fingerprint: str) -> bool:
        # Stale when no search was ever recorded, when the current
        # fingerprint differs from the last searched one (the policy
        # moved), or when a policy change is pending re-search.
        fp = str(current_fingerprint or "").strip()
        if not fp:
            return True
        if self._state["pending_policy"] is not None:
            return True
        last = self._state["last_searched"]
        return last is None or last != fp

    def last_searched_fingerprint(self) -> Optional[str]:
        return self._state["last_searched"]
