"""Trend model: training, promotion, shadow scoring, serving switch, labeling."""

from __future__ import annotations

import asyncio
from datetime import UTC, date, datetime, timedelta
from typing import Any

import numpy as np
import psycopg
import pytest
from psycopg.rows import dict_row

import src.ml.trend_model as tm
from api.cache import _cache
from api.routes.predictions import get_predictions, predictions_source
from src.features.daily_stats import backfill
from src.features.linking import link_mentions
from src.ml.registry import ModelRegistry, dump_joblib
from src.repository import Predictions
from tests.test_linking import add_mention

TODAY = datetime.now(UTC).date()
N_DAYS = 125
D0 = TODAY - timedelta(days=N_DAYS)
TECHS = [
    "Rust", "Go", "Python", "Docker", "Django", "Redis", "Kafka", "React",
    "Vue", "Angular", "Flask", "Svelte", "Kotlin", "Swift", "Ruby", "Elixir",
]  # fmt: skip


def at(d: date) -> datetime:
    return datetime(d.year, d.month, d.day, 12, tzinfo=UTC)


def seed(conn: psycopg.Connection, seed_: int = 0) -> None:
    """Quiet baseline with bursts; each burst is preceded by a 3-day multi-source ramp."""
    rng = np.random.default_rng(seed_)
    ids: list[int] = []
    for ti, tech in enumerate(TECHS):
        base = 1.0 + 0.2 * (ti % 3)
        counts = rng.poisson(base, N_DAYS)
        extra = np.zeros(N_DAYS, dtype=int)
        d = int(rng.integers(30, 45))
        while d < N_DAYS - 12:
            extra[d : d + 3] += 3  # ramp (extra sources)
            counts[d + 3 : d + 10] += rng.poisson(6, 7)  # burst
            d += int(rng.integers(20, 30))
        for day in range(N_DAYS):
            for k in range(int(counts[day])):
                ids.append(
                    add_mention(
                        conn,
                        "hackernews",
                        tech,
                        f"{tech} news",
                        url=f"https://x/{tech}/{day}/{k}",
                        when=at(D0 + timedelta(days=day)),
                    )
                )
            for k in range(int(extra[day])):
                src = ("reddit", "lobsters", "devto")[k % 3]
                ids.append(
                    add_mention(
                        conn,
                        src,
                        tech,
                        f"{tech} buzz",
                        url=f"https://x/{src}/{tech}/{day}/{k}",
                        when=at(D0 + timedelta(days=day)),
                    )
                )
    link_mentions(conn, ids)
    backfill(conn, D0, TODAY - timedelta(days=1))
    conn.commit()


@pytest.fixture
def seeded(db_url: str) -> str:
    with psycopg.connect(db_url) as conn:
        seed(conn)
    return db_url


def test_train_registers_and_promotes_over_baselines(seeded: str) -> None:
    out = tm.train_trend(seeded)
    a = out["metrics_A"]
    print({k: round(v, 3) for k, v in a.items()})
    print({k: round(v["pr_auc"], 3) for k, v in out["baselines_A"].items()}, out["kind"])
    assert out["promoted"] and out["version"] == 1
    assert ModelRegistry(seeded).active_version("trend") == 1
    assert a["pr_auc"] > out["baselines_A"]["rule"]["pr_auc"]
    assert a["pr_auc"] > out["baselines_A"]["count7"]["pr_auc"]
    assert a["pr_auc"] > 2 * a["prevalence"]
    assert 0 <= a["brier"] < 0.25
    _assert_serving_reads_base_rate(seeded, a["prevalence"])


def _assert_serving_reads_base_rate(url: str, prevalence: float) -> None:
    """The API endpoints read the base rate from the registry row training actually wrote."""
    import asyncio

    from psycopg.rows import dict_row

    from src.repository import Predictions
    from src.transparency.track_record import _trend_base_rate

    async def read() -> tuple[float | None, float | None]:
        async with await psycopg.AsyncConnection.connect(url, row_factory=dict_row) as conn:
            return await Predictions(conn).active_base_rate(), await _trend_base_rate(conn)

    explain_rate, track_rate = asyncio.run(read())
    assert explain_rate == pytest.approx(prevalence, abs=1e-4)
    assert track_rate == pytest.approx(prevalence, abs=1e-4)


