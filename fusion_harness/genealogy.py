"""FALSIFIED genealogy event envelope (digest res_2026-12-14 item 11,
BV-RSI). A falsification is not a single event — it is a node in a DAG:
each falsified hypothesis carries the parent fingerprint it was derived
from, so the loop (and the operator) can trace a lineage of failed
mutations. The envelope is the wire format for the dashboard (fusion-
web-shell) and the bench server; the Python loop is the producer.

Pure stdlib: json + hashlib. The DAG is append-only; cycles are
impossible by construction (parent must already exist)."""

import hashlib
import json
import logging
import time
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)


def genealogy_node_id(component: str, parent: Optional[str], fingerprint: str) -> str:
    """Deterministic node id: sha256 of component + parent fingerprint +
    hypothesis fingerprint. A parent of None means a root mutation."""
    payload = "\x00".join([component, parent or "", fingerprint])
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


class GenealogyDAG:
    """Append-only DAG of falsified hypotheses. Each node records the
    parent it was derived from (None = root), the reason it was
    falsified, and the round/seed that produced the evidence. The DAG
    is persisted as jsonl; the dashboard reads it to render the
    falsification tree."""

    def __init__(self, path: Optional[str] = None) -> None:
        self._path = path
        self._nodes: Dict[str, Dict[str, Any]] = {}
        self._by_fp: Dict[Any, List[str]] = {}
        if path:
            try:
                fh = open(path, "r", encoding="utf-8")
            except FileNotFoundError:
                logger.info("genealogy-dag: no existing DAG at %s", path)
                return
            # Issue #409: one corrupt row must not unload the whole
            # history — skip and count, keep the dashboard renderable.
            corrupt = 0
            with fh:
                for line_no, line in enumerate(fh, 1):
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        row = json.loads(line)
                        node_id = row["node_id"]
                    except (ValueError, KeyError, TypeError) as exc:
                        corrupt += 1
                        logger.error(
                            "genealogy-dag: corrupt line %d in %s skipped: %s",
                            line_no,
                            path,
                            exc,
                        )
                        continue
                    self._nodes[node_id] = row
                    self._index_fp(row)
            if corrupt:
                logger.error("genealogy-dag: %d corrupt line(s) skipped in %s", corrupt, path)

    def add(
        self,
        component: str,
        fingerprint: str,
        parent_fingerprint: Optional[str],
        reason: str,
        **fields: Any,
    ) -> str:
        """Append a falsified node. Returns the node_id. If the same
        (component, parent, fingerprint) triple was already recorded,
        returns the existing node_id (idempotent)."""
        node_id = genealogy_node_id(component, parent_fingerprint, fingerprint)
        if node_id in self._nodes:
            return node_id
        parent_id = None
        if parent_fingerprint is not None:
            # Issue #409: enforce the documented invariant — the parent
            # must already exist; a silent orphan loses the lineage the
            # DAG exists to trace. Duplicate (component, fingerprint)
            # matches are ambiguous and rejected, never first-match-wins.
            candidates = self._by_fp.get((component, parent_fingerprint), [])
            if not candidates:
                raise ValueError(
                    "unknown parent fingerprint %r for component %r"
                    % (parent_fingerprint, component)
                )
            if len(candidates) > 1:
                raise ValueError(
                    "ambiguous parent fingerprint %r for component %r: %d candidates"
                    % (parent_fingerprint, component, len(candidates))
                )
            parent_id = candidates[0]
        row: Dict[str, Any] = {
            "node_id": node_id,
            "component": component,
            "fingerprint": fingerprint,
            "parent_fingerprint": parent_fingerprint,
            "parent_id": parent_id,
            "reason": reason,
            "ts": time.time(),
        }
        row.update(fields)
        self._nodes[node_id] = row
        self._index_fp(row)
        if self._path:
            with open(self._path, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(row, sort_keys=True) + "\n")
        logger.info("genealogy-dag: added %s (parent=%s)", node_id[:12], (parent_id or "root")[:12])
        return node_id

    def _index_fp(self, row: Dict[str, Any]) -> None:
        self._by_fp.setdefault((row["component"], row["fingerprint"]), []).append(row["node_id"])

    def children(self, node_id: str) -> List[Dict[str, Any]]:
        """Direct children of a node."""
        return [n for n in self._nodes.values() if n.get("parent_id") == node_id]

    def lineage(self, node_id: str) -> List[Dict[str, Any]]:
        """Root-to-node path (inclusive). Raises KeyError on unknown id."""
        if node_id not in self._nodes:
            raise KeyError(node_id)
        path = []
        current = self._nodes[node_id]
        while current is not None:
            path.append(current)
            pid = current.get("parent_id")
            current = self._nodes.get(pid) if pid else None
        return list(reversed(path))

    @property
    def nodes(self) -> List[Dict[str, Any]]:
        return list(self._nodes.values())
