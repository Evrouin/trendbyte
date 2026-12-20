"""Baseline scorers and evaluation metrics for the trend model.

Scorers take the feature matrix from `src.features.trend_dataset` and return one
score per row, so the model and the baselines are compared on identical rows.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Sequence
from datetime import date
from typing import Any

import numpy as np
import numpy.typing as npt
from sklearn.metrics import average_precision_score, brier_score_loss, roc_auc_score

from src.features.trend_dataset import FEATURE_NAMES

FloatArray = npt.NDArray[np.float64]
IntArray = npt.NDArray[np.int64]

TOP_K = 10
_COL = {name: i for i, name in enumerate(FEATURE_NAMES)}


def rule_score(x: FloatArray) -> FloatArray:
    """The `RisingStarDetector` rule, reproduced from dataset features.

    current = mentions in t-6..t, previous = mentions in t-13..t-7.
    """
    cur = x[:, _COL["c7"]]
    prev = x[:, _COL["c14"]] - cur
    score = np.zeros(len(x))
    score += np.where((prev == 0) & (cur >= 2), 0.4, 0.0)
    growth = np.divide(cur - prev, prev, out=np.zeros_like(cur), where=prev > 0)
    score += np.where((prev > 0) & (growth >= 1.0), np.minimum(growth * 0.3, 0.4), 0.0)
    score += np.where(x[:, _COL["nsrc7"]] >= 3, 0.2, 0.0)
    return np.minimum(score, 1.0)


def count7_score(x: FloatArray) -> FloatArray:
    """Mentions in the last 7 days."""
    out: FloatArray = x[:, _COL["c7"]].astype(np.float64)
    return out


def random_score(x: FloatArray, seed: int = 0) -> FloatArray:
    """Uniform random scores with a fixed seed."""
    out: FloatArray = np.random.default_rng(seed).random(len(x))
    return out


BASELINES = {"rule": rule_score, "count7": count7_score, "random": random_score}


def per_day_precision_recall(
    y: Sequence[int] | IntArray,
    score: Sequence[float] | FloatArray,
    days: Sequence[date],
    k: int = TOP_K,
) -> tuple[float, float]:
    """(precision@k, recall@k) averaged over days that have at least one positive.

    Returns NaN for both when no day has a positive. Ties are broken by row order.
    """
    ya, sa = np.asarray(y), np.asarray(score, dtype=np.float64)
    by_day: dict[date, list[int]] = defaultdict(list)
    for i, d in enumerate(days):
        by_day[d].append(i)
    prec: list[float] = []
    rec: list[float] = []
    for idx in by_day.values():
        yi = ya[idx]
        if yi.sum() == 0:
            continue
        top = np.argsort(-sa[idx], kind="stable")[:k]
        hits = float(yi[top].sum())
        prec.append(hits / min(k, len(idx)))
        rec.append(hits / float(yi.sum()))
    if not prec:
        return float("nan"), float("nan")
    return float(np.mean(prec)), float(np.mean(rec))


def evaluate(
    y: Sequence[int] | IntArray,
    score: Sequence[float] | FloatArray,
    days: Sequence[date],
    probabilistic: bool = False,
) -> dict[str, Any]:
    """PR-AUC, ROC-AUC, precision@10, recall@10 (per day), Brier (probabilistic only).

    Metrics that are undefined (no positives, single class) are NaN.
    """
    ya, sa = np.asarray(y), np.asarray(score, dtype=np.float64)
    n_pos = int(ya.sum())
    has_both = 0 < n_pos < len(ya)
    p10, r10 = per_day_precision_recall(ya, sa, days)
    nan = float("nan")
    return {
        "n": int(len(ya)),
        "n_pos": n_pos,
        "prevalence": n_pos / len(ya) if len(ya) else nan,
        "pr_auc": float(average_precision_score(ya, sa)) if n_pos else nan,
        "roc_auc": float(roc_auc_score(ya, sa)) if has_both else nan,
        "precision_at_10": p10,
        "recall_at_10": r10,
        "brier": float(brier_score_loss(ya, np.clip(sa, 0.0, 1.0)))
        if probabilistic and len(ya)
        else nan,
    }
