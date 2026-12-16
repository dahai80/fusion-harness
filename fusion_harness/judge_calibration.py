"""Cross-family judge calibration (issue #325, office v1.4-final ch.12).

Anti-Goodhart P1-GA: internal VisualQA (Qwen2.5-VL-7B) and the Editor
(Qwen3-32B) share a family — internal scores carry same-family bias.
The Offline Judge (cross-family, e.g. GPT-5.2-vision) is the external
check. Dual-constraint calibration:

- Spearman rho >= 0.75 (rank-order agreement)
- |mean(VisualQA) - mean(OfflineJudge)| <= 0.30 AND OfflineJudge mean >= 3.8
  (catches systematic inflation — rho alone is blind to constant drift)

Pure stdlib: Spearman computed directly (no scipy). Scores are injected
per sample; the judge CALLER lives in the eval harness, not here.
"""

import logging
import math
from dataclasses import dataclass, field
from typing import List, Tuple

logger = logging.getLogger(__name__)

SPEARMAN_FLOOR = 0.75
MEAN_BIAS_CAP = 0.30
OFFLINE_JUDGE_MEAN_FLOOR = 3.8
MIN_COVERAGE_RATIO = 0.20


class CalibrationError(Exception):
    pass


def _ranks(values: List[float]) -> List[float]:
    """Average ranks for ties."""
    order = sorted(range(len(values)), key=lambda i: values[i])
    ranks = [0.0] * len(values)
    i = 0
    while i < len(order):
        j = i
        while j + 1 < len(order) and values[order[j + 1]] == values[order[i]]:
            j += 1
        avg = (i + j) / 2.0 + 1.0
        for k in range(i, j + 1):
            ranks[order[k]] = avg
        i = j + 1
    return ranks


def spearman_rho(xs: List[float], ys: List[float]) -> float:
    """Spearman rank correlation (average ranks for ties)."""
    if len(xs) != len(ys):
        raise CalibrationError("score vectors must have equal length")
    n = len(xs)
    if n < 2:
        raise CalibrationError("need at least 2 samples for Spearman")
    rx, ry = _ranks(xs), _ranks(ys)
    mx = sum(rx) / n
    my = sum(ry) / n
    num = sum((rx[i] - mx) * (ry[i] - my) for i in range(n))
    den_x = math.sqrt(sum((rx[i] - mx) ** 2 for i in range(n)))
    den_y = math.sqrt(sum((ry[i] - my) ** 2 for i in range(n)))
    if den_x == 0 or den_y == 0:
        raise CalibrationError("zero variance in one score vector — Spearman undefined")
    return num / (den_x * den_y)


@dataclass
class CalibrationReport:
    n: int
    spearman_rho: float
    mean_visual_qa: float
    mean_offline_judge: float
    mean_bias: float
    coverage_ratio: float
    passed: bool
    reasons: List[str] = field(default_factory=list)
    judge_model_id: str = ""
    judge_prompt_sha: str = ""
    seed_set_sha: str = ""


def calibrate(
    samples: List[Tuple[float, float]],
    total_ga_run_size: int = 0,
    judge_model_id: str = "",
    judge_prompt_sha: str = "",
    seed_set_sha: str = "",
) -> CalibrationReport:
    """samples: [(visual_qa_score, offline_judge_score), ...] for the blind
    eval subset. total_ga_run_size: full GA run deck count for the 20%
    coverage check (0 = skip coverage assertion)."""
    if not samples:
        raise CalibrationError("calibration requires at least one sample")
    vq = [s[0] for s in samples]
    oj = [s[1] for s in samples]
    n = len(vq)
    mean_vq = sum(vq) / n
    mean_oj = sum(oj) / n
    bias = mean_vq - mean_oj
    coverage = (n / total_ga_run_size) if total_ga_run_size else 1.0
    rho = spearman_rho(vq, oj)
    reasons: List[str] = []
    if rho < SPEARMAN_FLOOR:
        reasons.append("Spearman rho %.3f < %.2f" % (rho, SPEARMAN_FLOOR))
    if abs(bias) > MEAN_BIAS_CAP:
        reasons.append(
            "|mean bias| %.3f > %.2f (systematic inflation)" % (abs(bias), MEAN_BIAS_CAP)
        )
    if mean_oj < OFFLINE_JUDGE_MEAN_FLOOR:
        reasons.append("OfflineJudge mean %.3f < %.1f" % (mean_oj, OFFLINE_JUDGE_MEAN_FLOOR))
    if total_ga_run_size and coverage < MIN_COVERAGE_RATIO:
        reasons.append("Offline Judge coverage %.2f < %.2f" % (coverage, MIN_COVERAGE_RATIO))
    passed = not reasons
    if not passed:
        logger.warning("judge calibration FAILED: %s", reasons)
    return CalibrationReport(
        n=n,
        spearman_rho=round(rho, 4),
        mean_visual_qa=round(mean_vq, 4),
        mean_offline_judge=round(mean_oj, 4),
        mean_bias=round(bias, 4),
        coverage_ratio=round(coverage, 4),
        passed=passed,
        reasons=reasons,
        judge_model_id=judge_model_id,
        judge_prompt_sha=judge_prompt_sha,
        seed_set_sha=seed_set_sha,
    )
