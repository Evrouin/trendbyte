"""Point-in-time daily aggregates per tech (`tech_daily_stats`).

A row for (tech, day) uses only mentions collected on or before the end of `day` (UTC):
- mentions / discussion_mentions / sources / per_source / max_stars / score percentiles /
  sentiment cover the mentions collected on `day` and linked in `mention_tech`.
  `mentions` counts all kinds, `discussion_mentions` only kind='discussion'.
- score percentile: rank of a mention's score within its source, over all mentions of
  that source in the trailing 28 days ending at `day` (ties count half). This puts
  Hacker News and Stack Overflow scores on one 0..1 scale.
- sentiment_mean: VADER compound on the description, averaged over non-neutral
  mentions; NULL when none are opinionated.
- first_seen: earliest collection day of any linked mention up to `day`.

Feed warm-up: a mention only counts for `day` when its feed is established. A feed
registered in `feeds` with `started_at` later than `day - WARMUP_DAYS` is excluded
everywhere above (counts, percentile window, first_seen), unless it was backfilled to
at least that far (`backfilled_from <= day - WARMUP_DAYS`). Switching on a new feed
therefore cannot move a tech's stats, and so not its features, emergence or labels,
until the feed has run for 28 days. Mentions with no feed, or a feed that is not
registered, always count; so do the `<source>:legacy` and `<source>:default` feeds.
"""

from __future__ import annotations

import argparse
import bisect
import json
from collections import defaultdict
from datetime import UTC, date, datetime, timedelta
from typing import Any

import psycopg
from psycopg.rows import tuple_row

from src.analysis.sentiment import analyze_sentiment
from src.infra.logger import Logger
from src.models import Mention

logger = Logger.get(__name__)

PERCENTILE_WINDOW_DAYS = 28
WARMUP_DAYS = 28
_DAY = "((m.collected_at AT TIME ZONE 'UTC')::date)"
# Takes the day being built twice (started_at and backfilled_from comparisons).
_FEED_JOIN = "LEFT JOIN feeds f ON f.feed = m.feed"


def feed_established(day_sql: str) -> str:
    """SQL condition: the mention's feed (joined as `f`) counts on day `day_sql`.

    Shared by every reader that should only see warmed-up data (stats, coverage,
    correlations). Written for parameterised queries, so `%` is escaped as `%%`.
    """
    return (
        "(f.feed IS NULL OR f.feed LIKE '%%:legacy' OR f.feed LIKE '%%:default' "
        f"OR (f.started_at AT TIME ZONE 'UTC')::date <= {day_sql} - {WARMUP_DAYS} "
        f"OR f.backfilled_from <= {day_sql} - {WARMUP_DAYS})"
    )


_FEED_ESTABLISHED = feed_established("%s::date")


def _percentile(sorted_scores: list[float], score: float) -> float:
    n = len(sorted_scores)
    less = bisect.bisect_left(sorted_scores, score)
    equal = bisect.bisect_right(sorted_scores, score) - less
    return (less + 0.5 * equal) / n


def build_day(conn: psycopg.Connection[Any], day: date) -> int:
    """Rebuild the stats rows for `day`. Idempotent. Does not commit. Returns row count."""
    window_start = day - timedelta(days=PERCENTILE_WINDOW_DAYS - 1)
    with conn.cursor(row_factory=tuple_row) as cur:
        cur.execute(
            f"SELECT m.source, m.score FROM mentions m {_FEED_JOIN} "
            f"WHERE {_DAY} BETWEEN %s AND %s AND {_FEED_ESTABLISHED}",
            (window_start, day, day, day),
        )
        by_source: dict[str, list[float]] = defaultdict(list)
        for source, score in cur.fetchall():
            by_source[source].append(float(score or 0.0))
        for scores in by_source.values():
            scores.sort()

        cur.execute(
            f"SELECT mt.tech_id, m.source, m.kind, m.score, m.stars, m.name, m.description "
            f"FROM mention_tech mt JOIN mentions m ON m.id = mt.mention_id {_FEED_JOIN} "
            f"WHERE {_DAY} = %s AND {_FEED_ESTABLISHED}",
            (day, day, day),
        )
        groups: dict[int, list[tuple[Any, ...]]] = defaultdict(list)
        for row in cur.fetchall():
            groups[row[0]].append(row)

        cur.execute(
            f"SELECT mt.tech_id, MIN({_DAY}) FROM mention_tech mt "
            f"JOIN mentions m ON m.id = mt.mention_id {_FEED_JOIN} WHERE {_DAY} <= %s "
            f"AND mt.tech_id = ANY(%s) AND {_FEED_ESTABLISHED} GROUP BY mt.tech_id",
            (day, list(groups), day, day),
        )
        first_seen: dict[int, date] = dict(cur.fetchall())

        cur.execute("DELETE FROM tech_daily_stats WHERE day = %s", (day,))
        params: list[tuple[Any, ...]] = []
        for tech_id, rows in groups.items():
            per_source: dict[str, int] = defaultdict(int)
            pcts: list[float] = []
            stars: list[int] = []
            sentiments: list[float] = []
            discussion = 0
            for _, source, kind, score, star, name, description in rows:
                per_source[source] += 1
                discussion += kind == "discussion"
                pcts.append(_percentile(by_source[source], float(score or 0.0)))
                if star is not None:
                    stars.append(star)
                s = analyze_sentiment(Mention(source, name, "", description or ""))
                if s != 0.0:
                    sentiments.append(s)
            params.append(
                (
                    tech_id,
                    day,
                    len(rows),
                    discussion,
                    len(per_source),
                    json.dumps(per_source, sort_keys=True),
                    sum(pcts) / len(pcts),
                    max(pcts),
                    max(stars) if stars else None,
                    sum(sentiments) / len(sentiments) if sentiments else None,
                    first_seen[tech_id],
                )
            )
        cur.executemany(
            "INSERT INTO tech_daily_stats (tech_id, day, mentions, discussion_mentions, "
            "sources, per_source, score_pct_mean, score_pct_max, max_stars, "
            "sentiment_mean, first_seen) VALUES (%s,%s,%s,%s,%s,%s::jsonb,%s,%s,%s,%s,%s)",
            params,
        )
    return len(groups)


def backfill(conn: psycopg.Connection[Any], start: date, end: date) -> int:
    """Build every day in [start, end]. Does not commit. Returns total rows."""
    total = 0
    d = start
    while d <= end:
        total += build_day(conn, d)
        d += timedelta(days=1)
    logger.info("Backfilled tech_daily_stats %s..%s: %d rows", start, end, total)
    return total


def main() -> None:
    from src.infra.config import Config

    parser = argparse.ArgumentParser(description="Build tech_daily_stats")
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--day", type=date.fromisoformat)
    group.add_argument("--backfill", type=date.fromisoformat, metavar="START")
    parser.add_argument("--end", type=date.fromisoformat, default=None)
    args = parser.parse_args()
    today = datetime.now(UTC).date()
    with psycopg.connect(Config.from_env().database_url) as conn:
        if args.day:
            n = build_day(conn, args.day)
        else:
            n = backfill(conn, args.backfill, args.end or today)
    print(f"{n} rows")


if __name__ == "__main__":
    main()
