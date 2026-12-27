"""Self-distilled principle library (EvolveR, arXiv 2510.16079).

Deterministic half of EvolveR's library maintenance: per-principle
dynamic score with Laplace smoothing, s(p) = (successes + 1) /
(uses + 2), periodic pruning of low scorers, and normalized-text dedup.
Principle EXTRACTION from trajectories is a model decision and stays
upstream (the kernel keeps probabilistic decisions out of the control
plane) — callers record outcomes for principle texts they distilled;
this module owns the scoring, dedup, pruning, and persistence.
"""

from __future__ import annotations

import json
import logging
import os
import re
import time
from dataclasses import dataclass, field
from typing import List, Optional, Tuple

logger = logging.getLogger(__name__)

_SCHEMA_VERSION = 1


def _normalize(text: str) -> str:
    return re.sub(r"\s+", " ", text.strip().lower())


def laplace_score(successes: int, uses: int) -> float:
    if successes < 0 or uses < 0:
        raise ValueError("successes and uses must be >= 0")
    if successes > uses:
        raise ValueError("successes cannot exceed uses")
    return (successes + 1) / (uses + 2)


@dataclass
class Principle:
    name: str
    successes: int = 0
    uses: int = 0
    ts: float = 0.0
    meta: dict = field(default_factory=dict)


class PrincipleLibrary:
    def __init__(self, path: Optional[str] = None, clock=None) -> None:
        self.path = path
        self._clock = clock or time.time
        self._principles: dict = {}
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
                    if int(data.get("schema_version", 0)) != _SCHEMA_VERSION:
                        logger.error(
                            "principles: skipping line with schema_version %r",
                            data.get("schema_version"),
                        )
                        continue
                    principle = Principle(
                        name=str(data["name"]),
                        successes=int(data["successes"]),
                        uses=int(data["uses"]),
                        ts=float(data.get("ts", 0.0)),
                        meta=dict(data.get("meta") or {}),
                    )
                    self._principles[_normalize(principle.name)] = principle
                except (json.JSONDecodeError, KeyError, TypeError, ValueError) as exc:
                    logger.error("principles: skipping corrupt line: %s", exc)
        logger.info(
            "principle library loaded path=%s principles=%d",
            self.path,
            len(self._principles),
        )

    def _save(self) -> None:
        if not self.path:
            return
        parent = os.path.dirname(os.path.abspath(self.path))
        if parent:
            os.makedirs(parent, exist_ok=True)
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            for principle in self._principles.values():
                fh.write(
                    json.dumps(
                        {
                            "schema_version": _SCHEMA_VERSION,
                            "name": principle.name,
                            "successes": principle.successes,
                            "uses": principle.uses,
                            "ts": principle.ts,
                            "meta": principle.meta,
                        },
                        ensure_ascii=False,
                        sort_keys=True,
                    )
                    + "\n"
                )
        os.replace(tmp, self.path)

    def record(self, text: str, success: bool) -> None:
        if not text or not text.strip():
            raise ValueError("principle text required")
        key = _normalize(text)
        principle = self._principles.get(key)
        if principle is None:
            principle = Principle(name=text.strip(), ts=self._clock())
            self._principles[key] = principle
        principle.uses += 1
        if success:
            principle.successes += 1
        self._save()
        logger.info(
            "principle recorded uses=%d successes=%d score=%.3f name=%r",
            principle.uses,
            principle.successes,
            laplace_score(principle.successes, principle.uses),
            principle.name[:60],
        )

    def score(self, text: str) -> float:
        principle = self._principles.get(_normalize(text or ""))
        if principle is None:
            return laplace_score(0, 0)
        return laplace_score(principle.successes, principle.uses)

    def principles(self) -> List[Principle]:
        return list(self._principles.values())

    def prune(self, min_uses: int, min_score: float) -> int:
        # EvolveR prunes low scorers periodically; a principle younger
        # than min_uses keeps its prior (0.5) and is never pruned.
        if min_uses < 1:
            raise ValueError("min_uses must be >= 1")
        removed = 0
        for key, principle in list(self._principles.items()):
            if principle.uses < min_uses:
                continue
            if laplace_score(principle.successes, principle.uses) < min_score:
                del self._principles[key]
                removed += 1
                logger.info("principle pruned name=%r", principle.name[:60])
        if removed:
            self._save()
        return removed

    def top(self, n: int) -> List[Tuple[str, float]]:
        ranked = sorted(
            ((p.name, laplace_score(p.successes, p.uses)) for p in self._principles.values()),
            key=lambda item: (-item[1], item[0]),
        )
        return ranked[: max(0, n)]

    def close(self) -> None:
        self._principles.clear()
