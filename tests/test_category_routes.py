"""Category-aware API routes use approved keywords only, never legacy ones."""

from __future__ import annotations

import asyncio
from typing import Any

import psycopg
from psycopg.rows import dict_row

from api.cache import _cache
from api.routes.categories import get_categories
from api.routes.trends import get_trends, get_trends_by_category


def _seed(url: str) -> None:
    with psycopg.connect(url) as c:
        # 'unity' is curated as gaming (approved keyword). Add a stale legacy row
        # putting it in 'languages', as prod has.
        c.execute(
            "INSERT INTO category_keywords (category_id, keyword, status) "
            "SELECT id, 'unity', 'legacy' FROM categories WHERE name = 'languages'"
        )
        c.execute(
            "INSERT INTO trends (name, mentions, growth_pct, score, sources, calculated_at, "
            "score_version) VALUES ('Unity', 5, 10, 100, ARRAY['hackernews'], NOW(), 2)"
        )
        c.commit()


async def _call(url: str, fn: Any, **kwargs: Any) -> Any:
    _cache.clear()
    async with await psycopg.AsyncConnection.connect(url, row_factory=dict_row) as conn:
        return await fn(conn=conn, **kwargs)


def test_trends_category_comes_from_approved_keyword(db_url: str) -> None:
    _seed(db_url)
    out = asyncio.run(_call(db_url, get_trends, days=7, limit=10, category=None))
    assert [(t["name"], t["category"]) for t in out["trends"]] == [("Unity", "gaming")]


def test_trends_category_filter_ignores_legacy(db_url: str) -> None:
    _seed(db_url)
    langs = asyncio.run(_call(db_url, get_trends, days=7, limit=10, category="languages"))
    gaming = asyncio.run(_call(db_url, get_trends, days=7, limit=10, category="gaming"))
    assert langs["trends"] == []
    assert [t["name"] for t in gaming["trends"]] == ["Unity"]


def test_by_category_and_categories_ignore_legacy(db_url: str) -> None:
    _seed(db_url)
    grouped = asyncio.run(_call(db_url, get_trends_by_category, days=7, limit=5))
    cats = asyncio.run(_call(db_url, get_categories))
    assert "Unity" in str(grouped)
    by_name = {c["name"]: c for c in cats["categories"]}
    assert [t["name"] for t in by_name["gaming"]["top_trends"]] == ["Unity"]
    assert by_name["languages"]["top_trends"] == []


def test_categories_top_trends_are_distinct(db_url: str) -> None:
    with psycopg.connect(db_url) as c:
        for score, age in ((70, 0), (60, 1), (50, 2)):
            c.execute(
                "INSERT INTO trends (name, mentions, growth_pct, score, sources, calculated_at, "
                "score_version) VALUES ('Unity', 5, 10, %s, ARRAY['hackernews'], "
                "NOW() - make_interval(days => %s), 2)",
                (score, age),
            )
        c.commit()
    cats = asyncio.run(_call(db_url, get_categories))
    gaming = next(c for c in cats["categories"] if c["name"] == "gaming")
    assert gaming["top_trends"] == [{"name": "Unity", "score": 70}]
