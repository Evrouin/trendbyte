"""GET /api/methodology: constants come from the code, models from the registry."""

from __future__ import annotations

import asyncio
import json
from typing import Any

import psycopg
from psycopg.rows import dict_row

from api.cache import _cache
from api.routes.transparency import get_methodology
from src.analysis import emergence
from src.score_version import CURRENT_SCORE_VERSION

TREND_METRICS = {
    "A": {"pr_auc": 0.31, "precision_at_10": 0.4, "roc_auc": 0.8, "prevalence": 0.1, "n": 99},
    "baselines_A": {"rule": {"pr_auc": 0.2, "precision_at_10": 0.3, "prevalence": 0.1}},
}


def _seed(url: str) -> None:
    with psycopg.connect(url) as c:
        c.execute(
            "INSERT INTO model_registry (name, version, artifact, artifact_format, is_active, "
            "metrics) VALUES ('trend', 4, ''::bytea, 'joblib', TRUE, %s), "
            "('trend', 3, ''::bytea, 'joblib', FALSE, '{}'), "
            "('category', 1, ''::bytea, 'joblib', TRUE, %s)",
            (json.dumps(TREND_METRICS), json.dumps({"macro_f1": 0.77, "other": 1})),
        )
        c.execute(
            "INSERT INTO mentions (source, name, url, collected_at) "
            "VALUES ('hackernews', 'Python', '', NOW() - interval '2 days'), "
            "('hackernews', 'Python', '', NOW() - interval '30 days')"
        )
        c.execute(
            "INSERT INTO trends (name, score, calculated_at, score_version) "
            "VALUES ('Python', 5, '2026-01-05', %s)",
            (CURRENT_SCORE_VERSION,),
        )
        c.commit()


async def _methodology(url: str, source: str = "rule") -> dict[str, Any]:
    _cache.clear()
    async with await psycopg.AsyncConnection.connect(url, row_factory=dict_row) as conn:
        return await get_methodology(conn=conn, source=source)


def test_constants_match_code(db_url: str) -> None:
    out = asyncio.run(_methodology(db_url))
    assert out["score"]["version"] == CURRENT_SCORE_VERSION
    assert out["score"]["name"] == "emergence"
    assert out["score"]["constants"] == {
        "recent_days": emergence.RECENT_DAYS,
        "baseline_days": emergence.BASELINE_DAYS,
        "smoothing": emergence.SMOOTHING,
        "volume_half": emergence.VOLUME_HALF,
        "min_recent": emergence.MIN_RECENT,
        "min_active_days": emergence.MIN_ACTIVE_DAYS,
        "diversity_full": emergence.DIVERSITY_FULL,
        "scale": emergence.SCALE,
        "growth_clamp": emergence.GROWTH_CLAMP,
    }
    formula = out["score"]["formula"]
    assert f"{emergence.SCALE:g}" in formula and str(emergence.MIN_RECENT) in formula


def test_models_and_baselines_come_from_registry(db_url: str) -> None:
    _seed(db_url)
    out = asyncio.run(_methodology(db_url, source="model"))
    preds = out["predictions"]
    assert preds["source"] == "model"
    by_name = {m["name"]: m for m in preds["models"]}
    assert set(by_name) == {"trend", "category"}
    assert by_name["trend"]["version"] == 4 and by_name["trend"]["is_active"] is True
    assert by_name["trend"]["metrics"] == {
        "pr_auc": 0.31,
        "precision_at_10": 0.4,
        "roc_auc": 0.8,
        "prevalence": 0.1,
    }
    assert by_name["category"]["metrics"] == {"macro_f1": 0.77}
    assert preds["baselines"]["rule"]["pr_auc"] == 0.2
    assert preds["baselines"]["rule"]["roc_auc"] is None


def test_sources_coverage_and_review(db_url: str) -> None:
    _seed(db_url)
    out = asyncio.run(_methodology(db_url))
    hn = next(s for s in out["sources"] if s["name"] == "hackernews")
    assert hn["mentions_14d"] == 1 and hn["last_at"] and hn["description"]
    assert out["coverage"]["trends_v2_since"] == "2026-01-05"
    assert out["coverage"]["mentions_since"] is not None
    assert out["coverage"]["stats_since"] is None
    assert out["review"]["approved"] > 0
    assert out["review"]["process"]
    assert out["labels"]["horizon_days"] == 7


def test_empty_registry(db_url: str) -> None:
    out = asyncio.run(_methodology(db_url))
    assert out["predictions"]["models"] == [] and out["predictions"]["baselines"] == {}
    assert out["predictions"]["source"] == "rule"