def test_promotion_refused_when_model_is_worse(
    seeded: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Train on inverted labels, evaluate on the real ones: cannot beat the baselines."""
    real = tm.build_dataset

    def inverted_train(*args: Any, **kwargs: Any) -> Any:
        x, ya, yb, keys, names = real(*args, **kwargs)
        days = sorted({d for _, d in keys})
        cutoff = days[int(len(days) * 0.7)]
        early = np.array([d < cutoff for _, d in keys])
        ya = ya.copy()
        ya[early] = 1 - ya[early]
        return x, ya, yb, keys, names

    monkeypatch.setattr(tm, "build_dataset", inverted_train)
    out = tm.train_trend(seeded)
    assert not out["promoted"]
    assert ModelRegistry(seeded).active_version("trend") is None
    assert len(ModelRegistry(seeded).list_versions("trend")) == 1


def test_second_run_does_not_replace_equal_model(seeded: str) -> None:
    first = tm.train_trend(seeded)
    again = tm.train_trend(seeded)  # identical data: ties do not promote
    assert first["promoted"] and not again["promoted"]
    assert ModelRegistry(seeded).active_version("trend") == first["version"]


def test_too_little_data_raises(db_url: str) -> None:
    with pytest.raises(ValueError, match="empty"):
        tm.train_trend(db_url)
    with psycopg.connect(db_url) as conn:
        seed_small(conn)
    with pytest.raises(ValueError, match="too little"):
        tm.train_trend(db_url)


def seed_small(conn: psycopg.Connection) -> None:
    ids = [
        add_mention(
            conn, "hackernews", "Rust", "x", url=f"https://x/{i}", when=at(D0 + timedelta(days=i))
        )
        for i in range(60)
    ]
    link_mentions(conn, ids)
    backfill(conn, D0, D0 + timedelta(days=60))
    conn.commit()


def test_shadow_predict_writes_model_rows(seeded: str) -> None:
    assert tm.shadow_predict(seeded, TODAY) == 0  # no active model yet
    version = tm.train_trend(seeded)["version"]
    n = tm.shadow_predict(seeded, TODAY, top_n=5)
    assert n == 5
    with psycopg.connect(seeded, row_factory=dict_row) as conn:
        rows = conn.execute("SELECT * FROM predictions ORDER BY confidence DESC").fetchall()
    assert len(rows) == 5
    r = rows[0]
    assert r["model_version"] == f"trend:v{version}" and r["signals"] == ["model"]
    assert r["status"] == "active" and r["tech_id"] is not None and r["name"] in TECHS
    assert 0 <= r["confidence"] <= 1 and "c7" in r["features"]
    assert tm.shadow_predict(seeded, TODAY, top_n=5) == 0  # same-day rerun is a no-op


async def _serve(url: str, source: str) -> list[str]:
    _cache.clear()
    async with await psycopg.AsyncConnection.connect(url, row_factory=dict_row) as conn:
        out = await get_predictions(
            min_confidence=None, limit=10, repo=Predictions(conn), source=source
        )
    return [p["name"] for p in out["predictions"]]


def test_api_serves_rule_by_default_and_model_on_switch(
    db_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    with psycopg.connect(db_url) as conn:
        for name, conf, version, status in [
            ("Rust", 0.6, "rule:rising_stars", "active"),
            ("Legacy", 0.6, None, "active"),
            ("Zzzjunkname", 0.9, "rule:rising_stars", "active"),
            ("Python", 0.7, "rule:rising_stars", "rejected"),
            ("Go", 0.05, "trend:v3", "active"),
            ("Zzzjunkmodel", 0.5, "trend:v3", "active"),
        ]:
            conn.execute(
                "INSERT INTO predictions (name, confidence, model_version, status) VALUES (%s,%s,%s,%s)",
                (name, conf, version, status),
            )
        conn.execute("UPDATE tech_names SET canonical_name = canonical_name")
        conn.commit()
    monkeypatch.delenv("PREDICTIONS_SOURCE", raising=False)
    assert predictions_source() == "rule"
    assert asyncio.run(_serve(db_url, predictions_source())) == ["Rust"]
    monkeypatch.setenv("PREDICTIONS_SOURCE", "model")
    assert predictions_source() == "model"
    assert asyncio.run(_serve(db_url, predictions_source())) == ["Go"]
    monkeypatch.setenv("PREDICTIONS_SOURCE", "bogus")
    assert predictions_source() == "rule"


def test_label_predictions(db_url: str) -> None:
    base = TODAY - timedelta(days=30)
    ids: list[int] = []
    with psycopg.connect(db_url) as conn:
        for tech, per_day in (("Rust", lambda i: 1 if i < 14 else 4), ("Go", lambda _: 1)):
            for i in range(21):
                for k in range(per_day(i)):
                    ids.append(
                        add_mention(
                            conn,
                            "hackernews",
                            tech,
                            "x",
                            url=f"https://x/{tech}/{i}/{k}",
                            when=at(base + timedelta(days=i)),
                        )
                    )
        link_mentions(conn, ids)
        backfill(conn, base, TODAY - timedelta(days=1))
        t = at(base + timedelta(days=13))
        for name, when in [("Rust", t), ("Go", t), ("Rust", at(TODAY - timedelta(days=2)))]:
            conn.execute(
                "INSERT INTO predictions (name, confidence, predicted_at) VALUES (%s, 0.5, %s)",
                (name, when),
            )
        conn.commit()
    assert tm.label_predictions(db_url) == 2
    with psycopg.connect(db_url) as conn:
        rows = conn.execute(
            "SELECT name, label, outcome, labeled_at IS NOT NULL, tech_id IS NOT NULL "
            "FROM predictions ORDER BY id"
        ).fetchall()
    assert rows[0] == ("Rust", 1, "trended", True, True)
    assert rows[1] == ("Go", 0, "not_trended", True, True)
    assert rows[2][1] is None and rows[2][4] is True  # horizon not over yet
    assert tm.label_predictions(db_url) == 0  # idempotent


def test_migration_023_backfills_provenance(empty_db_url: str) -> None:
    from pathlib import Path

    from src.infra.migrate import run_migrations

    run_migrations(empty_db_url)
    with psycopg.connect(empty_db_url) as conn:
        conn.execute("INSERT INTO predictions (name, confidence) VALUES ('Rust', 0.5)")
        conn.commit()
        sql = next(Path("migrations").glob("023_*.sql")).read_text()
        for _ in range(2):  # idempotent
            conn.execute(sql)
        row = conn.execute("SELECT model_version, tech_id FROM predictions").fetchone()
    assert row is not None and row[0] == "rule:rising_stars" and row[1] is not None


def test_bundle_with_other_features_is_ignored_for_promotion(seeded: str) -> None:
    bundle = {"model": None, "feature_names": ["other"], "label": "A"}
    reg = ModelRegistry(seeded)
    v = reg.save("trend", dump_joblib(bundle), "joblib", {"pr_auc": 0.99})
    reg.promote("trend", v)
    out = tm.train_trend(seeded)
    assert out["active_on_test"] is None and out["promoted"]
