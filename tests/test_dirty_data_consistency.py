"""Every name a list surfaces resolves on its detail page; junk never leaks; migration 032."""

from __future__ import annotations

import importlib
import re
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import psycopg
import pytest
from fastapi.testclient import TestClient

from api.cache import _cache
from api.ratelimit import limiter
from api.routes import content as content_routes, trends as trends_routes
from api.settings import get_settings

app_module = importlib.import_module("api.app")

JUNK = ("3rd", "week", "Junkpad")
NOW = datetime.now(UTC)


def slug(name: str) -> str:
    return re.sub(r"\s+", "-", name.lower().replace("#", "sharp").replace("++", "plusplus"))


def _tech(c: psycopg.Connection[Any], name: str, *aliases: str, status: str = "approved") -> int:
    row = c.execute(
        "INSERT INTO tech_names (canonical_name) VALUES (%s) RETURNING id", (name,)
    ).fetchone()
    assert row
    for alias in (name.lower(), *aliases):
        c.execute(
            "INSERT INTO tech_aliases (tech_id, alias, status) VALUES (%s, %s, %s)",
            (row[0], alias, status),
        )
    return int(row[0])


def _mention(
    c: psycopg.Connection[Any], name: str, week: int, tech_id: int | None, stars: int = 1
) -> None:
    row = c.execute(
        "INSERT INTO mentions (source, name, url, description, stars, collected_at) "
        "VALUES ('hackernews', %s, %s, 'about it', %s, %s) RETURNING id",
        (name, f"http://x/{name}/{week}/{stars}", stars, NOW - timedelta(weeks=week, hours=1)),
    ).fetchone()
    assert row
    if tech_id is not None:
        c.execute(
            "INSERT INTO mention_tech (mention_id, tech_id, extractor_version) "
            "VALUES (%s, %s, 'test')",
            (row[0], tech_id),
        )


def seed(url: str) -> None:
    """Alpha has trend rows; Beta is approved without any; Gamma only a candidate alias."""
    with psycopg.connect(url) as c:
        alpha = _tech(c, "Alpha")
        beta = _tech(c, "Beta", "betalias")
        gamma = _tech(c, "Gamma", status="candidate")
        _tech(c, "Dot.Net Core")
        _tech(c, "Foo#")
        _tech(c, "Bar++")
        for w, n in enumerate([1, 3, 2, 5, 4, 6]):
            for tech, name in ((alpha, "Alpha"), (beta, "Beta")):
                for i in range(n):
                    _mention(c, name, w, tech, stars=i + 1)
            for i in range(n):  # unreviewed junk moving exactly like Alpha
                _mention(c, "3rd", w, None, stars=i)
        _mention(c, "Gamma", 0, gamma)
        c.execute(
            "INSERT INTO tech_daily_stats (tech_id, day, mentions, discussion_mentions, sources, "
            "first_seen) VALUES (%s, (NOW() AT TIME ZONE 'UTC')::date - %s, 4, 3, 1, "
            "(NOW() AT TIME ZONE 'UTC')::date - 40)",
            (beta, 2),
        )
        c.execute(
            "INSERT INTO tech_daily_stats (tech_id, day, mentions, discussion_mentions, sources, "
            "first_seen) VALUES (%s, (NOW() AT TIME ZONE 'UTC')::date - 30, 9, 9, 1, "
            "(NOW() AT TIME ZONE 'UTC')::date - 40)",
            (beta,),
        )
        for name, version in (
            ("Alpha", 2),
            ("Alpha", 1),
            ("Gamma", 2),
            ("Junkpad", 1),
            ("Junkpad", 2),
            ("week", 1),
        ):
            c.execute(
                "INSERT INTO trends (name, mentions, growth_pct, score, sources, score_version, "
                "calculated_at) VALUES (%s, 5, 1, 50, ARRAY['hackernews'], %s, NOW())",
                (name, version),
            )
        for name in ("Alpha", "Beta", "Junkpad"):
            c.execute(
                "INSERT INTO predictions (name, confidence, status) VALUES (%s, 0.9, 'active')",
                (name,),
            )
        c.commit()


