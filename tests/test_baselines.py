"""Baseline scorers and metrics on tiny hand-made arrays."""

from __future__ import annotations

from datetime import date

import numpy as np
import pytest

from src.features.trend_dataset import FEATURE_NAMES
from src.ml.baselines import (
    count7_score,
    evaluate,
    per_day_precision_recall,
    random_score,
    rule_score,
)

D1, D2 = date(2026, 1, 1), date(2026, 1, 2)


def rows(*specs: dict[str, float]) -> np.ndarray:
    x = np.zeros((len(specs), len(FEATURE_NAMES)))
    for i, spec in enumerate(specs):
        for k, v in spec.items():
            x[i, FEATURE_NAMES.index(k)] = v
    return x


def test_rule_score_matches_detector_rules() -> None:
    x = rows(
        {"c7": 2, "c14": 2},  # new in the last 7d with 2 mentions -> 0.4
        {"c7": 1, "c14": 1},  # new but 1 mention -> 0
        {"c7": 4, "c14": 6},  # previous 2 -> growth 100% -> min(0.3, 0.4)
        {"c7": 10, "c14": 12},  # previous 2 -> growth 400% -> capped 0.4
        {"c7": 3, "c14": 6, "nsrc7": 3},  # growth 0 + 3 sources -> 0.2
        {"c7": 2, "c14": 2, "nsrc7": 4},  # 0.4 + 0.2
    )
    assert rule_score(x) == pytest.approx([0.4, 0.0, 0.3, 0.4, 0.2, 0.6])


def test_count7_and_random() -> None:
    x = rows({"c7": 5}, {"c7": 1})
    assert list(count7_score(x)) == [5, 1]
    assert np.array_equal(random_score(x), random_score(x))
    assert random_score(x, seed=1).tolist() != random_score(x, seed=2).tolist()


def test_perfect_and_worst_ranking() -> None:
    y = [1, 1, 0, 0]
    days = [D1] * 4
    perfect = evaluate(y, [0.9, 0.8, 0.2, 0.1], days)
    assert perfect["pr_auc"] == 1.0 and perfect["roc_auc"] == 1.0
    assert perfect["precision_at_10"] == 0.5 and perfect["recall_at_10"] == 1.0
    worst = evaluate(y, [0.1, 0.2, 0.8, 0.9], days)
    assert worst["roc_auc"] == 0.0 and worst["pr_auc"] < 0.6


def test_precision_recall_at_k_per_day() -> None:
    y = [1, 0, 0, 1, 0, 0]
    score = [0.9, 0.5, 0.1, 0.2, 0.8, 0.7]
    days = [D1] * 3 + [D2] * 3
    p, r = per_day_precision_recall(y, score, days, k=1)
    assert p == pytest.approx(0.5) and r == pytest.approx(0.5)  # day1 hit, day2 miss


def test_days_without_positives_are_skipped() -> None:
    p, r = per_day_precision_recall([1, 0, 0, 0], [0.9, 0.1, 0.9, 0.1], [D1, D1, D2, D2], k=1)
    assert (p, r) == (1.0, 1.0)


def test_degenerate_inputs_do_not_raise() -> None:
    none = evaluate([0, 0, 0], [0.1, 0.2, 0.3], [D1] * 3, probabilistic=True)
    assert (
        np.isnan(none["pr_auc"]) and np.isnan(none["roc_auc"]) and np.isnan(none["precision_at_10"])
    )
    assert none["brier"] == pytest.approx(np.mean([0.01, 0.04, 0.09]))
    one = evaluate([1, 1], [0.3, 0.4], [D1] * 2)
    assert one["pr_auc"] == 1.0 and np.isnan(one["roc_auc"])
    empty = evaluate([], [], [], probabilistic=True)
    assert empty["n"] == 0 and np.isnan(empty["pr_auc"])


def test_brier_only_when_probabilistic() -> None:
    y, s = [1, 0], [0.8, 0.2]
    assert np.isnan(evaluate(y, s, [D1] * 2)["brier"])
    assert evaluate(y, s, [D1] * 2, probabilistic=True)["brier"] == pytest.approx(0.04)
