from __future__ import annotations

import json
import logging
import os
import time
from dataclasses import dataclass, field
from statistics import fmean
from typing import Any, Dict, List, Optional

from fusion_harness.evolution_memory import EvolutionMemory, EvolutionRecord
from fusion_harness.pareto_frontier import DEFAULT_PROFILE

logger = logging.getLogger(__name__)

DEFAULT_INCUMBENT = DEFAULT_PROFILE
_SUITE_PROFILES = ("lite", "medium", "heavy")
_VALID_VERDICTS = ("keep", "inconclusive")


class NightGateError(ValueError):
    """Manifest or gate input violates the night-gate contract."""


@dataclass
class GateManifest:
    # Epoch-0 freeze contract (research/c2-step3-night-gate-1226.md): the
    # suite is immutable once frozen — any edit resets the epoch counter so
    # cross-epoch comparisons never mix task sets.
    suite: Dict[str, List[str]]
    epoch: int = 0
    incumbents: Dict[str, str] = field(default_factory=dict)
    previous: Dict[str, str] = field(default_factory=dict)
    created_ts: int = 0

    def to_dict(self) -> Dict[str, Any]:
        return {
            "epoch": self.epoch,
            "suite": {k: list(v) for k, v in self.suite.items()},
            "incumbents": dict(self.incumbents),
            "previous": dict(self.previous),
            "created_ts": self.created_ts,
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "GateManifest":
        suite = (data or {}).get("suite") or {}
        if not isinstance(suite, dict) or not suite:
            raise NightGateError("manifest suite must be a non-empty dict")
        clean: Dict[str, List[str]] = {}
        for task_class, task_ids in suite.items():
            if (
                not isinstance(task_ids, list)
                or not task_ids
                or not all(isinstance(t, str) and t.strip() for t in task_ids)
            ):
                raise NightGateError(
                    "manifest suite class %r has an empty/invalid task list"
                    % task_class
                )
            clean[str(task_class)] = list(task_ids)
        return cls(
            suite=clean,
            epoch=int(data.get("epoch", 0)),
            incumbents={
                str(k): str(v) for k, v in (data.get("incumbents") or {}).items()
            },
            previous={str(k): str(v) for k, v in (data.get("previous") or {}).items()},
            created_ts=int(data.get("created_ts", 0)),
        )


@dataclass
class GateDecision:
    task_class: str
    action: str  # promote | rollback | hold
    incumbent: str
    candidate: str = ""
    revert_to: str = ""
    reason: str = ""

    def as_dict(self) -> Dict[str, Any]:
        return {
            "task_class": self.task_class,
            "action": self.action,
            "incumbent": self.incumbent,
            "candidate": self.candidate,
            "revert_to": self.revert_to,
            "reason": self.reason,
        }


class NightGate:
    # Deterministic gate over the frozen night suite. Reads ONLY suite
    # records (eval_context["night_suite"] is True, verdict keep/inconclusive)
    # so production traffic never influences promotion. Rollback-annotated
    # records are excluded everywhere — a regression that was already
    # reverted must not poison the epoch means.
    def __init__(
        self,
        manifest_path: str,
        memory: EvolutionMemory,
        *,
        promote_epochs: int = 3,
        min_suite_per_class: int = 5,
        rollback_drop: float = 0.05,
        rollback_epochs: int = 2,
        noise_pass_band: float = 0.01,
        noise_cost_rel: float = 0.05,
    ):
        self.manifest_path = manifest_path
        self.memory = memory
        self.promote_epochs = max(1, int(promote_epochs))
        self.min_suite_per_class = max(1, int(min_suite_per_class))
        self.rollback_drop = float(rollback_drop)
        self.rollback_epochs = max(1, int(rollback_epochs))
        self.noise_pass_band = float(noise_pass_band)
        self.noise_cost_rel = float(noise_cost_rel)
        self.manifest: Optional[GateManifest] = None

    def load_or_create(self, suite: Dict[str, List[str]]) -> GateManifest:
        proposed = GateManifest.from_dict({"suite": suite})
        existing = self._load()
        if existing is not None and existing.suite != proposed.suite:
            logger.warning(
                "night suite changed: resetting epoch %d -> 0 (old suite %d classes, new %d)",
                existing.epoch,
                len(existing.suite),
                len(proposed.suite),
            )
            existing = None
        if existing is None:
            existing = GateManifest(
                suite=proposed.suite,
                created_ts=int(time.time()),
            )
            logger.info("night gate manifest created: %d classes", len(existing.suite))
        self.manifest = existing
        self._persist()
        return existing

    def start_epoch(self) -> int:
        assert self.manifest is not None, "load_or_create first"
        self.manifest.epoch += 1
        self._persist()
        logger.info("night gate epoch -> %d", self.manifest.epoch)
        return self.manifest.epoch

    def evaluate(self) -> List[GateDecision]:
        assert self.manifest is not None, "load_or_create first"
        means = self._suite_means()
        decisions: List[GateDecision] = []
        for task_class in sorted(self.manifest.suite):
            incumbent = self.manifest.incumbents.get(task_class, DEFAULT_INCUMBENT)
            per_epoch = means.get(task_class, {})
            epochs = sorted(e for e, profs in per_epoch.items() if incumbent in profs)
            if len(epochs) < self.promote_epochs:
                decisions.append(
                    GateDecision(
                        task_class,
                        "hold",
                        incumbent,
                        reason="insufficient incumbent epochs (need %d, have %d)"
                        % (self.promote_epochs, len(epochs)),
                    )
                )
                continue
            window = epochs[-self.promote_epochs :]
            rollback = self._rollback_check(
                task_class, incumbent, means, epochs, window
            )
            if rollback is not None:
                decisions.append(rollback)
                continue
            decisions.append(
                self._promotion_check(task_class, incumbent, per_epoch, window)
            )
        return decisions

    def apply(self, decisions: List[GateDecision]) -> None:
        assert self.manifest is not None, "load_or_create first"
        changed = False
        for d in decisions:
            if d.action == "promote" and d.candidate and d.candidate != d.incumbent:
                self.manifest.previous[d.task_class] = d.incumbent
                self.manifest.incumbents[d.task_class] = d.candidate
                self._record_evidence(d)
                changed = True
            elif d.action == "rollback" and d.revert_to and d.revert_to != d.incumbent:
                self.manifest.previous[d.task_class] = d.incumbent
                self.manifest.incumbents[d.task_class] = d.revert_to
                self._record_evidence(d)
                changed = True
        if changed:
            self._persist()

    def _record_evidence(self, d: GateDecision) -> None:
        self.memory.append(
            EvolutionRecord(
                component="night_gate",
                rationale="night_gate %s: class=%s incumbent=%s -> %s (%s)"
                % (
                    d.action,
                    d.task_class,
                    d.incumbent,
                    d.candidate or d.revert_to,
                    d.reason,
                ),
                predicted_outcomes=[
                    "%s keeps pass_rate, reduces cost_per_task" % d.task_class
                ],
                observed_outcomes=[
                    "gate decision epoch %d"
                    % (self.manifest.epoch if self.manifest else 0)
                ],
                verdict="keep",
                eval_context={"gate": True, "decision": d.as_dict()},
            )
        )

    def _suite_means(self) -> Dict[str, Dict[int, Dict[str, Dict[str, float]]]]:
        # task_class -> epoch -> profile -> {"pass": mean, "cost": mean, "n": count}
        buckets: Dict[str, Dict[int, Dict[str, List[tuple]]]] = {}
        for record in self.memory.query(component="night_gate", limit=1000000):
            ctx = getattr(record, "eval_context", None) or {}
            if not ctx.get("night_suite") or record.verdict not in _VALID_VERDICTS:
                continue
            metrics = ctx.get("metrics") or {}
            profile = str(metrics.get("profile") or ctx.get("profile") or "")
            if profile not in _SUITE_PROFILES:
                continue
            task_class = str(ctx.get("task_class") or "")
            if task_class not in self.manifest.suite:
                continue
            try:
                pass_rate = float(metrics["pass_rate"])
                cost = float(metrics["cost_per_task"])
                epoch = int(ctx["epoch"])
            except (KeyError, TypeError, ValueError):
                logger.warning(
                    "night gate skipping malformed suite record %s",
                    getattr(record, "change_id", "?"),
                )
                continue
            buckets.setdefault(task_class, {}).setdefault(epoch, {}).setdefault(
                profile, []
            ).append((pass_rate, cost))
        means: Dict[str, Dict[int, Dict[str, Dict[str, float]]]] = {}
        for task_class, epochs in buckets.items():
            for epoch, profiles in epochs.items():
                for profile, runs in profiles.items():
                    entry = means.setdefault(task_class, {}).setdefault(epoch, {})
                    entry[profile] = {
                        "pass": fmean(r[0] for r in runs),
                        "cost": fmean(r[1] for r in runs),
                        "n": float(len(runs)),
                    }
        return means

    def _rollback_check(
        self,
        task_class: str,
        incumbent: str,
        means: Dict[str, Dict[int, Dict[str, Dict[str, float]]]],
        all_epochs: List[int],
        window: List[int],
    ) -> Optional[GateDecision]:
        if len(all_epochs) <= self.rollback_epochs:
            return None
        guard_epochs = window[-self.rollback_epochs :]
        baseline_epochs = [e for e in all_epochs if e not in guard_epochs]
        if not baseline_epochs:
            return None
        inc = means[task_class]
        try:
            baseline = fmean(inc[e][incumbent]["pass"] for e in baseline_epochs)
        except KeyError:
            return None
        if all(
            inc[e][incumbent]["pass"] < baseline - self.rollback_drop
            for e in guard_epochs
        ):
            revert_to = self.manifest.previous.get(task_class, DEFAULT_INCUMBENT)
            if revert_to == incumbent:
                revert_to = DEFAULT_INCUMBENT
            return GateDecision(
                task_class,
                "rollback",
                incumbent,
                revert_to=revert_to,
                reason="pass dropped %.3f vs baseline %.3f for %d epochs"
                % (
                    fmean(inc[e][incumbent]["pass"] for e in guard_epochs),
                    baseline,
                    len(guard_epochs),
                ),
            )
        return None

    def _promotion_check(
        self,
        task_class: str,
        incumbent: str,
        per_epoch: Dict[int, Dict[str, Dict[str, float]]],
        window: List[int],
    ) -> GateDecision:
        best: Optional[str] = None
        for candidate in sorted(_SUITE_PROFILES):
            if candidate == incumbent:
                continue
            ok = True
            for epoch in window:
                inc = per_epoch.get(epoch, {}).get(incumbent)
                cand = per_epoch.get(epoch, {}).get(candidate)
                if (
                    not inc
                    or not cand
                    or cand["n"] < self.min_suite_per_class
                    or inc["n"] < self.min_suite_per_class
                ):
                    ok = False
                    break
                pass_diff = cand["pass"] - inc["pass"]
                if pass_diff < -self.noise_pass_band:
                    ok = False
                    break
                if pass_diff < self.noise_pass_band:
                    # pass within noise: cost must be decisively lower
                    if cand["cost"] >= inc["cost"] * (1.0 - self.noise_cost_rel):
                        ok = False
                        break
            if ok:
                best = candidate
                break
        if best is None:
            return GateDecision(
                task_class,
                "hold",
                incumbent,
                reason="no candidate dominated the window",
            )
        return GateDecision(
            task_class,
            "promote",
            incumbent,
            candidate=best,
            reason="dominated incumbent for %d consecutive epochs"
            % self.promote_epochs,
        )

    def _load(self) -> Optional[GateManifest]:
        try:
            with open(self.manifest_path, encoding="utf-8") as fh:
                data = json.load(fh)
        except FileNotFoundError:
            return None
        except json.JSONDecodeError as exc:
            logger.warning("night gate manifest corrupt, starting fresh: %s", exc)
            return None
        if not isinstance(data, dict):
            return None
        return GateManifest.from_dict(data)

    def _persist(self) -> None:
        assert self.manifest is not None
        os.makedirs(os.path.dirname(self.manifest_path) or ".", exist_ok=True)
        tmp = self.manifest_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(self.manifest.to_dict(), fh, sort_keys=True)
        os.replace(tmp, self.manifest_path)


__all__ = [
    "DEFAULT_INCUMBENT",
    "GateDecision",
    "GateManifest",
    "NightGate",
    "NightGateError",
]