@pytest.fixture
def client(db_url: str, monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    monkeypatch.setenv("DATABASE_URL", db_url)
    monkeypatch.delenv("RATE_LIMIT_ENABLED", raising=False)
    monkeypatch.setattr(trends_routes, "_correlations", None)
    monkeypatch.setattr(content_routes._generator, "_db_url", db_url)
    get_settings.cache_clear()
    limiter.reset()
    _cache.clear()
    seed(db_url)
    with TestClient(app_module.create_app(), base_url="https://testserver") as c:
        yield c
    get_settings.cache_clear()
    _cache.clear()


def _names(obj: Any) -> list[str]:
    out: list[str] = []
    if isinstance(obj, dict):
        for k, v in obj.items():
            out.extend([v] if k == "name" and isinstance(v, str) else _names(v))
    elif isinstance(obj, list):
        for x in obj:
            out.extend(_names(x))
    return out


def test_detail_without_trend_row_is_200_and_honest(client: TestClient) -> None:
    for path_name in ("Beta", "beta", "betalias"):
        body = client.get(f"/api/trends/{path_name}").json()
        assert body["in_trends"] is False
        assert body["trend"] == {
            "name": "Beta",
            "mentions": 3,  # only the stats row inside the last 7 days
            "score": None,
            "growth_pct": None,
            "sources": ["hackernews"],
            "top_url": "http://x/Beta/0/1",
            "calculated_at": None,
            "score_version": 2,
        }
        assert body["breakdown"] is None
        assert body["explanation"] is None
        assert [(h["mentions"], h["score"]) for h in body["history"]] == [(9, None), (3, None)]
        assert all(h["calculated_at"] for h in body["history"])
    monthly = client.get("/api/trends/beta?granularity=monthly").json()["history"]
    assert sum(h["mentions"] for h in monthly) == 12


def test_path_resolves_by_dashboard_slug(client: TestClient) -> None:
    for path_name, canonical in (
        ("dot.net-core", "Dot.Net Core"),
        ("dot-net-core", "Dot.Net Core"),
        ("foosharp", "Foo#"),
        ("barplusplus", "Bar++"),
    ):
        body = client.get(f"/api/trends/{path_name}").json()
        assert body["trend"]["name"] == canonical
        assert body["in_trends"] is False


def test_detail_with_trend_row_reports_in_trends(client: TestClient) -> None:
    body = client.get("/api/trends/alpha").json()
    assert body["in_trends"] is True
    assert body["trend"]["name"] == "Alpha"
    assert body["trend"]["score"] == 50


def test_unreviewed_and_unknown_names_are_404(client: TestClient) -> None:
    for name in ("Gamma", "Junkpad", "3rd", "nonexistent"):
        assert client.get(f"/api/trends/{name}").status_code == 404


def test_junk_never_in_correlations_or_related(client: TestClient) -> None:
    corr = client.get("/api/correlations").json()["correlations"]
    assert corr
    assert {t for p in corr for t in (p["tech_a"], p["tech_b"])} == {"alpha", "beta"}
    for name in ("alpha", "beta"):
        related = client.get(f"/api/trends/{name}").json()["related"]
        assert [r["name"].lower() for r in related] == [{"alpha": "beta", "beta": "alpha"}[name]]


def test_every_surfaced_name_resolves(client: TestClient) -> None:
    surfaced: set[str] = set()
    for path in (
        "/api/trends?days=30&limit=100",
        "/api/trends/names",
        "/api/trends/by-category",
        "/api/predictions?limit=50",
        "/api/news",
        "/api/content/daily",
        "/api/content/weekly",
        "/api/content/monthly",
        "/api/track-record",
        "/api/trends/alpha",
        "/api/trends/beta",
    ):
        body = client.get(path).json()
        surfaced.update(_names(body))
        if path == "/api/trends/names":
            surfaced.update(body["names"])
    assert {"Alpha", "Beta"} <= surfaced
    assert not surfaced & set(JUNK)
    for name in sorted(surfaced):
        assert client.get(f"/api/trends/{slug(name)}").status_code == 200, name
