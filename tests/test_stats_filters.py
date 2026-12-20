"""Stats and labeled predictions count only approved names (and active predictions)."""

from __future__ import annotations

import asyncio
from typing import Any

import psycopg
from psycopg.rows import dict_row

from api.cache import _cache
from api.routes.stats import get_mentions_repo, get_stats
from src.repository import Predictions


def _seed(url: str) -> None:
    with psycopg.connect(url) as c:
        for name in ("Python", "house"):
            c.execute(
                "INSERT INTO trends (name, mentions, growth_pct, score, sources, calculated_at, "
                "score_version) VALUES (%s, 5, 10, 100, ARRAY['hackernews'], NOW(), 2)",
                (name,),
            )
            c.execute(
                "INSERT INTO predictions (name, confidence, status) VALUES (%s, 0.9, 'active')",
                (name,),
            )
        c.execute(
            "INSERT INTO predictions (name, confidence, status) VALUES ('Rust', 0.5, 'rejected')"
        )
        # an approved name that only has legacy (v1) trend rows must not be counted
        c.execute(
            "INSERT INTO trends (name, mentions, growth_pct, score, sources, calculated_at, "
            "score_version) VALUES ('Go', 5, 10, 100000, ARRAY['hackernews'], NOW(), 1)"
        )
        c.commit()


async def _stats(url: str) -> dict[str, Any]:
    _cache.clear()
    async with await psycopg.AsyncConnection.connect(url, row_factory=dict_row) as conn:
        return await get_stats(conn=conn, mentions_repo=await get_mentions_repo(conn))


async def _labeled(url: str) -> list[dict[str, Any]]:
    async with await psycopg.AsyncConnection.connect(url, row_factory=dict_row) as conn:
        return await Predictions(conn).get_labeled()


def test_stats_count_only_approved_names(db_url: str) -> None:
    _seed(db_url)
    out = asyncio.run(_stats(db_url))
    assert out["total_trends"] == 1
    assert out["total_predictions"] == 1


def test_get_labeled_only_active_approved(db_url: str) -> None:
    _seed(db_url)
    rows = asyncio.run(_labeled(db_url))
    assert [r["name"] for r in rows] == ["Python"]


def test_weekly_trends_use_current_score_version_only(db_url: str) -> None:
    from src.gateway import DatabaseGateway

    _seed(db_url)
    names = [r["name"] for r in DatabaseGateway(db_url).get_weekly_trends(limit=10)]
    assert names == ["Python"]
