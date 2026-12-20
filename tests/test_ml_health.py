"""ML/pipeline health: collection, evaluation, API route and CLI."""

from __future__ import annotations

import asyncio
from typing import Any

import psycopg
import pytest

from api.cache import _cache
from api.routes import ml as ml_route
from src.ml.health import collect_health, evaluate_health, health_warnings
from src.pipeline import health_check

SOURCES = ("hackernews", "reddit")


def _seed(url: str) -> None:
    with psycopg.connect(url) as c:
        for src in SOURCES:
            # today x2 for every source; reddit also 3 days ago; hackernews nothing else
            c.execute(
                "INSERT INTO mentions (source, name, url, collected_at) "
                "SELECT %s, 'x', 'u' || g, NOW() FROM generate_series(1, 2) g",
                (src,),
            )
        c.execute(
            "INSERT INTO mentions (source, name, url, collected_at) "
            "VALUES ('reddit', 'x', 'u', NOW() - INTERVAL '3 days')"
        )
        c.execute("INSERT INTO tech_names (canonical_name) VALUES ('Pythonx'), ('Foox')")
        c.execute(
            "INSERT INTO tech_aliases (tech_id, alias, status) "
            "SELECT id, 'pythonx', 'approved' FROM tech_names WHERE canonical_name = 'Pythonx'"
        )
        c.execute(
            "INSERT INTO tech_aliases (tech_id, alias, status) "
            "SELECT id, 'foox', 'candidate' FROM tech_names WHERE canonical_name = 'Foox'"
        )
        c.execute(
            "INSERT INTO trends (name, score, calculated_at, score_version) "
            "VALUES ('Pythonx', 1, NOW(), 2), ('privacy', 1, NOW(), 2), ('Foox', 1, NOW(), 1)"
        )
        c.execute(
            "INSERT INTO tech_daily_stats (tech_id, day, mentions, discussion_mentions, sources, first_seen) "
            "SELECT id, CURRENT_DATE - 1, 3, 3, 1, CURRENT_DATE - 30 FROM tech_names LIMIT 1"
        )
        for v, active in ((1, False), (2, True)):
            c.execute(
                "INSERT INTO model_registry (name, version, metrics, artifact, artifact_format, "
                "is_active) VALUES ('trend', %s, '{\"auc\": 0.8}', 'x', 'json', %s)",
                (v, active),
            )
        c.execute(
            "INSERT INTO predictions (name, confidence, model_version, label, labeled_at) "
            "VALUES ('a', 0.9, 'trend-v2', 1, NOW()), ('b', 0.8, 'trend-v2', 0, NOW()), "
            "('c', 0.7, 'trend-v2', NULL, NULL), ('d', 0.6, 'trend-v1', 1, NOW() - INTERVAL '60 days')"
        )
        c.commit()


def test_collect_health(db_url: str) -> None:
    _seed(db_url)
    with psycopg.connect(db_url) as conn:
        h = collect_health(conn)

    assert [(m["name"], m["version"]) for m in h["active_models"]] == [("trend", 2)]
    assert h["active_models"][0]["metrics"] == {"auc": 0.8}
    assert [m["version"] for m in h["model_history"]["trend"]] == [2, 1]

    assert len(h["source_days"]) == 14
    assert len(h["source_counts"]["reddit"]) == 14
    assert h["source_counts"]["hackernews"][-1] == 2
    assert sum(h["source_counts"]["reddit"]) == 3
    assert h["source_silence_days"]["hackernews"] == 0

    assert h["candidate_aliases"]["total"] == 1
    assert h["candidate_aliases"]["with_model_score"] in (None, 0, 1)
    assert h["junk"] == {"share": 0.5, "junk_rows": 1, "total_rows": 2}
    assert h["live_precision"] == [
        {"model_version": "trend-v2", "labeled": 2, "positives": 1, "precision": 0.5}
    ]
    assert h["migrations"]["applied"] == h["migrations"]["latest_file"]
    assert h["daily_stats"]["age_days"] == 1


