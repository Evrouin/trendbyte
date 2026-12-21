"""GET /api/status: freshness of datasets and sources."""

from __future__ import annotations

import asyncio
from typing import Any

import psycopg
from psycopg.rows import dict_row

from api.cache import _cache
from api.routes.transparency import get_status
from src.score_version import CURRENT_SCORE_VERSION

REQUIRED = ("hackernews", "reddit")


def _mention(c: psycopg.Connection[Any], source: str, hours_ago: float) -> None:
    c.execute(
        "INSERT INTO mentions (source, name, url, collected_at) "
        "VALUES (%s, 'Python', '', NOW() - make_interval(secs => %s))",
        (source, hours_ago * 3600),
    )


def _seed(url: str, mention_hours: dict[str, float], trends_hours: float = 2) -> None:
    with psycopg.connect(url) as c:
        for source, hours in mention_hours.items():
            _mention(c, source, hours)
        c.execute(
            "INSERT INTO trends (name, score, calculated_at, score_version) "
            "VALUES ('Python', 50, NOW() - make_interval(secs => %s), %s)",
            (trends_hours * 3600, CURRENT_SCORE_VERSION),
        )
        c.execute(
            "INSERT INTO predictions (name, confidence, predicted_at) "
            "VALUES ('Python', 0.5, NOW() - interval '3 hours')"
        )
        c.execute(
            "INSERT INTO model_registry (name, version, artifact, artifact_format, is_active) "
            "VALUES ('trend', 3, ''::bytea, 'joblib', TRUE), "
            "('trend', 2, ''::bytea, 'joblib', FALSE)"
        )
        c.commit()


async def _status(url: str) -> dict[str, Any]:
    _cache.clear()
    async with await psycopg.AsyncConnection.connect(url, row_factory=dict_row) as conn:
        return await get_status(conn=conn, required=REQUIRED)


def test_status_ok_when_everything_is_fresh(db_url: str) -> None:
    _seed(db_url, {"hackernews": 1, "reddit": 2})
    out = asyncio.run(_status(db_url))
    assert out["overall"] == "ok"
    assert out["datasets"]["mentions"]["stale"] is False
    assert out["datasets"]["trends"]["stale"] is False
    assert out["datasets"]["predictions"]["stale"] is False
    assert out["datasets"]["daily_stats"] == {"last_day": None, "stale": True}
    by_name = {s["name"]: s for s in out["sources"]}
    assert by_name["hackernews"]["mentions_24h"] == 1
    assert by_name["reddit"]["stale"] is False
    assert out["models"] == [
        {"name": "trend", "version": 3, "created_at": out["models"][0]["created_at"]}
    ]


def test_status_degraded_when_a_required_source_is_silent(db_url: str) -> None:
    _seed(db_url, {"hackernews": 1, "reddit": 60})
    out = asyncio.run(_status(db_url))
    assert out["overall"] == "degraded"
    by_name = {s["name"]: s for s in out["sources"]}
    assert by_name["reddit"]["stale"] is True
    assert by_name["reddit"]["mentions_24h"] == 0


def test_status_degraded_when_a_required_source_never_reported(db_url: str) -> None:
    _seed(db_url, {"hackernews": 1})
    out = asyncio.run(_status(db_url))
    assert out["overall"] == "degraded"
    reddit = next(s for s in out["sources"] if s["name"] == "reddit")
    assert reddit == {"name": "reddit", "last_at": None, "mentions_24h": 0, "stale": True}


def test_status_stale_when_trends_are_old(db_url: str) -> None:
    _seed(db_url, {"hackernews": 1, "reddit": 1}, trends_hours=48)
    out = asyncio.run(_status(db_url))
    assert out["overall"] == "stale"
    assert out["datasets"]["trends"]["stale"] is True


def test_status_stale_when_mentions_are_old(db_url: str) -> None:
    _seed(db_url, {"hackernews": 40, "reddit": 40})
    out = asyncio.run(_status(db_url))
    assert out["overall"] == "stale"


def test_status_ignores_old_score_versions(db_url: str) -> None:
    _seed(db_url, {"hackernews": 1, "reddit": 1}, trends_hours=48)
    with psycopg.connect(db_url) as c:
        c.execute(
            "INSERT INTO trends (name, score, calculated_at, score_version) "
            "VALUES ('Old', 1, NOW(), %s)",
            (CURRENT_SCORE_VERSION - 1,),
        )
        c.commit()
    assert asyncio.run(_status(db_url))["datasets"]["trends"]["stale"] is True


def test_status_on_empty_database(db_url: str) -> None:
    out = asyncio.run(_status(db_url))
    assert out["overall"] == "stale"
    assert out["models"] == []
