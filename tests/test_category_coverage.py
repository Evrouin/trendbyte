"""Category coverage: exact counts, thresholds, and additive API fields."""

from __future__ import annotations

import asyncio
from typing import Any

import psycopg
from psycopg.rows import dict_row

from api.cache import _cache
from api.routes.categories import get_categories
from api.routes.transparency import get_methodology
from api.routes.trends import get_trends_by_category
from src.transparency import coverage as cov
from src.transparency.coverage import category_coverage


def _tech(c: psycopg.Connection[Any], cat: str, name: str, alias_status: str = "approved") -> int:
    row = c.execute(
        "INSERT INTO tech_names (canonical_name, category_id, category_status) "
        "SELECT %s, id, 'approved' FROM categories WHERE name = %s RETURNING id",
        (name, cat),
    ).fetchone()
    assert row
    c.execute(
        "INSERT INTO tech_aliases (tech_id, alias, status) VALUES (%s, %s, %s)",
        (row[0], name.lower(), alias_status),
    )
    return int(row[0])


def _mention(
    c: psycopg.Connection[Any], techs: list[int], days: int, kind: str = "discussion"
) -> None:
    row = c.execute(
        "INSERT INTO mentions (source, name, url, collected_at, kind) "
        "VALUES ('hackernews', 'x', 'u' || nextval('mentions_id_seq'), "
        "NOW() - make_interval(days => %s), %s) RETURNING id",
        (days, kind),
    ).fetchone()
    assert row
    for t in techs:
        c.execute(
            "INSERT INTO mention_tech (mention_id, tech_id, extractor_version) VALUES (%s,%s,'t')",
            (row[0], t),
        )


def _seed(url: str) -> None:
    with psycopg.connect(url) as c:
        c.execute("DELETE FROM mention_tech")
        c.execute("DELETE FROM mentions")
        c.execute("DELETE FROM trends")
        c.execute("DELETE FROM tech_aliases")
        c.execute("DELETE FROM tech_names")
        c.execute("INSERT INTO categories (name) VALUES ('empty_cat') ON CONFLICT DO NOTHING")
        # gaming: 6 techs with activity and 60 mentions -> sufficient
        big = [_tech(c, "gaming", f"G{i}") for i in range(6)]
        for i in range(60):
            _mention(c, [big[i % 6]], 5)
        _mention(c, [big[0]], 45)  # outside the 30 d window
        _mention(c, [big[0]], 2, kind="repo_language")  # not discussion
        # security: 2 techs, 3 active-ish: only 2 active; one mention links two techs
        s1, s2 = _tech(c, "security", "S1"), _tech(c, "security", "S2")
        _tech(c, "security", "S3")  # no mentions
        _tech(c, "security", "S4", alias_status="candidate")  # not counted
        _mention(c, [s1, s2], 3)
        _mention(c, [s1], 4)
        for name, days in (("G0", 10), ("G1", 100), ("S1", 20)):
            c.execute(
                "INSERT INTO trends (name, mentions, growth_pct, score, sources, calculated_at, "
                "score_version) VALUES (%s, 1, 1, 1, ARRAY['hackernews'], "
                "NOW() - make_interval(days => %s), 2)",
                (name, days),
            )
        c.execute(
            "INSERT INTO trends (name, mentions, growth_pct, score, sources, calculated_at, "
            "score_version) VALUES ('S1', 1, 1, 1, ARRAY['hackernews'], NOW(), 1)"
        )
        c.commit()


async def _call(url: str, fn: Any, **kwargs: Any) -> Any:
    _cache.clear()
    async with await psycopg.AsyncConnection.connect(url, row_factory=dict_row) as conn:
        return await fn(conn=conn, **kwargs)


def test_counts_and_sufficiency(db_url: str) -> None:
    _seed(db_url)
    out = asyncio.run(_call(db_url, category_coverage))
    assert out["gaming"] == {
        "techs": 6,
        "active_techs_30d": 6,
        "mentions_30d": 60,
        "trend_rows_90d": 1,
        "sufficient": True,
        "reason": None,
    }
    sec = out["security"]
    assert (sec["techs"], sec["active_techs_30d"], sec["mentions_30d"]) == (3, 2, 2)
    assert sec["trend_rows_90d"] == 1
    assert sec["sufficient"] is False
    assert sec["reason"].startswith(
        "Only 2 technologies had activity in the last 30 days (minimum 5)."
    )


def test_zero_tech_category_is_present(db_url: str) -> None:
    _seed(db_url)
    out = asyncio.run(_call(db_url, category_coverage))
    assert out["empty_cat"]["techs"] == 0
    assert out["empty_cat"]["sufficient"] is False
    assert out["empty_cat"]["reason"]


def test_routes_add_coverage_and_keep_fields(db_url: str) -> None:
    _seed(db_url)
    cats = asyncio.run(_call(db_url, get_categories))["categories"]
    assert all({"name", "keyword_count", "top_trends", "coverage"} <= set(c) for c in cats)
    grouped = asyncio.run(_call(db_url, get_trends_by_category, days=7, limit=5))["categories"]
    assert all({"category", "trends", "coverage"} <= set(c) for c in grouped)
    assert {c["name"]: c["coverage"] for c in cats}["gaming"]["mentions_30d"] == 60
    assert {c["category"]: c["coverage"] for c in grouped}["security"]["active_techs_30d"] == 2


def test_methodology_thresholds(db_url: str) -> None:
    _seed(db_url)
    out = asyncio.run(_call(db_url, get_methodology, source="rule"))
    block = out["categories"]
    assert block["thresholds"] == {
        "min_active_techs_30d": cov.MIN_ACTIVE_TECHS_30D,
        "min_mentions_30d": cov.MIN_MENTIONS_30D,
    }
    assert "limited data" in block["explanation"]
    assert block["coverage"]["gaming"]["techs"] == 6
    assert {"score", "labels", "sources", "coverage", "review"} <= set(out)


def test_mentions_from_warming_up_feeds_are_not_counted(db_url: str) -> None:
    """A fresh backfill must not mark a category sufficient before scores can use it."""
    _seed(db_url)
    with psycopg.connect(db_url) as c:
        c.execute("DELETE FROM feeds WHERE feed LIKE 'devto:tag:%%'")
        c.execute(
            "INSERT INTO feeds (feed, source, started_at, backfilled_from) VALUES "
            "('devto:tag:security', 'devto', NOW(), NULL), "  # incomplete backfill: warming up
            "('devto:tag:web3', 'devto', NOW(), (NOW() - INTERVAL '60 days')::date)"  # complete
        )
        sec = [
            r[0]
            for r in c.execute(
                "SELECT id FROM tech_names WHERE canonical_name IN ('S1','S2')"
            ).fetchall()
        ]
        for i in range(100):
            _mention(c, [sec[i % 2]], 3)
        c.execute(
            "UPDATE mentions SET feed = 'devto:tag:security' WHERE id IN "
            "(SELECT id FROM mentions ORDER BY id DESC LIMIT 100)"
        )
        # backfilled 60 days ago: a mention 3 days old is 57 days past it, so it counts
        _mention(c, [sec[0]], 3)
        c.execute(
            "UPDATE mentions SET feed = 'devto:tag:web3' WHERE id = (SELECT MAX(id) FROM mentions)"
        )
        c.commit()
    sec_cov = asyncio.run(_call(db_url, category_coverage))["security"]
    assert sec_cov["mentions_30d"] == 3  # 2 seeded + 1 from the backfilled feed
    assert sec_cov["sufficient"] is False
