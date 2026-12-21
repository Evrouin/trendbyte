"""GET /api/track-record: precision math, approved filter, empty state."""

from __future__ import annotations

import asyncio
import json
from typing import Any

import psycopg
from psycopg.rows import dict_row

from api.cache import _cache
from api.routes.transparency import get_track_record
from src.ml import trend_model
from src.transparency import track_record


def _tech(c: psycopg.Connection[Any], name: str, approved: bool = True) -> None:
    """Make `name` resolvable with the given review status (the catalog may already have it)."""
    row = c.execute(
        "INSERT INTO tech_names (canonical_name) VALUES (%s) "
        "ON CONFLICT (canonical_name) DO UPDATE SET canonical_name = EXCLUDED.canonical_name "
        "RETURNING id",
        (name,),
    ).fetchone()
    assert row
    c.execute(
        "INSERT INTO tech_aliases (alias, tech_id, source, status) VALUES (%s, %s, 'curated', %s) "
        "ON CONFLICT (alias) DO UPDATE SET status = EXCLUDED.status",
        (name.lower(), row[0], "approved" if approved else "candidate"),
    )


def _pred(
    c: psycopg.Connection[Any],
    name: str,
    version: str,
    label: int | None,
    days_ago: float,
    confidence: float = 0.5,
    version_tag: int | None = 2,
) -> None:
    c.execute(
        "INSERT INTO predictions (name, confidence, model_version, label, outcome, predicted_at, "
        "label_version) VALUES (%s, %s, %s, %s, %s, NOW() - make_interval(secs => %s), %s)",
        (
            name,
            confidence,
            version,
            label,
            "pending" if label is None else ("trended" if label else "not_trended"),
            days_ago * 86400,
            version_tag,
        ),
    )


def _seed(url: str) -> None:
    with psycopg.connect(url) as c:
        _tech(c, "Python")
        _tech(c, "Junk", approved=False)
        for i, label in enumerate([1, 1, 0, 0]):
            _pred(c, "Python", "trend:v2", label, 10 + i)
        _pred(c, "Python", "trend:v2", None, 1)
        _pred(c, "Python", "rule:rising_stars", 1, 12)
        _pred(c, "Python", "rule:rising_stars", 0, 13)
        _pred(c, "Junk", "trend:v2", 1, 11)  # not approved: must not count
        _pred(c, "Python", "trend:v2", 1, 200)  # outside the window
        _pred(c, "Python", "trend:v1", 1, 20, version_tag=None)  # legacy label A: excluded
        c.execute(
            "INSERT INTO model_registry (name, version, artifact, artifact_format, is_active, "
            "metrics) VALUES ('trend', 2, ''::bytea, 'joblib', TRUE, %s)",
            (json.dumps({"label": "B", "A": {"prevalence": 0.5}, "B": {"prevalence": 0.1}}),),
        )
        c.commit()


async def _record(url: str, **kwargs: Any) -> dict[str, Any]:
    _cache.clear()
    async with await psycopg.AsyncConnection.connect(url, row_factory=dict_row) as conn:
        return await get_track_record(conn=conn, **{"days": 90, **kwargs})


def test_precision_base_rate_and_lift(db_url: str) -> None:
    _seed(db_url)
    out = asyncio.run(_record(db_url))
    models = {m["model_version"]: m for m in out["models"]}
    trend = models["trend:v2"]
    assert (trend["resolved"], trend["hits"], trend["precision"]) == (4, 2, 0.5)
    assert trend["base_rate"] == 0.1
    assert trend["lift"] == 5.0
    assert sum(w["resolved"] for w in trend["weekly"]) == 4
    assert all(w["precision"] is not None for w in trend["weekly"])
    rule = models["rule:rising_stars"]
    assert (rule["resolved"], rule["hits"], rule["precision"]) == (2, 1, 0.5)
    assert rule["base_rate"] is None and rule["lift"] is None
    assert out["pending"] == 1
    assert out["legacy_excluded"] == 1
    assert "top 10" in out["definition"] and "twice" not in out["definition"]
    assert "trend:v1" not in models


def test_recent_is_newest_first_and_flags_hits(db_url: str) -> None:
    _seed(db_url)
    recent = asyncio.run(_record(db_url))["recent"]
    assert len(recent) == 6  # the legacy-labeled row is not listed
    stamps = [r["predicted_at"] for r in recent]
    assert stamps == sorted(stamps, reverse=True)
    assert {r["name"] for r in recent} == {"Python"}
    assert {(r["outcome"], r["hit"]) for r in recent} == {("trended", True), ("not_trended", False)}


def test_days_window_includes_older_rows(db_url: str) -> None:
    _seed(db_url)
    out = asyncio.run(_record(db_url, days=365))
    trend = next(m for m in out["models"] if m["model_version"] == "trend:v2")
    assert trend["resolved"] == 5


def test_empty_state(db_url: str) -> None:
    out = asyncio.run(_record(db_url))
    assert out["models"] == [] and out["recent"] == [] and out["pending"] == 0
    assert out["definition"]


def test_constants_mirror_trend_model() -> None:
    assert track_record.HORIZON == trend_model.HORIZON
    assert track_record.MODEL_NAME == trend_model.MODEL_NAME


def test_base_rate_hidden_while_active_model_is_label_a(db_url: str) -> None:
    _seed(db_url)
    with psycopg.connect(db_url) as c:
        c.execute(
            "UPDATE model_registry SET metrics = %s", (json.dumps({"A": {"prevalence": 0.1}}),)
        )
        c.commit()
    trend = next(
        m for m in asyncio.run(_record(db_url))["models"] if m["model_version"] == "trend:v2"
    )
    assert trend["base_rate"] is None and trend["lift"] is None
