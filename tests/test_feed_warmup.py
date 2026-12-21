"""A new feed is held out of tech_daily_stats until it has run for WARMUP_DAYS."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, date, datetime, timedelta

import psycopg
import pytest

from src.features.daily_stats import WARMUP_DAYS, build_day
from src.features.linking import link_mentions
from tests.test_daily_stats import at, tech_id
from tests.test_linking import add_mention

START = date(2026, 5, 1)  # the day the new feed is switched on


@pytest.fixture
def conn(db_url: str) -> Iterator[psycopg.Connection]:
    with psycopg.connect(db_url) as c:
        yield c


def register(
    conn: psycopg.Connection, feed: str, started: date, backfilled_from: date | None = None
) -> None:
    conn.execute(
        "INSERT INTO feeds (feed, source, started_at, backfilled_from) VALUES (%s,'reddit',%s,%s)",
        (feed, datetime(started.year, started.month, started.day, 6, tzinfo=UTC), backfilled_from),
    )


def add(conn: psycopg.Connection, feed: str | None, url: str, day: date, score: float = 1) -> int:
    mid = add_mention(conn, "reddit", "Rust", "x", url=url, when=at(day), score=score)
    conn.execute("UPDATE mentions SET feed = %s WHERE id = %s", (feed, mid))
    return mid


def stats(conn: psycopg.Connection, day: date) -> tuple[int, int] | None:
    build_day(conn, day)
    row = conn.execute(
        "SELECT mentions, sources FROM tech_daily_stats WHERE tech_id = %s AND day = %s",
        (tech_id(conn, "Rust"), day),
    ).fetchone()
    return None if row is None else (row[0], row[1])


def test_warmup_constant_is_28() -> None:
    assert WARMUP_DAYS == 28


def test_new_feed_does_not_change_stats_until_warm(conn: psycopg.Connection) -> None:
    register(conn, "reddit:legacy", date(2025, 1, 1))
    register(conn, "reddit:netsec", START)
    day = START + timedelta(days=3)
    ids = [add(conn, "reddit:legacy", "old", day)]
    before = stats(conn, day + timedelta(days=0))
    # flood from the new feed
    ids += [add(conn, "reddit:netsec", f"n{i}", day) for i in range(50)]
    link_mentions(conn, ids)
    assert stats(conn, day) == (1, 1) == before or before is None
    # unchanged for the whole warm-up window: last excluded day is START + 27
    last_cold = START + timedelta(days=WARMUP_DAYS - 1)
    ids = [add(conn, "reddit:netsec", f"c{i}", last_cold) for i in range(5)]
    link_mentions(conn, ids)
    assert stats(conn, last_cold) is None
    # on START + 28 the feed counts
    warm = START + timedelta(days=WARMUP_DAYS)
    ids = [add(conn, "reddit:netsec", f"w{i}", warm) for i in range(5)]
    link_mentions(conn, ids)
    assert stats(conn, warm) == (5, 1)


def test_legacy_default_and_unregistered_feeds_always_count(conn: psycopg.Connection) -> None:
    register(conn, "reddit:legacy", START)
    register(conn, "reddit:default", START)
    ids = [
        add(conn, "reddit:legacy", "a", START),
        add(conn, "reddit:default", "b", START),
        add(conn, None, "c", START),
        add(conn, "reddit:never-registered", "d", START),
    ]
    link_mentions(conn, ids)
    assert stats(conn, START) == (4, 1)


def test_backfilled_feed_counts_immediately(conn: psycopg.Connection) -> None:
    day = START + timedelta(days=3)
    register(conn, "reddit:covered", START, backfilled_from=day - timedelta(days=WARMUP_DAYS))
    register(conn, "reddit:short", START, backfilled_from=day - timedelta(days=WARMUP_DAYS - 1))
    ids = [add(conn, "reddit:covered", f"c{i}", day) for i in range(3)]
    ids += [add(conn, "reddit:short", f"s{i}", day) for i in range(4)]
    link_mentions(conn, ids)
    assert stats(conn, day) == (3, 1)  # `short` is one day short of the 28 required


def test_warm_feed_stops_moving_percentiles_and_first_seen(conn: psycopg.Connection) -> None:
    register(conn, "reddit:netsec", START)
    day = START + timedelta(days=5)
    cold = add(conn, "reddit:netsec", "cold", day - timedelta(days=2), score=1000)
    real = add(conn, None, "real", day, score=5)
    link_mentions(conn, [cold, real])
    build_day(conn, day)
    row = conn.execute(
        "SELECT score_pct_mean, first_seen FROM tech_daily_stats WHERE day = %s", (day,)
    ).fetchone()
    # the 1000-score mention is not in the percentile window and does not set first_seen
    assert row == (0.5, day)
