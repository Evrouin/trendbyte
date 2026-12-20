"""Outputs (predictions, trends, content, gateway, discovery) honor alias status."""

import asyncio
from typing import Any

import psycopg
import pytest
from psycopg.rows import dict_row

from src.content.generator import ContentGenerator
from src.gateway import DatabaseGateway
from src.models import Mention
from src.pipeline.main import _register_new_techs
from src.repository import Mentions, Predictions, Trends


def _seed(url: str) -> None:
    """approved: python; candidate: privacy-like junk 'house'; rejected: 'us'."""
    with psycopg.connect(url) as conn:
        for name, status in [("House", "candidate"), ("US", "rejected")]:
            conn.execute("INSERT INTO tech_names (canonical_name) VALUES (%s)", (name,))
            conn.execute(
                "INSERT INTO tech_aliases (tech_id, alias, source, status) "
                "SELECT id, LOWER(canonical_name), 'discovered', %s FROM tech_names "
                "WHERE canonical_name = %s",
                (status, name),
            )
        for name in ("Python", "House", "US", "Unknown"):
            conn.execute(
                "INSERT INTO trends (name, mentions, growth_pct, score, sources, score_version) "
                "VALUES (%s, 10, 20, 50, ARRAY['hn'], 2)",
                (name,),
            )
            conn.execute(
                "INSERT INTO mentions (source, name, url, description) VALUES ('hn', %s, 'u', 'd')",
                (name,),
            )
        conn.execute(
            "INSERT INTO predictions (name, confidence, signals, url, status) VALUES "
            "('Python', 0.9, '{}', '', 'active'), ('Rust', 0.8, '{}', '', 'rejected'), "
            "('House', 0.99, '{}', '', 'active'), ('Unknown', 0.99, '{}', '', 'active')"
        )


def _with_async(url: str, fn: Any) -> Any:
    async def run() -> Any:
        async with await psycopg.AsyncConnection.connect(url, row_factory=dict_row) as conn:
            return await fn(conn)

    return asyncio.run(run())


def test_predictions_only_active_and_approved(db_url: str) -> None:
    _seed(db_url)
    rows = _with_async(db_url, lambda c: Predictions(c).get_all(limit=10))
    assert [r["name"] for r in rows] == ["Python"]


def test_trends_only_approved(db_url: str) -> None:
    _seed(db_url)
    rows = _with_async(db_url, lambda c: Trends(c).get_top(days=7, limit=10))
    assert [r["name"] for r in rows] == ["Python"]
    names = _with_async(db_url, lambda c: Trends(c).get_names())
    assert names == ["Python"]


def test_mentions_only_approved(db_url: str) -> None:
    _seed(db_url)
    rows = _with_async(db_url, lambda c: Mentions(c).get_recent(limit=10))
    assert {r["name"] for r in rows} == {"Python"}


def test_gateway_weekly_trends_only_approved(db_url: str) -> None:
    _seed(db_url)
    rows = DatabaseGateway(db_url).get_weekly_trends(limit=5)
    assert [r["name"] for r in rows] == ["Python"]


def test_content_generator_excludes_non_approved(db_url: str) -> None:
    _seed(db_url)
    with psycopg.connect(db_url) as conn:
        # make a junk name the top trend; it must still be skipped
        conn.execute(
            "INSERT INTO trends (name, mentions, growth_pct, score, sources, score_version) "
            "VALUES ('House', 99, 50, 999, ARRAY['hn'], 2)"
        )
    gen = ContentGenerator(db_url)
    assert gen.generate_daily()["trend_name"] == "Python"
    weekly = gen.generate_weekly()
    assert "House" not in str(weekly) and "US" not in str(weekly.get("most_discussed", ""))
    monthly = gen.generate_monthly()
    assert "House" not in str(monthly) and "Unknown" not in str(monthly)


def test_register_new_techs_inserts_candidates(db_url: str) -> None:
    mentions = [Mention(source="hn", name="Frobnicator", url="u", description="d")] * 3
    mentions += [Mention(source="hn", name="Rare", url="u", description="d")] * 2
    _register_new_techs(mentions, db_url)
    with psycopg.connect(db_url) as conn:
        row = conn.execute(
            "SELECT status, source FROM tech_aliases WHERE alias = 'frobnicator'"
        ).fetchone()
        rare = conn.execute("SELECT 1 FROM tech_aliases WHERE alias = 'rare'").fetchone()
    assert row == ("candidate", "discovered")
    assert rare is None


def test_register_new_techs_raises_on_db_error() -> None:
    mentions = [Mention(source="hn", name="Frobnicator", url="u", description="d")] * 3
    with pytest.raises(psycopg.Error):
        _register_new_techs(mentions, "postgresql://nobody:x@127.0.0.1:1/none?connect_timeout=1")
