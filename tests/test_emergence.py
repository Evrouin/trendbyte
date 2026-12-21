"""Tests for the emergence score (trends score_version 2)."""

from __future__ import annotations

import json
from collections.abc import Iterator
from datetime import UTC, date, datetime, timedelta

import psycopg
import pytest

from src.analysis.emergence import backfill, delete_day, score_day
from src.repository import Trends
from src.score_version import CURRENT_SCORE_VERSION

DAY = date(2026, 6, 30)
START = DAY - timedelta(days=40)


@pytest.fixture
def conn(db_url: str) -> Iterator[psycopg.Connection]:
    with psycopg.connect(db_url) as c:
        yield c


def tid(conn: psycopg.Connection, name: str) -> int:
    row = conn.execute("SELECT id FROM tech_names WHERE canonical_name = %s", (name,)).fetchone()
    assert row is not None
    return int(row[0])


def put(
    conn: psycopg.Connection,
    name: str,
    offset: int,
    n: int,
    sources: tuple[str, ...] = ("hackernews", "reddit", "devto"),
    pct: float = 0.6,
) -> None:
    """`n` discussion mentions for `name` on DAY - offset, split over `sources`."""
    if n <= 0:
        return
    per = {s: n // len(sources) + (1 if i < n % len(sources) else 0) for i, s in enumerate(sources)}
    per = {s: c for s, c in per.items() if c}
    conn.execute(
        "INSERT INTO tech_daily_stats (tech_id, day, mentions, discussion_mentions, sources, "
        "per_source, score_pct_mean, first_seen) VALUES (%s, %s, %s, %s, %s, %s::jsonb, %s, %s)",
        (
            tid(conn, name),
            DAY - timedelta(days=offset),
            n,
            n,
            len(per),
            json.dumps(per),
            pct,
            START,
        ),
    )


def seed_world(conn: psycopg.Connection) -> None:
    for off in range(0, 40):
        put(conn, "Python", off, 60)  # flat giant
        put(conn, "JavaScript", off, 50 if off >= 7 else 56)  # giant, +12% recent
        put(conn, "Go", off, 1 if off % 3 == 0 else 0)  # quiet
    for off in range(0, 7):
        put(conn, "Rust", off, 4 + off % 2)  # breakout from ~0.1/day to ~4.5/day
    put(conn, "Rust", 20, 1)
    put(conn, "Rust", 12, 1)
    for off in range(7, 40):
        put(conn, "Zig", off, 0)
    put(conn, "Zig", 0, 7, sources=("hackernews",))  # one-day spike, no history
    for off in range(0, 7):
        put(conn, "Deno", off, 1)  # 7 total over 7 days: under 5/day? has 7 mentions, 1 source
    conn.commit()


def test_breakout_beats_giants(conn: psycopg.Connection) -> None:
    seed_world(conn)
    rows = score_day(conn, DAY)
    names = [r.name for r in rows]
    assert names[0] == "Rust"
    assert "Python" not in names
    rust = rows[0]
    assert rust.mentions == 31
    assert rust.sources == ["devto", "hackernews", "reddit"]
    assert 40 <= rust.score <= 100


def test_flat_giant_scores_nothing(conn: psycopg.Connection) -> None:
    seed_world(conn)
    assert "Python" not in [r.name for r in score_day(conn, DAY, top_k=50)]


def test_modest_growth_of_giant_ranks_below_breakout(conn: psycopg.Connection) -> None:
    seed_world(conn)
    rows = {r.name: r for r in score_day(conn, DAY, top_k=50)}
    assert rows["Rust"].score > 3 * rows["JavaScript"].score


def test_min_volume_floor_and_active_days(conn: psycopg.Connection) -> None:
    seed_world(conn)
    names = [r.name for r in score_day(conn, DAY, top_k=50)]
    assert "Zig" not in names  # 7 mentions but all on a single day
    for off in range(0, 3):
        put(conn, "Elixir", off, 1)  # 3 mentions < MIN_RECENT
    conn.commit()
    assert "Elixir" not in [r.name for r in score_day(conn, DAY, top_k=50)]


def test_scores_bounded_and_sorted(conn: psycopg.Connection) -> None:
    seed_world(conn)
    for off in range(0, 7):
        put(conn, "Kotlin", off, 500)
    conn.commit()
    rows = score_day(conn, DAY, top_k=50)
    assert rows
    assert all(0 <= r.score <= 100 for r in rows)
    assert [r.score for r in rows] == sorted((r.score for r in rows), reverse=True)
    assert len(score_day(conn, DAY, top_k=1)) == 1


def test_growth_pct_is_week_over_week_relative_to_total_volume(conn: psycopg.Connection) -> None:
    seed_world(conn)
    rows = {r.name: r for r in score_day(conn, DAY, top_k=50)}
    # JavaScript grew 12% (392 vs 350) while total volume grew ~11%, so it barely outgrew it
    assert rows["JavaScript"].growth_pct == pytest.approx(0.7, abs=0.1)
    # Rust: 31 recent vs 1 previous, far beyond the volume change -> clamped to 999
    assert rows["Rust"].growth_pct == 999.0


def test_uniform_volume_jump_is_not_a_breakout(conn: psycopg.Connection) -> None:
    """Collection doubling for every tech (new collector, dedupe change) ranks nobody."""
    for off in range(0, 40):
        scale = 2 if off < 7 else 1
        put(conn, "Python", off, 60 * scale)
        put(conn, "JavaScript", off, 30 * scale)
        put(conn, "Rust", off, 6 * scale)
    conn.commit()
    assert score_day(conn, DAY, top_k=10) == []


def test_tech_outgrowing_a_volume_jump_still_ranks(conn: psycopg.Connection) -> None:
    for off in range(0, 40):
        scale = 2 if off < 7 else 1
        put(conn, "Python", off, 60 * scale)
        put(conn, "JavaScript", off, 30 * scale)
        put(conn, "Rust", off, (6 * 6) if off < 7 else 6)  # 6x while everything else 2x
    conn.commit()
    assert [r.name for r in score_day(conn, DAY, top_k=10)] == ["Rust"]


def test_only_approved_techs(conn: psycopg.Connection) -> None:
    seed_world(conn)
    conn.execute("INSERT INTO tech_names (canonical_name) VALUES ('Junkword')")
    conn.execute(
        "INSERT INTO tech_aliases (tech_id, alias, status) VALUES (%s, 'junkword', 'candidate')",
        (tid(conn, "Junkword"),),
    )
    for off in range(0, 7):
        put(conn, "Junkword", off, 40)
    conn.commit()
    assert "Junkword" not in [r.name for r in score_day(conn, DAY, top_k=50)]


def test_no_baseline_no_scores(conn: psycopg.Connection) -> None:
    for off in range(0, 7):
        put(conn, "Rust", off, 5)
    conn.commit()
    assert score_day(conn, DAY) == []


def test_empty_table(conn: psycopg.Connection) -> None:
    assert score_day(conn, DAY) == []


def test_top_url_is_best_recent_discussion(conn: psycopg.Connection) -> None:
    seed_world(conn)
    rid = tid(conn, "Rust")
    for url, score, kind, off in [
        ("https://best", 9.0, "discussion", 1),
        ("https://low", 1.0, "discussion", 2),
        ("https://repo", 99.0, "repo_language", 1),
        ("https://old", 50.0, "discussion", 10),
    ]:
        mid = conn.execute(
            "INSERT INTO mentions (source, name, url, score, kind, collected_at) "
            "VALUES ('reddit', 'Rust', %s, %s, %s, %s) RETURNING id",
            (
                url,
                score,
                kind,
                datetime.combine(DAY - timedelta(days=off), datetime.min.time(), UTC),
            ),
        ).fetchone()
        assert mid is not None
        conn.execute("INSERT INTO mention_tech VALUES (%s, %s, 1.0, 't')", (mid[0], rid))
    conn.commit()
    assert score_day(conn, DAY)[0].top_url == "https://best"


def test_backfill_is_idempotent_and_versioned(conn: psycopg.Connection) -> None:
    seed_world(conn)
    first = backfill(conn, DAY - timedelta(days=2), DAY)
    assert first > 0
    conn.commit()
    snapshot = conn.execute(
        "SELECT name, score, score_version, calculated_at FROM trends ORDER BY 1, 4"
    ).fetchall()
    assert backfill(conn, DAY - timedelta(days=2), DAY) == first
    conn.commit()
    again = conn.execute(
        "SELECT name, score, score_version, calculated_at FROM trends ORDER BY 1, 4"
    ).fetchall()
    assert again == snapshot
    assert {r[2] for r in again} == {CURRENT_SCORE_VERSION}


def test_backfill_keeps_legacy_rows(conn: psycopg.Connection) -> None:
    seed_world(conn)
    conn.execute(
        "INSERT INTO trends (name, score, calculated_at) VALUES ('Python', 1e6, %s)",
        (datetime(2026, 6, 30, 8, tzinfo=UTC),),
    )
    backfill(conn, DAY, DAY)
    assert delete_day(conn, DAY) > 0
    left = conn.execute("SELECT score_version FROM trends").fetchall()
    assert left == [(1,)]


def test_readers_show_only_current_version(db_url: str) -> None:
    import asyncio

    async def run() -> tuple[list, dict | None, list, list]:
        async with await psycopg.AsyncConnection.connect(
            db_url, row_factory=psycopg.rows.dict_row
        ) as c:
            repo = Trends(c)
            return (
                await repo.get_top(days=3650, limit=10),
                await repo.get_by_name("Python"),
                await repo.get_history("Python", "daily"),
                await repo.get_names(),
            )

    with psycopg.connect(db_url) as c:
        for name, score, version in [("Python", 1e6, 1), ("Python", 42, 2), ("Rust", 7, 1)]:
            c.execute(
                "INSERT INTO trends (name, mentions, score, sources, score_version) "
                "VALUES (%s, 3, %s, ARRAY['hackernews'], %s)",
                (name, score, version),
            )
        c.commit()
    top, by_name, history, names = asyncio.run(run())
    assert [(t["name"], t["score"]) for t in top] == [("Python", 42)]
    assert by_name is not None and by_name["score"] == 42
    assert [h["score"] for h in history] == [42]
    assert names == ["Python"]


def test_repo_get_by_name_and_history_reject_junk(db_url: str) -> None:
    import asyncio

    with psycopg.connect(db_url) as c:
        c.execute("INSERT INTO tech_names (canonical_name) VALUES ('House')")
        c.execute(
            "INSERT INTO tech_aliases (tech_id, alias, status) "
            "SELECT id, 'house', 'candidate' FROM tech_names WHERE canonical_name = 'House'"
        )
        c.execute(
            "INSERT INTO trends (name, mentions, score, score_version) VALUES ('House', 3, 5, 2)"
        )
        c.commit()

    async def run() -> tuple[object, list]:
        async with await psycopg.AsyncConnection.connect(
            db_url, row_factory=psycopg.rows.dict_row
        ) as c:
            repo = Trends(c)
            return await repo.get_by_name("House"), await repo.get_history("House")

    assert asyncio.run(run()) == (None, [])


def test_detail_endpoint_junk_not_found(db_url: str, monkeypatch: pytest.MonkeyPatch) -> None:
    import asyncio

    from api.cache import _cache
    from api.routes import trends as routes

    monkeypatch.setenv("DATABASE_URL", db_url)
    monkeypatch.setattr(routes, "_correlations", None, raising=False)
    with psycopg.connect(db_url) as c:
        c.execute("INSERT INTO tech_names (canonical_name) VALUES ('House')")
        c.execute(
            "INSERT INTO tech_aliases (tech_id, alias, status) "
            "SELECT id, 'house', 'candidate' FROM tech_names WHERE canonical_name = 'House'"
        )
        c.execute(
            "INSERT INTO trends (name, mentions, score, score_version) VALUES ('House', 3, 5, 2)"
        )
        c.commit()

    async def run() -> dict:
        _cache.clear()
        async with await psycopg.AsyncConnection.connect(
            db_url, row_factory=psycopg.rows.dict_row
        ) as c:
            return await routes.get_trend_detail(
                name="House", granularity="weekly", repo=Trends(c), conn=c
            )

    from fastapi import HTTPException

    with pytest.raises(HTTPException) as exc:
        asyncio.run(run())
    assert exc.value.status_code == 404
    assert exc.value.detail == "Trend not found"


def test_migration_024_is_idempotent(db_url: str) -> None:
    from src.infra.migrate import migration_files

    path = next(f for f in migration_files() if f.name.startswith("024_"))
    with psycopg.connect(db_url) as c:
        c.execute(path.read_text())
        c.execute(path.read_text())
        c.execute("INSERT INTO trends (name) VALUES ('x')")
        row = c.execute("SELECT score_version FROM trends").fetchone()
    assert row == (1,)


def test_breakout_ranks_above_weak_trickle(conn: psycopg.Connection) -> None:
    seed_world(conn)
    rows = {r.name: r for r in score_day(conn, DAY, top_k=50)}
    assert rows["Rust"].score > rows["Deno"].score > 0


def test_pipeline_saves_current_version_once_per_day(
    conn: psycopg.Connection, db_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from src.gateway import DatabaseGateway
    from src.pipeline.main import _emergence_trends

    monkeypatch.setitem(globals(), "DAY", datetime.now(UTC).date())
    seed_world(conn)
    db = DatabaseGateway(db_url)
    first = _emergence_trends(db)
    second = _emergence_trends(db)
    assert [t.name for t in first] == [t.name for t in second]
    assert first[0].name == "Rust"
    rows = conn.execute("SELECT name, score_version FROM trends").fetchall()
    assert len(rows) == len(first)
    assert {r[1] for r in rows} == {CURRENT_SCORE_VERSION}


def test_details_recompute_the_score(conn: psycopg.Connection) -> None:
    import math

    from src.analysis.emergence import DIVERSITY_FULL, SCALE, SMOOTHING, VOLUME_HALF

    seed_world(conn)
    rows = score_day(conn, DAY, top_k=50)
    assert rows
    for t in rows:
        d = t.details
        assert d is not None
        assert d["recent_mentions"] == t.mentions
        assert d["sources"] == t.sources
        assert d["expected_weekly"] == pytest.approx(d["baseline_weekly"] * d["volume_factor"])
        lift = math.log2((d["recent_mentions"] + SMOOTHING) / (d["expected_weekly"] + SMOOTHING))
        volume = d["recent_mentions"] / (d["recent_mentions"] + VOLUME_HALF)
        diversity = 0.5 + 0.5 * min(len(d["sources"]), DIVERSITY_FULL) / DIVERSITY_FULL
        raw = max(lift, 0) * volume * diversity * d["quality"]
        assert raw == pytest.approx(d["raw"])
        assert round(100 * (1 - math.exp(-raw / SCALE)), 1) == t.score
        assert d["lift"] == pytest.approx(lift)
        assert d["volume_weight"] == pytest.approx(volume)
        assert d["diversity"] == pytest.approx(diversity)
        assert d["active_days"] >= 2
        json.dumps(d)


def test_backfill_and_gateway_persist_details(conn: psycopg.Connection, db_url: str) -> None:
    from src.gateway import DatabaseGateway
    from src.models import Trend

    seed_world(conn)
    backfill(conn, DAY, DAY)
    conn.commit()
    rows = conn.execute("SELECT name, details FROM trends").fetchall()
    assert rows and all(r[1]["recent_mentions"] >= 5 for r in rows)
    expected = {t.name: t.details for t in score_day(conn, DAY)}
    for name, details in rows:
        assert details["raw"] == pytest.approx(expected[name]["raw"])
    db = DatabaseGateway(db_url)
    db.save_trends([Trend("A", 1, 1.0, 1.0), Trend("B", 1, 1.0, 1.0, details={"raw": 1.5})])
    got = dict(conn.execute("SELECT name, details FROM trends WHERE name IN ('A','B')").fetchall())
    assert got == {"A": None, "B": {"raw": 1.5}}


def test_backfill_many_days_is_fast(conn: psycopg.Connection) -> None:
    import time

    seed_world(conn)
    t0 = time.perf_counter()
    n = backfill(conn, DAY - timedelta(days=59), DAY)
    elapsed = time.perf_counter() - t0
    assert n > 0
    assert elapsed < 30
    assert backfill(conn, DAY - timedelta(days=59), DAY) == n


def test_migration_025_is_idempotent(db_url: str) -> None:
    from src.infra.migrate import migration_files

    path = next(f for f in migration_files() if f.name.startswith("025_"))
    with psycopg.connect(db_url) as c:
        c.execute(path.read_text())
        c.execute(path.read_text())
        c.execute("INSERT INTO trends (name) VALUES ('x')")
        row = c.execute("SELECT details FROM trends").fetchone()
    assert row == (None,)


def test_explain_breakdown() -> None:
    from api.routes.trends import explain_breakdown

    full = {"recent_mentions": 52, "expected_weekly": 7.6, "sources": ["a", "b", "c"]}
    assert (
        explain_breakdown(full)
        == "52 mentions this week vs about 8 expected; discussed on 3 sources."
    )
    assert explain_breakdown({"recent_mentions": 6, "expected_weekly": 0.1, "sources": ["a"]}) == (
        "6 mentions this week vs fewer than 1 expected; discussed on 1 source."
    )
    assert explain_breakdown({"sources": ["a", "b"]}) == "discussed on 2 sources."
    assert explain_breakdown({}) is None
    assert explain_breakdown(None) is None


def _detail(db_url: str, name: str) -> dict:
    import asyncio

    from api.cache import _cache
    from api.routes import trends as routes

    async def run() -> dict:
        _cache.clear()
        async with await psycopg.AsyncConnection.connect(
            db_url, row_factory=psycopg.rows.dict_row
        ) as c:
            return await routes.get_trend_detail(
                name=name, granularity="weekly", repo=Trends(c), conn=c
            )

    return asyncio.run(run())


def test_detail_returns_breakdown_and_explanation(
    db_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from api.routes import trends as routes

    monkeypatch.setenv("DATABASE_URL", db_url)
    monkeypatch.setattr(routes, "_correlations", None, raising=False)
    details = {"recent_mentions": 52, "expected_weekly": 7.6, "sources": ["a", "b", "c"]}
    with psycopg.connect(db_url) as c:
        c.execute(
            "INSERT INTO trends (name, mentions, score, score_version, details, calculated_at) "
            "VALUES ('Python', 40, 10, 2, NULL, NOW() - interval '1 day')"
        )
        c.execute(
            "INSERT INTO trends (name, mentions, score, score_version, details) "
            "VALUES ('Python', 52, 50, 2, %s::jsonb)",
            (json.dumps(details),),
        )
        c.execute(
            "INSERT INTO trends (name, mentions, score, score_version) VALUES ('Rust', 5, 5, 2)"
        )
        c.commit()
    out = _detail(db_url, "python")
    assert out["breakdown"] == details
    assert (
        out["explanation"] == "52 mentions this week vs about 8 expected; discussed on 3 sources."
    )
    assert out["trend"]["score_version"] == CURRENT_SCORE_VERSION
    assert "details" not in out["trend"]
    old = _detail(db_url, "rust")
    assert old["breakdown"] is None and old["explanation"] is None
