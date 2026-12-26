"""Evolution memory (issue #185): SIM-shaped evolution records for
harness-level recursive self-improvement (arXiv 2611.18856).

Every self-modification lands as one structured record: rationale,
predicted outcomes, observed outcomes, and the evaluation context the
verdict was made in. Records are append-only after a keep/rollback/
inconclusive verdict (the gate), persist as JSONL (corrupt lines
skipped loudly), and summarize_for() renders the decisive lessons for
the next optimizer round — grouped per component, never padding across
components. Inconclusive means the gate refused (unproven), not that
the change regressed — never collapse it into rollback.

Privacy rule: records carry metric deltas and dataset NAMES only —
never prompts, completions, or dataset content. Zero model calls.
"""

import json
import logging
import os
import re
import time
from dataclasses import asdict, dataclass, field
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)

VERDICTS = ("keep", "rollback", "inconclusive")


class EvolutionMemoryError(ValueError):
    """Record violates the evolution-memory schema or write gate."""


def _now_ms() -> int:
    return int(time.time() * 1000)


@dataclass
class EvolutionRecord:
    component: str
    rationale: str
    predicted_outcomes: List[str]
    observed_outcomes: List[str]
    verdict: str
    eval_context: Dict[str, Any] = field(default_factory=dict)
    provenance: str = ""
    change_id: str = ""
    ts: int = 0

    def __post_init__(self) -> None:
        if not self.component or not self.component.strip():
            raise EvolutionMemoryError("component required")
        if not self.rationale or not self.rationale.strip():
            raise EvolutionMemoryError("rationale required")
        if not any(str(x).strip() for x in (self.predicted_outcomes or [])):
            # Issue #365: element-wise validation — the old str(repr) trick
            # let whitespace-only entries like ["   "] pass as "provided".
            raise EvolutionMemoryError("predicted outcomes required")
        if not any(str(x).strip() for x in (self.observed_outcomes or [])):
            raise EvolutionMemoryError("observed outcomes required")
        if self.verdict not in VERDICTS:
            raise EvolutionMemoryError(
                "verdict must be one of %s, got %r" % (", ".join(VERDICTS), self.verdict)
            )
        self.ts = self.ts or _now_ms()

    def to_json(self) -> str:
        return json.dumps(asdict(self), ensure_ascii=False, sort_keys=True)


