"""Server-side news search: finds posts beyond the newest page, literally and case-insensitively."""

from __future__ import annotations

import asyncio
from typing import Any

import psycopg
import pytest
from psycopg.rows import dict_row

from src.repository import Mentions


def _seed(url: str) -> None:
    with psycopg.connect(url) as c:
        for t in ("mention_tech", "mentions", "tech_aliases", "tech_names"):
            c.execute(f"DELETE FROM {t}")  # noqa: S608 - fixed table names
        for name in ("Laravel", "Python"):
            row = c.execute(
                "INSERT INTO tech_names (canonical_name) VALUES (%s) RETURNING id", (name,)
            ).fetchone()
            assert row
            c.execute(
                "INSERT INTO tech_aliases (tech_id, alias, status) VALUES (%s, %s, 'approved')",
                (row[0], name.lower()),
            )
        # one old Laravel post, buried under 200 newer Python posts
        c.execute(
            "INSERT INTO mentions (source, name, url, description, collected_at) VALUES "
            "('reddit', 'Laravel', 'u-lv', 'Laravel rebuilt in Rust', NOW() - INTERVAL '10 days')"
        )
        c.execute(
            "INSERT INTO mentions (source, name, url, description, collected_at) VALUES "
            "('devto', 'Python', 'u-py-lv', 'Using Python with laravel queues', NOW() - INTERVAL '9 days')"
        )
        c.execute(
            "INSERT INTO mentions (source, name, url, description, collected_at) VALUES "
            "('devto', 'Python', 'u-pct', '100% faster python_tips', NOW() - INTERVAL '8 days')"
        )
        for i in range(200):
            c.execute(
                "INSERT INTO mentions (source, name, url, description, collected_at) VALUES "
                "('hackernews', 'Python', %s, 'Python news', NOW() - make_interval(mins => %s))",
                (f"u{i}", i),
            )


def _recent(url: str, **kwargs: Any) -> list[dict[str, Any]]:
    async def run() -> list[dict[str, Any]]:
        async with await psycopg.AsyncConnection.connect(url, row_factory=dict_row) as conn:
            return await Mentions(conn).get_recent(**kwargs)

    return asyncio.run(run())


def test_without_q_old_posts_fall_outside_the_page(db_url: str) -> None:
    _seed(db_url)
    assert "u-lv" not in {r["url"] for r in _recent(db_url, limit=150)}


def test_q_finds_old_posts_by_name_and_title_case_insensitively(db_url: str) -> None:
    _seed(db_url)
    urls = {r["url"] for r in _recent(db_url, limit=150, q="LARAVEL")}
    assert urls == {"u-lv", "u-py-lv"}  # name match and title match


def test_q_combines_with_source_filter(db_url: str) -> None:
    _seed(db_url)
    assert [r["url"] for r in _recent(db_url, q="laravel", source="devto")] == ["u-py-lv"]


def test_q_matches_wildcards_literally(db_url: str) -> None:
    _seed(db_url)
    assert [r["url"] for r in _recent(db_url, q="100%")] == ["u-pct"]
    assert [r["url"] for r in _recent(db_url, q="python_tips")] == ["u-pct"]
    assert _recent(db_url, q="%") != [] and len(_recent(db_url, q="%", limit=500)) == 1
    assert _recent(db_url, q="_aravel") == []


def test_blank_q_is_ignored(db_url: str) -> None:
    _seed(db_url)
    assert len(_recent(db_url, q="   ", limit=500)) == len(_recent(db_url, limit=500))


def test_route_cache_keys_on_q(db_url: str, monkeypatch: pytest.MonkeyPatch) -> None:
    from api.cache import _cache
    from api.routes.news import get_latest_news

    _seed(db_url)
    _cache.clear()

    async def call(q: str) -> list[str]:
        async with await psycopg.AsyncConnection.connect(db_url, row_factory=dict_row) as conn:
            out = await get_latest_news(
                source=None, limit=150, from_date=None, to_date=None, q=q, repo=Mentions(conn)
            )
        return sorted(r["url"] for r in out["news"])

    assert asyncio.run(call("laravel")) == ["u-lv", "u-py-lv"]
    assert asyncio.run(call("100%")) == ["u-pct"]  # not the cached laravel answer
