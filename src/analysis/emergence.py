"""Emergence score: which techs are taking off, not which are biggest (trends score_version 2).

Built from `tech_daily_stats` only, for an approved tech on day D (all windows end on D):

    r  = discussion mentions in D-6..D                       (recent 7 days)
    p  = discussion mentions in D-13..D-7                    (previous 7 days, for growth_pct)
    b  = weekly baseline = discussion mentions in D-34..D-7 scaled to 7 days
         (28 days; fewer if the table does not reach back that far)

    v_b, v_p   = total discussion mentions of all approved techs in the recent window divided
                 by the same total over the baseline (weekly-scaled) / previous window
    lift       = log2((r + A) / (b * v_b + A))               smoothed log ratio vs the baseline
                                                             rescaled to today's total volume
    volume     = r / (r + K)                                 confidence in the ratio
    diversity  = 0.5 + 0.5 * min(n_sources, DIVERSITY_FULL) / DIVERSITY_FULL
    quality    = 0.5 + 0.5 * mean(score_pct_mean over the 7 days, weighted by mentions)
    raw        = max(lift, 0) * volume * diversity * quality
    score      = 100 * (1 - exp(-raw / SCALE))               0..100, monotone in raw

A tech is eligible only if r >= MIN_RECENT and it was seen on >= MIN_ACTIVE_DAYS days of the
last 7, so one HN thread or a single noisy day cannot win. A flat giant has lift ~ 0, so its
size does not matter; a tech going from ~0-1/day to several/day across sources has a large
lift, enough volume and full diversity. If the table covers fewer than MIN_HISTORY_DAYS
days before the recent window there is no baseline and nothing is scored.

growth_pct = (r - p * v_p) / max(p * v_p, 1) * 100, clamped to +-999.

Rescaling by total volume makes the score share-of-voice based: if collection doubles across
the board (a new collector, dedupe changes), every tech's lift stays ~0 instead of every tech
looking like a breakout; only techs that outgrow the overall volume rank.

Constants (see tests/test_emergence.py for the synthetic check):
    A=2        a baseline of 0 and 3 mentions/week give lift ~ log2(5/2) not infinity
    K=5        volume weight is 0.5 at 5 mentions/week, 0.8 at 20, so tiny counts are discounted
    MIN_RECENT=5, MIN_ACTIVE_DAYS=2   floor on evidence
    DIVERSITY_FULL=3  a single-source spike keeps 2/3 of its score, 3+ sources keep all of it
    SCALE=1.5  a 3/day breakout across 3 sources scores ~60-70, a 10/day one ~78, flat giants 0
"""

from __future__ import annotations

import argparse
import json
import math
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from typing import Any

import psycopg
from psycopg.rows import tuple_row
from psycopg.types.json import Jsonb

from src.catalog_sql import approved_name
from src.infra.logger import Logger
from src.models import Trend
from src.score_version import CURRENT_SCORE_VERSION

logger = Logger.get(__name__)

TrendRow = Trend

RECENT_DAYS = 7
BASELINE_DAYS = 28
MIN_HISTORY_DAYS = 7
SMOOTHING = 2.0
VOLUME_HALF = 5.0
MIN_RECENT = 5
MIN_ACTIVE_DAYS = 2
DIVERSITY_FULL = 3
SCALE = 1.5
GROWTH_CLAMP = 999.0


@dataclass
class _Agg:
    recent: int = 0
    previous: int = 0
    baseline: int = 0
    active_days: int = 0
    pct_weighted: float = 0.0
    pct_weight: int = 0
    sources: set[str] = field(default_factory=set)


def _components(agg: _Agg, baseline_weekly: float, volume_factor: float) -> dict[str, Any]:
    """Every input of the score for one tech; `raw` is 0 when there is no positive lift."""
    expected = baseline_weekly * volume_factor
    lift = math.log2((agg.recent + SMOOTHING) / (expected + SMOOTHING))
    volume = agg.recent / (agg.recent + VOLUME_HALF)
    diversity = 0.5 + 0.5 * min(len(agg.sources), DIVERSITY_FULL) / DIVERSITY_FULL
    pct = agg.pct_weighted / agg.pct_weight if agg.pct_weight else 0.0
    quality = 0.5 + 0.5 * pct
    raw = max(lift, 0.0) * volume * diversity * quality
    return {
        "recent_mentions": agg.recent,
        "previous_mentions": agg.previous,
        "baseline_weekly": baseline_weekly,
        "expected_weekly": expected,
        "volume_factor": volume_factor,
        "lift": lift,
        "volume_weight": volume,
        "diversity": diversity,
        "quality": quality,
        "sources": sorted(agg.sources),
        "active_days": agg.active_days,
        "raw": raw,
    }


def _aggregate(
    conn: psycopg.Connection[Any], day: date
) -> tuple[dict[int, _Agg], dict[int, str], int]:
    """Per-tech window aggregates, canonical names of approved techs, baseline days available."""
    first_day = day - timedelta(days=RECENT_DAYS + BASELINE_DAYS - 1)
    with conn.cursor(row_factory=tuple_row) as cur:
        cur.execute("SELECT MIN(day) FROM tech_daily_stats WHERE day <= %s", (day,))
        row = cur.fetchone()
        earliest: date | None = row[0] if row else None
        if earliest is None:
            return {}, {}, 0
        history = (day - timedelta(days=RECENT_DAYS) - earliest).days + 1
        cur.execute(
            "SELECT s.tech_id, s.day, s.discussion_mentions, s.per_source, s.score_pct_mean, "
            "tn.canonical_name FROM tech_daily_stats s JOIN tech_names tn ON tn.id = s.tech_id "
            f"WHERE s.day BETWEEN %s AND %s AND {approved_name('tn.canonical_name')}",
            (first_day, day),
        )
        data = cur.fetchall()
    aggs: dict[int, _Agg] = defaultdict(_Agg)
    names: dict[int, str] = {}
    for tech_id, d, disc, per_source, pct, name in data:
        names[tech_id] = name
        a = aggs[tech_id]
        age = (day - d).days
        if age < RECENT_DAYS:
            a.recent += disc
            if disc > 0:
                a.active_days += 1
            a.pct_weighted += float(pct or 0.0) * disc
            a.pct_weight += disc
            sources = per_source if isinstance(per_source, dict) else json.loads(per_source)
            a.sources.update(sources)
        else:
            a.baseline += disc
            if age < 2 * RECENT_DAYS:
                a.previous += disc
    return aggs, names, min(BASELINE_DAYS, history)


