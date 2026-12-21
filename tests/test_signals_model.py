"""Synthetic check that a leading signal improves the trend model.

Each tech has events. Npm downloads ramp up 8 days before an event; mentions and the
emerging top 10 only react on the event day, so mentions cannot predict the label early.
"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta

import numpy as np
import psycopg
from sklearn.metrics import average_precision_score

import src.ml.trend_model as tm
from src.features.daily_stats import backfill
from src.features.linking import link_mentions
from src.features.trend_dataset import FEATURE_NAMES, build_dataset
from tests.test_linking import add_mention

D0 = date(2026, 1, 1)
N_DAYS = 130
TECHS = ["Rust", "Go", "Python", "Docker", "Django", "Redis", "Kafka", "React", "Vue", "Flask"]
RAMP = 8


def at(d: date) -> datetime:
    return datetime(d.year, d.month, d.day, 12, tzinfo=UTC)


def seed_leading_signal(conn: psycopg.Connection) -> None:
    rng = np.random.default_rng(7)
    ids: list[int] = []
    for tech in TECHS:
        row = conn.execute(
            "SELECT id FROM tech_names WHERE canonical_name = %s", (tech,)
        ).fetchone()
        assert row is not None
        events, e = [], 36 + int(rng.integers(0, 12))
        while e < N_DAYS - 10:  # irregular gaps, so the calendar does not predict the next one
            events.append(e)
            e += int(rng.integers(16, 40))
        trend_days = {e + k for e in events for k in range(7)}
        npm = np.full(N_DAYS + 40, 1000.0)
        for e in events:
            npm[40 + e - RAMP : 40 + e] *= np.linspace(1.5, 3.0, RAMP)
        npm *= rng.normal(1.0, 0.05, npm.size)
        conn.cursor().executemany(
            "INSERT INTO tech_signals_daily (tech_id, day, ecosystem, value) VALUES (%s,%s,'npm',%s)",
            [(row[0], D0 + timedelta(days=i - 40), int(v)) for i, v in enumerate(npm)],
        )
        for day in range(N_DAYS):
            n = int(rng.poisson(1.5)) + (6 if day in trend_days else 0)
            for k in range(n):
                ids.append(
                    add_mention(
                        conn,
                        "hackernews",
                        tech,
                        f"{tech} news",
                        url=f"https://x/{tech}/{day}/{k}",
                        when=at(D0 + timedelta(days=day)),
                    )
                )
            if day in trend_days:
                conn.execute(
                    "INSERT INTO trends (name, mentions, score, calculated_at, score_version) "
                    "VALUES (%s, 5, 9, %s, 2)",
                    (tech, at(D0 + timedelta(days=day))),
                )
    for day in range(N_DAYS):  # one unrelated trend a day keeps label B known everywhere
        conn.execute(
            "INSERT INTO trends (name, mentions, score, calculated_at, score_version) "
            "VALUES ('Filler', 1, 1, %s, 2)",
            (at(D0 + timedelta(days=day)),),
        )
    link_mentions(conn, ids)
    backfill(conn, D0, D0 + timedelta(days=N_DAYS - 1))
    conn.commit()


def test_leading_signal_improves_pr_auc_and_gets_a_positive_weight(db_url: str) -> None:
    with psycopg.connect(db_url) as conn:
        seed_leading_signal(conn)
        x, _, y_b, keys, names = build_dataset(
            conn, D0 + timedelta(days=28), D0 + timedelta(days=N_DAYS - 1), tm.HORIZON
        )
    known = y_b != -1
    x, y = x[known], y_b[known]
    days = [d for (_, d), ok in zip(keys, known, strict=True) if ok]
    core, val, test = tm.split_days(days)
    m_fit, m_test = tm._mask(days, core + val), tm._mask(days, test)
    assert y[m_fit].sum() >= 20 and y[m_test].sum() >= 10

    x_without = x.copy()
    x_without[:, names.index("npm_dl7_ratio") :] = 0.0  # same model, signal columns blanked
    scores = {}
    for label, data in (("with", x), ("without", x_without)):
        model = tm._make_lr(0.3).fit(data[m_fit], y[m_fit])
        scores[label] = float(average_precision_score(y[m_test], tm._proba(model, data[m_test])))
        if label == "with":
            coef = model[-1].coef_[0][FEATURE_NAMES.index("npm_dl7_ratio")]
    print(scores, "npm coef", coef)
    assert coef > 0
    assert scores["with"] > scores["without"] + 0.1
    assert scores["with"] > 2 * float(y[m_test].mean())


def test_signal_columns_default_to_zero_without_data(db_url: str) -> None:
    """With no signal rows every new column is 0 (including has_package)."""
    with psycopg.connect(db_url) as conn:
        seed_leading_signal(conn)
        conn.execute("DELETE FROM tech_signals_daily")
        x, _, _, _, names = build_dataset(
            conn, D0 + timedelta(days=28), D0 + timedelta(days=N_DAYS - 1), tm.HORIZON
        )
    assert (x[:, names.index("npm_dl7_ratio") :] == 0).all()