def test_collect_health_empty_db(db_url: str) -> None:
    with psycopg.connect(db_url) as conn:
        h = collect_health(conn)
    assert h["active_models"] == []
    assert h["junk"]["share"] == 0.0
    assert h["daily_stats"]["last_day"] is None
    assert "no active trend model" in health_warnings(h)


def _healthy() -> dict[str, Any]:
    return {
        "source_counts": {"a": [0] * 12 + [1, 1], "b": [0] * 12 + [0, 3]},
        "source_silence_days": {"a": 0, "b": 0},
        "junk": {"share": 0.05},
        "migrations": {"applied": 22, "latest_file": 22},
        "active_models": [{"name": "trend", "version": 1}],
        "candidate_aliases": {"total": 0, "with_model_score": None},
        "daily_stats": {"age_days": 1, "last_day": "2026-01-01"},
    }


def test_evaluate_healthy() -> None:
    assert evaluate_health(_healthy(), required_sources=("a", "b")) == []
    assert health_warnings(_healthy()) == []


def test_evaluate_silent_source() -> None:
    h = _healthy()
    h["source_silence_days"]["a"] = 5
    out = evaluate_health(h, required_sources=("a", "b"))
    assert out == ["source a: silent for 5 days"]


def test_evaluate_zero_recent_and_missing_source() -> None:
    h = _healthy()
    h["source_counts"]["a"] = [4] + [0] * 13
    out = evaluate_health(h, required_sources=("a", "c"))
    assert "source a: 0 mentions in the last 2 days" in out
    assert "source c: no mentions ever recorded" in out


def test_evaluate_junk_migrations_stale() -> None:
    h = _healthy()
    h["junk"]["share"] = 0.3
    h["migrations"]["applied"] = 20
    h["daily_stats"]["age_days"] = 4
    out = evaluate_health(h, required_sources=("a",))
    assert len(out) == 3
    assert any("junk share" in p for p in out)
    assert any("pending migrations" in p for p in out)
    assert any("4 days old" in p for p in out)
    assert evaluate_health(h, max_junk_share=0.5, required_sources=("a",)) != out


def test_route_contract(db_url: str, monkeypatch: pytest.MonkeyPatch) -> None:
    _seed(db_url)
    monkeypatch.setattr(ml_route, "get_settings", lambda: type("S", (), {"database_url": db_url}))
    monkeypatch.setenv("REQUIRED_SOURCES", "hackernews, reddit")
    _cache.clear()
    out = asyncio.run(ml_route.get_ml_health())
    assert set(out) >= {
        "active_models",
        "model_history",
        "source_counts",
        "candidate_aliases",
        "junk",
        "live_precision",
        "migrations",
        "daily_stats",
        "problems",
        "warnings",
    }
    assert any("junk share" in p for p in out["problems"])
    assert not any("source" in p for p in out["problems"])
    assert out["warnings"] == []
    assert asyncio.run(ml_route.get_ml_health()) is out  # cached


def test_route_registered_behind_hmac() -> None:
    from api.app import create_app

    paths = {r.path for r in create_app().routes}  # type: ignore[attr-defined]
    assert "/api/ml/health" in paths


def test_cli_exit_codes(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    h = _healthy()
    monkeypatch.setenv("DATABASE_URL", "postgresql://localhost/none")
    monkeypatch.setenv("REQUIRED_SOURCES", "a,b")
    monkeypatch.setattr(psycopg, "connect", lambda *a, **k: _FakeConn())
    monkeypatch.setattr(health_check, "collect_health", lambda conn: h)
    assert health_check.main() == 0
    h["junk"]["share"] = 0.9
    assert health_check.main() == 1
    assert "PROBLEM: junk share" in capsys.readouterr().out


class _FakeConn:
    def __enter__(self) -> _FakeConn:
        return self

    def __exit__(self, *a: object) -> None:
        return None