def _top_urls(conn: psycopg.Connection[Any], day: date, tech_ids: list[int]) -> dict[int, str]:
    """Highest-scoring discussion mention url per tech over the recent window."""
    if not tech_ids:
        return {}
    start = day - timedelta(days=RECENT_DAYS - 1)
    with conn.cursor(row_factory=tuple_row) as cur:
        cur.execute(
            "SELECT DISTINCT ON (mt.tech_id) mt.tech_id, m.url FROM mention_tech mt "
            "JOIN mentions m ON m.id = mt.mention_id "
            "WHERE mt.tech_id = ANY(%s) AND m.kind = 'discussion' AND m.url != '' "
            "AND (m.collected_at AT TIME ZONE 'UTC')::date BETWEEN %s AND %s "
            "ORDER BY mt.tech_id, m.score DESC, m.id",
            (tech_ids, start, day),
        )
        return {int(t): str(u) for t, u in cur.fetchall()}


def score_day(conn: psycopg.Connection[Any], day: date, top_k: int = 10) -> list[TrendRow]:
    """Top `top_k` emerging approved techs for `day`, best first. Read-only."""
    aggs, names, baseline_days = _aggregate(conn, day)
    if baseline_days < MIN_HISTORY_DAYS:
        return []
    total_recent = sum(a.recent for a in aggs.values())
    total_baseline = sum(a.baseline for a in aggs.values()) * RECENT_DAYS / baseline_days
    total_previous = sum(a.previous for a in aggs.values())
    v_b = total_recent / total_baseline if total_baseline > 0 else 1.0
    v_p = total_recent / total_previous if total_previous > 0 else 1.0
    ranked: list[tuple[float, int, str, int, dict[str, Any]]] = []
    for tech_id, a in aggs.items():
        if a.recent < MIN_RECENT or a.active_days < MIN_ACTIVE_DAYS:
            continue
        comp = _components(a, a.baseline * RECENT_DAYS / baseline_days, v_b)
        if comp["raw"] > 0:
            ranked.append((comp["raw"], a.recent, names[tech_id], tech_id, comp))
    ranked.sort(key=lambda x: (-x[0], -x[1], x[2]))
    top = ranked[:top_k]
    urls = _top_urls(conn, day, [t[3] for t in top])
    rows: list[TrendRow] = []
    for raw, _, name, tech_id, comp in top:
        a = aggs[tech_id]
        expected = a.previous * v_p
        growth = (a.recent - expected) / max(expected, 1) * 100
        rows.append(
            Trend(
                name=name,
                mentions=a.recent,
                growth_pct=round(max(-GROWTH_CLAMP, min(GROWTH_CLAMP, growth)), 1),
                score=round(100 * (1 - math.exp(-raw / SCALE)), 1),
                sources=sorted(a.sources),
                top_url=urls.get(tech_id, ""),
                details=comp,
            )
        )
    return rows


def delete_day(conn: psycopg.Connection[Any], day: date) -> int:
    """Delete current-version trends rows calculated on `day` (UTC). Does not commit."""
    cur = conn.execute(
        "DELETE FROM trends WHERE score_version = %s "
        "AND (calculated_at AT TIME ZONE 'UTC')::date = %s",
        (CURRENT_SCORE_VERSION, day),
    )
    return cur.rowcount


def backfill(conn: psycopg.Connection[Any], start: date, end: date, top_k: int = 10) -> int:
    """Write version-2 trends for every day in [start, end]. Idempotent. Does not commit."""
    total = 0
    d = start
    while d <= end:
        delete_day(conn, d)
        calculated_at = datetime(d.year, d.month, d.day, 23, 59, tzinfo=UTC)
        trends = score_day(conn, d, top_k)
        if trends:
            with conn.cursor() as cur:
                cur.executemany(
                    "INSERT INTO trends (name, mentions, growth_pct, score, sources, top_url, "
                    "calculated_at, score_version, details) "
                    "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)",
                    [
                        (
                            t.name,
                            t.mentions,
                            t.growth_pct,
                            t.score,
                            t.sources,
                            t.top_url,
                            calculated_at,
                            CURRENT_SCORE_VERSION,
                            Jsonb(t.details) if t.details is not None else None,
                        )
                        for t in trends
                    ],
                )
            total += len(trends)
        d += timedelta(days=1)
    logger.info("Backfilled emergence trends %s..%s: %d rows", start, end, total)
    return total


def main() -> None:
    from src.infra.config import Config

    parser = argparse.ArgumentParser(description="Backfill emergence (v2) trends")
    parser.add_argument("--backfill", type=date.fromisoformat, metavar="START", required=True)
    parser.add_argument("--end", type=date.fromisoformat, default=None)
    args = parser.parse_args()
    end = args.end or datetime.now(UTC).date()
    with psycopg.connect(Config.from_env().database_url) as conn:
        n = backfill(conn, args.backfill, end)
    print(f"{n} rows")


if __name__ == "__main__":
    main()
