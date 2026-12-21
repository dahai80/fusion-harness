"""Golden E2E seed corpus loader (issue #329, office v1.4-final ch.7.5/11 P0).

The regression baseline for harness GATE_* and Offline Judge calibration.
Migrated from fusion-site/tests/golden/office_e2e/ (wrong direction — the
GUI shell must not own the harness's regression corpus). Harness owns it
here; fusion-site CI pulls from this repo read-only, version-pinned.

Pure stdlib.
"""

import hashlib
import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List

GOLDEN_DIR = Path(__file__).parent.parent / "golden" / "office_e2e"
SEEDS_FILE = GOLDEN_DIR / "seeds.json"


class GoldenSeedError(Exception):
    pass


@dataclass
class GoldenSeedSet:
    version: str
    seeds: List[Dict[str, Any]] = field(default_factory=list)
    sha256: str = ""

    def seed_ids(self) -> List[str]:
        return [s["id"] for s in self.seeds]


def load_golden_seeds(path: str = "") -> GoldenSeedSet:
    """Load + validate the golden seed corpus. Returns the seed set with
    its content SHA (anti-Goodhart: lock this SHA into every run report)."""
    target = Path(path) if path else SEEDS_FILE
    if not target.exists():
        raise GoldenSeedError("golden seed corpus not found at %s" % target)
    raw = target.read_bytes()
    sha = hashlib.sha256(raw).hexdigest()
    try:
        data = json.loads(raw)
    except (ValueError, UnicodeDecodeError) as exc:
        raise GoldenSeedError("golden seed corpus invalid JSON at %s: %s" % (target, exc)) from exc
    seeds = data.get("seeds") or []
    if not seeds:
        raise GoldenSeedError("golden seed corpus is empty")
    for seed in seeds:
        for key in ("id", "prompt", "artifact_kind"):
            if key not in seed:
                raise GoldenSeedError("seed missing required key %r: %s" % (key, seed))
    return GoldenSeedSet(version=data.get("version", "unknown"), seeds=seeds, sha256=sha)
