"""Tests for tech_daily_stats."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, date, datetime, timedelta
from typing import Any

import psycopg
import pytest

from src.features.daily_stats import backfill, build_day
from src.features.linking import link_mentions
from tests.test_linking import add_mention

DAY = date(2026, 6, 10)


def at(d: date, hour: int = 12) -> datetime:
    return datetime(d.year, d.month, d.day, hour, tzinfo=UTC)


@pytest.fixture
def conn(db_url: str) -> Iterator[psycopg.Connection]:
    with psycopg.connect(db_url) as c:
        yield c


def tech_id(conn: psycopg.Connection, name: str) -> int:
    row = conn.execute("SELECT id FROM tech_names WHERE canonical_name = %s", (name,)).fetchone()
    assert row is not None
    return int(row[0])


def rows(conn: psycopg.Connection, tech: str) -> list[tuple[Any, ...]]:
    return conn.execute(
        "SELECT day, mentions, discussion_mentions, sources, per_source, score_pct_mean, "
        "score_pct_max, max_stars, first_seen FROM tech_daily_stats WHERE tech_id = %s "
        "ORDER BY day",
        (tech_id(conn, tech),),
    ).fetchall()


def seed(conn: psycopg.Connection) -> None:
    # hackernews scores in the 28d window ending DAY: 10, 20, 30 (+ 40 on DAY for Rust)
    old = add_mention(
        conn, "hackernews", "Zig", "old zig", url="u0", when=at(DAY - timedelta(5)), score=10
    )
    a = add_mention(conn, "hackernews", "Rust", "I love Rust", url="u1", when=at(DAY), score=40)
    b = add_mention(conn, "reddit", "Rust", "meh", url="u2", when=at(DAY), score=5, stars=7)
    c = add_mention(conn, "github", "Rust", "x", url="u3", when=at(DAY), score=5, stars=99)
    d = add_mention(conn, "hackernews", "Go", "other", url="u4", when=at(DAY), score=20)
    e = add_mention(
        conn, "hackernews", "Other", "zzz", url="u5", when=at(DAY - timedelta(2)), score=30
    )
    link_mentions(conn, [old, a, b, c, d, e])


def test_exact_rows(conn: psycopg.Connection) -> None:
    seed(conn)
    assert build_day(conn, DAY) == 2
    [rust] = rows(conn, "Rust")
    day, n, disc, sources, per_source, pmean, pmax, stars, first = rust
    assert (day, n, sources, stars, first) == (DAY, 3, 3, 99, DAY)
    assert per_source == {"hackernews": 1, "reddit": 1, "github": 1}
    # github row has description 'x' (no name) -> repo_language; others are discussion
    assert disc == 2
    # hackernews scores in window: 10, 20, 30, 40 -> Rust(40) pct 0.875; reddit only 5 -> 0.5;
    # github only 5 -> 0.5
    assert pmax == pytest.approx(0.875)
    assert pmean == pytest.approx((0.875 + 0.5 + 0.5) / 3)
    [go] = rows(conn, "Go")
    assert go[1] == 1 and go[5] == pytest.approx(0.375)


def test_first_seen_and_sentiment(conn: psycopg.Connection) -> None:
    seed(conn)
    early = add_mention(
        conn, "reddit", "Rust", "terrible awful horrible", url="u9", when=at(DAY - timedelta(3))
    )
    link_mentions(conn, [early])
    build_day(conn, DAY)
    build_day(conn, DAY - timedelta(3))
    by_day = {r[0]: r for r in rows(conn, "Rust")}
    assert by_day[DAY][8] == DAY - timedelta(3)
    sent = conn.execute(
        "SELECT day, sentiment_mean FROM tech_daily_stats WHERE tech_id = %s ORDER BY day",
        (tech_id(conn, "Rust"),),
    ).fetchall()
    assert sent[0][1] < 0  # negative text on the early day
    assert sent[1][1] is not None and sent[1][1] > 0  # "I love Rust" is the only opinionated one


def test_no_leakage_from_later_mentions(conn: psycopg.Connection) -> None:
    seed(conn)
    build_day(conn, DAY)
    before = conn.execute("SELECT * FROM tech_daily_stats ORDER BY tech_id, day").fetchall()
    later = [
        add_mention(
            conn, "hackernews", "Rust", "later", url="u10", when=at(DAY + timedelta(1)), score=1000
        ),
        add_mention(
            conn,
            "reddit",
            "Go",
            "later",
            url="u11",
            when=at(DAY, 23) + timedelta(hours=1),
            score=9999,
        ),
    ]
    link_mentions(conn, later)
    build_day(conn, DAY)
    assert conn.execute("SELECT * FROM tech_daily_stats ORDER BY tech_id, day").fetchall() == before


def test_rebuild_is_idempotent(conn: psycopg.Connection) -> None:
    seed(conn)
    build_day(conn, DAY)
    first = conn.execute("SELECT * FROM tech_daily_stats ORDER BY tech_id, day").fetchall()
    build_day(conn, DAY)
    assert conn.execute("SELECT * FROM tech_daily_stats ORDER BY tech_id, day").fetchall() == first


def test_rebuild_removes_stale_rows(conn: psycopg.Connection) -> None:
    seed(conn)
    build_day(conn, DAY)
    conn.execute("DELETE FROM mentions WHERE name = 'Go'")
    build_day(conn, DAY)
    assert rows(conn, "Go") == []


def test_backfill_range(conn: psycopg.Connection) -> None:
    seed(conn)
    total = backfill(conn, DAY - timedelta(5), DAY)
    days = {r[0] for r in conn.execute("SELECT day FROM tech_daily_stats").fetchall()}
    assert days == {DAY - timedelta(5), DAY}  # 'Other' has no catalog alias
    assert total == 3


def test_pipeline_hook_links_and_builds_today(db_url: str) -> None:
    from src.gateway import DatabaseGateway
    from src.models import Mention
    from src.pipeline.main import _link_and_build_stats

    db = DatabaseGateway(db_url)
    ids = db.save_mentions_returning_ids(
        [Mention("hackernews", "Rust vs Go", "https://x/1", "", score=3.0)]
    )
    assert len(ids) == 1
    _link_and_build_stats(db, ids)
    with psycopg.connect(db_url) as c:
        n = c.execute("SELECT COUNT(*) FROM tech_daily_stats").fetchone()
    assert n == (2,)


def test_link_and_build_stats_propagates_failures(monkeypatch: pytest.MonkeyPatch) -> None:
    from src.pipeline import main as pipeline_main

    class BrokenDB:
        def connection(self) -> None:
            raise RuntimeError("db down")

    with pytest.raises(RuntimeError, match="db down"):
        pipeline_main._link_and_build_stats(BrokenDB(), [1])  # type: ignore[arg-type]