class EvolutionMemory:
    """Append-only evolution log with SIM semantics: records land only
    after a verdict, summaries group per component, rollback records
    stay as lessons (what failed and why is as valuable as what worked)."""

    def __init__(self, path: Optional[str] = None, clock: Optional[Any] = None) -> None:
        self.path = path
        self._clock = clock or time.time
        self._records: List[EvolutionRecord] = []
        if path:
            self._load()

    def _load(self) -> None:
        if not os.path.exists(self.path):
            return
        max_id = 0
        with open(self.path, "r", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    data = json.loads(line)
                    self._records.append(EvolutionRecord(**data))
                    if data.get("change_id"):
                        max_id = max(max_id, self._numeric_suffix(str(data["change_id"])))
                except (json.JSONDecodeError, TypeError, EvolutionMemoryError) as exc:
                    logger.error("evolution memory: skipping corrupt record: %s", exc)
                    # Issue #365: a skipped record still consumed its id when
                    # first persisted — track parseable-but-invalid ids too,
                    # or the next append reuses a live change_id.
                    try:
                        data = json.loads(line)
                        if isinstance(data, dict) and data.get("change_id"):
                            max_id = max(max_id, self._numeric_suffix(str(data["change_id"])))
                    except json.JSONDecodeError:
                        pass
        self._next_id = max_id + 1
        logger.info("evolution memory loaded path=%s records=%d", self.path, len(self._records))

    @staticmethod
    def _numeric_suffix(change_id: str) -> int:
        m = re.search(r"(\d+)$", change_id or "")
        return int(m.group(1)) if m else 0

    def append(self, record: EvolutionRecord) -> EvolutionRecord:
        if not record.change_id:
            record.change_id = "evo-%04d" % (getattr(self, "_next_id", len(self._records) + 1))
            self._next_id = getattr(self, "_next_id", len(self._records) + 1) + 1
        self._records.append(record)
        if self.path:
            with open(self.path, "a", encoding="utf-8") as fh:
                fh.write(record.to_json() + "\n")
        logger.info(
            "evolution record accepted id=%s component=%s verdict=%s",
            record.change_id,
            record.component,
            record.verdict,
        )
        return record

    def query(
        self,
        component: Optional[str] = None,
        verdict: Optional[str] = None,
        limit: int = 50,
    ) -> List[EvolutionRecord]:
        picked = [
            r
            for r in self._records
            if (component is None or r.component == component)
            and (verdict is None or r.verdict == verdict)
        ]
        return list(reversed(picked))[:limit]

    def summarize_for(self, component: str, limit: int = 5, grouped: bool = False) -> str:
        """Optimizer-facing digest for one component. Empty string when
        nothing recorded — never pads. Rollback records render as
        explicit avoid-lessons with their verdict visible.
        grouped=True renders the SIM-style root-cause digest instead
        (group_by_root_cause): recurring failure patterns with counts
        and a predicted-vs-observed sample per group — proposer AND
        selector read the same grouping."""
        picked = [r for r in self._records if r.component == component]
        if not picked:
            return ""
        if grouped:
            groups = self.group_by_root_cause(component)
            lines = []
            for g in groups:
                s = g["sample"]
                lines.append(
                    "- %s x%d (e.g. change_id=%s): predicted: %s; observed: %s"
                    % (
                        g["key"],
                        g["count"],
                        s["change_id"],
                        "; ".join(s["predicted_outcomes"]) or "unspecified",
                        "; ".join(s["observed_outcomes"]) or "unspecified",
                    )
                )
            header = "root-cause groups for %s (%d records):" % (component, len(picked))
            return header + "\n" + "\n".join(lines)
        lines = []
        for r in picked[-limit:]:
            observed = "; ".join(r.observed_outcomes)
            lines.append(
                "- [%s] %s (change_id=%s, observed: %s)"
                % (r.verdict, r.rationale, r.change_id, observed)
            )
        header = "evolution lessons for %s (%d records):" % (component, len(picked))
        return header + "\n" + "\n".join(lines)

    def latest_record(self, component: str) -> Optional[EvolutionRecord]:
        """Most recent record for `component`, or None. Public read access
        for one-round-per-invocation drivers that persist per-fixture
        anchor levels across invocations (the record anchor: best level
        ever deployed) without touching private state."""
        for record in reversed(self._records):
            if record.component == component:
                return record
        return None

    def group_by_root_cause(self, component: str) -> List[Dict[str, Any]]:
        """SIM-style root-cause grouping (arXiv SIM): group one
        component's records by recurring failure pattern — the key is
        verdict + failure-kind tag (root_cause_key). Failures and
        rollbacks are included, never filtered out; each group carries
        a representative record with its predicted-vs-observed
        outcomes. Ordered by count desc, then key. Empty list when
        nothing recorded — never pads."""
        groups: Dict[str, Dict[str, Any]] = {}
        for r in self._records:
            if r.component != component:
                continue
            key = root_cause_key(r)
            g = groups.setdefault(key, {"key": key, "count": 0, "sample": None})
            g["count"] += 1
            if g["sample"] is None:
                g["sample"] = {
                    "change_id": r.change_id,
                    "rationale": r.rationale,
                    "predicted_outcomes": list(r.predicted_outcomes),
                    "observed_outcomes": list(r.observed_outcomes),
                }
        out = sorted(groups.values(), key=lambda g: (-g["count"], g["key"]))
        logger.debug("group_by_root_cause component=%s groups=%d", component, len(out))
        return out

    def frontier_points(self) -> List["Any"]:
        """Pareto points from keep/inconclusive records with metrics.

        Rollback records never contribute. Records without parsable
        metrics are skipped with a loud warning carrying the change id.
        """
        from fusion_harness.pareto_frontier import metrics_from_record

        pts = []
        for record in self._records:
            if record.verdict == "rollback":
                continue
            point = metrics_from_record(record)
            if point is None:
                logger.warning(
                    "evolution record lacks usable metrics, skipped from "
                    "frontier: change_id=%s component=%s",
                    record.change_id,
                    record.component,
                )
                continue
            pts.append(point)
        return pts

    def frontier(self) -> List["Any"]:
        """Deterministic Pareto frontier over this memory's records."""
        from fusion_harness.pareto_frontier import pareto_front

        return pareto_front(self.frontier_points())

    def counts(self) -> Dict[str, int]:
        out = {v: 0 for v in VERDICTS}
        for r in self._records:
            out[r.verdict] = out.get(r.verdict, 0) + 1
        return out

    def __len__(self) -> int:
        return len(self._records)


def root_cause_key(record: EvolutionRecord) -> str:
    """Deterministic root-cause key for one record: verdict plus a
    failure-kind tag read off observed_outcomes lines (no model, no
    parsing beyond line prefixes). Tags: anchor-violations, cost-
    violation, plain. The loop records refusal kinds as lines — the
    key inherits that, so new refusal kinds must add an observed line
    to stay visible in grouping."""
    lines = [line for line in record.observed_outcomes if isinstance(line, str)]
    if any(line.startswith("anchor violations") for line in lines):
        tag = "anchor-violations"
    elif any(line.startswith("cost violation") for line in lines):
        tag = "cost-violation"
    else:
        tag = "plain"
    return "%s|%s" % (record.verdict, tag)


__all__ = [
    "EvolutionMemory",
    "EvolutionMemoryError",
    "EvolutionRecord",
    "VERDICTS",
    "root_cause_key",
]
