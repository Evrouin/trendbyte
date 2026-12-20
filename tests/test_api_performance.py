"""API latency guards: working cache keys, shared correlations, no event-loop blocking."""

from __future__ import annotations

import asyncio
import time
from typing import Any

import psycopg
import pytest
from psycopg.rows import dict_row

import api.routes.trends as trends_routes
from api.cache import _cache, cached
from src.repository import Trends


def test_cache_key_ignores_per_request_objects() -> None:
    calls = 0

    class Repo:  # a new instance per request, like FastAPI dependencies
        pass

    @cached
    async def endpoint(limit: int, repo: Repo) -> int:
        nonlocal calls
        calls += 1
        return limit

    repos = [Repo(), Repo(), Repo()]  # alive at once, as with concurrent requests

    async def run() -> None:
        _cache.clear()
        await endpoint(limit=5, repo=repos[0])
        await endpoint(limit=5, repo=repos[1])
        await endpoint(limit=6, repo=repos[2])

    asyncio.run(run())
    assert calls == 2


def _seed(url: str) -> None:
    with psycopg.connect(url) as c:
        c.execute(
            "INSERT INTO trends (name, mentions, growth_pct, score, sources, calculated_at, "
            "score_version) VALUES ('Anthropic', 5, 10, 100, ARRAY['hackernews'], NOW(), 2)"
        )
        c.commit()


@pytest.fixture
def detail_env(db_url: str, monkeypatch: pytest.MonkeyPatch) -> str:
    _seed(db_url)
    monkeypatch.setenv("DATABASE_URL", db_url)
    monkeypatch.setattr(trends_routes, "_correlations", None, raising=False)
    _cache.clear()
    return db_url


async def _detail(url: str, name: str = "anthropic") -> dict[str, Any]:
    async with await psycopg.AsyncConnection.connect(url, row_factory=dict_row) as conn:
        return await trends_routes.get_trend_detail(
            name=name, granularity="weekly", repo=Trends(conn), conn=conn
        )


def test_detail_computes_correlations_once(
    detail_env: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = 0

    def fake_correlations() -> list[dict[str, Any]]:
        nonlocal calls
        calls += 1
        return [{"tech_a": "anthropic", "tech_b": "openai", "correlation": 0.9}]

    monkeypatch.setattr("src.analysis.correlation.find_correlations", fake_correlations)

    async def run() -> tuple[dict[str, Any], dict[str, Any]]:
        first = await _detail(detail_env, "anthropic")
        _cache.clear()  # force the route to run again; correlations stay cached
        second = await _detail(detail_env, "Anthropic")
        return first, second

    first, second = asyncio.run(run())
    assert calls == 1
    assert first["trend"]["name"] == "Anthropic"
    assert any(r["score"] == 0.9 for r in second["related"])


def test_slow_correlations_do_not_block_other_requests(
    detail_env: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    def slow_correlations() -> list[dict[str, Any]]:
        time.sleep(1.0)
        return []

    monkeypatch.setattr("src.analysis.correlation.find_correlations", slow_correlations)

    async def run() -> float:
        start = time.monotonic()
        detail = asyncio.create_task(_detail(detail_env))
        await asyncio.sleep(0.2)  # a concurrent cheap request
        other_done = time.monotonic() - start
        await detail
        return other_done

    assert asyncio.run(run()) < 0.8
