"""GET /api/news through the real FastAPI app: search, filters, validation, cache keys."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import psycopg
import pytest
from fastapi.testclient import TestClient

from api.app import create_app
from api.cache import _cache
from api.ratelimit import limiter
from api.settings import get_settings


def _seed(url: str) -> None:
    now = datetime.now(UTC)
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
        rows = [
            ("reddit", "Laravel", "u-lv", "Laravel rebuilt in Rust", now - timedelta(days=10)),
            ("devto", "Python", "u-py-lv", "Using Python with laravel", now - timedelta(days=9)),
            ("devto", "Python", "u-old", "Older python post", now - timedelta(days=20)),
        ]
        for i in range(200):
            rows.append(
                ("hackernews", "Python", f"u{i}", "Python news", now - timedelta(minutes=i))
            )
        for source, name, url_, desc, at in rows:
            c.execute(
                "INSERT INTO mentions (source, name, url, description, collected_at) "
                "VALUES (%s, %s, %s, %s, %s)",
                (source, name, url_, desc, at),
            )


def _day(days_ago: int) -> str:
    return (datetime.now(UTC) - timedelta(days=days_ago)).date().isoformat()


@pytest.fixture
def client(db_url: str, monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    monkeypatch.setenv("DATABASE_URL", db_url)
    monkeypatch.delenv("RATE_LIMIT_ENABLED", raising=False)
    get_settings.cache_clear()
    limiter.reset()
    _cache.clear()
    _seed(db_url)
    with TestClient(create_app(), base_url="https://testserver") as c:
        yield c
    get_settings.cache_clear()
    _cache.clear()


def _urls(client: TestClient, **params: Any) -> set[str]:
    r = client.get("/api/news", params=params)
    assert r.status_code == 200, r.text
    return {n["url"] for n in r.json()["news"]}


def test_search_finds_post_beyond_newest_150(client: TestClient) -> None:
    assert "u-lv" not in _urls(client, limit=150)
    assert _urls(client, q="laravel", limit=150) == {"u-lv", "u-py-lv"}


def test_q_source_and_dates_combine(client: TestClient) -> None:
    assert _urls(client, q="laravel", source="devto") == {"u-py-lv"}
    assert _urls(client, q="laravel", from_date=_day(9)) == {"u-py-lv"}
    assert _urls(client, q="laravel", to_date=_day(10)) == {"u-lv"}
    assert _urls(client, q="laravel", source="reddit", from_date=_day(11), to_date=_day(9)) == {
        "u-lv"
    }


def test_date_range_filters_without_q(client: TestClient) -> None:
    assert _urls(client, limit=200, from_date=_day(30), to_date=_day(15)) == {"u-old"}


def test_limit_is_capped_at_200(client: TestClient) -> None:
    assert client.get("/api/news", params={"limit": 201}).status_code == 422
    r = client.get("/api/news", params={"limit": 200})
    assert r.status_code == 200
    assert r.json()["count"] == 200


def test_limit_lower_bound(client: TestClient) -> None:
    assert client.get("/api/news", params={"limit": 0}).status_code == 422


@pytest.mark.parametrize("field", ["from_date", "to_date"])
@pytest.mark.parametrize("bad", ["abc", "2026-13-45", "2026-02-30", "20260101", "2026-1-1", ""])
def test_malformed_date_is_422(client: TestClient, field: str, bad: str) -> None:
    if bad == "":
        # an empty value means "no filter", as before
        assert client.get("/api/news", params={field: bad}).status_code == 200
        return
    r = client.get("/api/news", params={field: bad})
    assert r.status_code == 422
    assert r.json()["detail"][0]["loc"] == ["query", field]


def test_blank_q_is_ignored(client: TestClient) -> None:
    assert _urls(client, q="   ", limit=200) == _urls(client, limit=200)


def test_q_over_100_chars_is_422(client: TestClient) -> None:
    assert client.get("/api/news", params={"q": "a" * 100}).status_code == 200
    assert client.get("/api/news", params={"q": "a" * 101}).status_code == 422


def test_response_shape(client: TestClient) -> None:
    body = client.get("/api/news", params={"q": "laravel"}).json()
    assert set(body) == {"news", "count"}
    assert body["count"] == len(body["news"]) == 2


def test_cache_separates_different_q(client: TestClient) -> None:
    assert _urls(client, q="laravel") == {"u-lv", "u-py-lv"}
    assert _urls(client, q="rust") == {"u-lv"}
    assert _urls(client, q="laravel") == {"u-lv", "u-py-lv"}


def test_cache_separates_different_dates(client: TestClient) -> None:
    assert _urls(client, q="laravel", from_date=_day(9)) == {"u-py-lv"}
    assert _urls(client, q="laravel", from_date=_day(11)) == {"u-lv", "u-py-lv"}
    assert _urls(client, q="laravel", to_date=_day(10)) == {"u-lv"}
    assert _urls(client, q="laravel", to_date=_day(5)) == {"u-lv", "u-py-lv"}
