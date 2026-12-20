"""Trend lifecycle: rising, peaking, stable or declining, from weekly discussion mentions.

Input is `tech_daily_stats.discussion_mentions` summed over 7-day buckets ending today
(bucket 0 is the latest 7 days). `momentum` is the least-squares slope over the last
MOMENTUM_WEEKS buckets divided by their mean: the relative change per week (0.25 = +25%/week).
Scaling a series by any constant leaves it unchanged, so big and small techs are comparable.
"""

from __future__ import annotations

from datetime import UTC, datetime

import numpy as np
import psycopg
from psycopg.rows import tuple_row

from src.infra.config import Config

MAX_WEEKS = 8
MOMENTUM_WEEKS = 4
MIN_WEEKS = 3
MIN_RECENT_MENTIONS = 5  # fewer mentions over the momentum window is noise
RELATIVE_THRESHOLD = 0.10  # |momentum| above this is rising/declining (10% per week)


def _linear_slope(values: list[float]) -> float:
    """Compute slope via simple linear regression."""
    x = np.arange(len(values), dtype=float)
    y = np.array(values, dtype=float)
    return float(np.polyfit(x, y, 1)[0])


def _weekly_counts(name: str) -> list[float]:
    """Weekly discussion mentions for `name`, oldest first (all DB access lives here).

    Weeks before the stats table starts are omitted; weeks without mentions count as 0.
    Returns [] when the name is not an approved alias.
    """
    config = Config.from_env()
    today = datetime.now(UTC).date()
    with psycopg.connect(config.database_url, row_factory=tuple_row) as conn:
        row = conn.execute(
            "SELECT tech_id FROM tech_aliases WHERE alias = LOWER(%s) AND status = 'approved' "
            "LIMIT 1",
            (name,),
        ).fetchone()
        if row is None:
            return []
        earliest = conn.execute("SELECT MIN(day) FROM tech_daily_stats").fetchone()
        if earliest is None or earliest[0] is None:
            return []
        weeks = min(MAX_WEEKS, ((today - earliest[0]).days + 1) // 7)
        if weeks <= 0:
            return []
        rows = conn.execute(
            "SELECT (%s::date - day) / 7 AS bucket, SUM(discussion_mentions) "
            "FROM tech_daily_stats WHERE tech_id = %s AND day <= %s AND (%s::date - day) < %s "
            "GROUP BY 1",
            (today, row[0], today, today, weeks * 7),
        ).fetchall()
    by_bucket = {int(b): float(n) for b, n in rows}
    return [by_bucket.get(b, 0.0) for b in range(weeks - 1, -1, -1)]


def predict_lifecycle(name: str) -> dict[str, str | float]:
    """Predict lifecycle phase for a named trend from its weekly discussion mentions."""
    return classify_weekly(name, _weekly_counts(name))


def classify_weekly(name: str, counts: list[float]) -> dict[str, str | float]:
    """Classify lifecycle from weekly mention counts, oldest first."""
    stable: dict[str, str | float] = {"name": name, "phase": "stable", "momentum": 0.0}
    if len(counts) < MIN_WEEKS:
        return stable

    recent = counts[-MOMENTUM_WEEKS:]
    mean = float(np.mean(recent))
    if sum(recent) < MIN_RECENT_MENTIONS or mean <= 0:
        return stable

    momentum = _linear_slope(recent) / mean

    # Acceleration (relative): slope of the second half minus slope of the first half
    acceleration = 0.0
    if len(recent) >= 4:
        mid = len(recent) // 2
        acceleration = (_linear_slope(recent[mid:]) - _linear_slope(recent[:mid])) / mean

    if momentum > RELATIVE_THRESHOLD:
        phase = "rising"
    elif recent[-1] > float(np.mean(counts)) and acceleration < 0:
        phase = "peaking"
    elif momentum < -RELATIVE_THRESHOLD:
        phase = "declining"
    else:
        phase = "stable"

    return {"name": name, "phase": phase, "momentum": round(momentum, 4)}
