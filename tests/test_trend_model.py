"""Trend model: training, promotion, shadow scoring, serving switch, labeling."""

from __future__ import annotations

import asyncio
import json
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
    totals = np.zeros((len(TECHS), N_DAYS))
    for ti, tech in enumerate(TECHS):
        base = 1.0 + 0.2 * (ti % 3)
        counts = rng.poisson(base, N_DAYS)
        extra = np.zeros(N_DAYS, dtype=int)
        d = int(rng.integers(30, 45))
        while d < N_DAYS - 12:
            extra[d : d + 3] += 3  # ramp (extra sources)
            counts[d + 3 : d + 10] += rng.poisson(6, 7)  # burst
            d += int(rng.integers(20, 30))
        totals[ti] = counts + extra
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
    seed_trends(conn, totals)
    conn.commit()


def seed_trends(conn: psycopg.Connection, totals: Any) -> None:
    """Daily emergence trends: the 3 techs with the most mentions in the last 3 days."""
    for day in range(2, N_DAYS):
        if 50 <= day < 58:  # trends outage: label B is unknown around these days
            continue
        recent = totals[:, day - 2 : day + 1].sum(axis=1)
        for ti in np.argsort(-recent, kind="stable")[:3]:
            conn.execute(
                "INSERT INTO trends (name, mentions, score, calculated_at, score_version) "
                "VALUES (%s, %s, %s, %s, 2)",
                (TECHS[int(ti)], int(recent[ti]), float(recent[ti]), at(D0 + timedelta(days=day))),
            )


@pytest.fixture
def seeded(db_url: str) -> str:
    with psycopg.connect(db_url) as conn:
        seed(conn)
    return db_url


def test_train_registers_and_promotes_over_baselines(seeded: str) -> None:
    out = tm.train_trend(seeded)
    b = out["metrics_B"]
    print({k: round(v, 3) for k, v in b.items()})
    print({k: round(v["pr_auc"], 3) for k, v in out["baselines_B"].items()}, out["kind"])
    print("A (secondary)", {k: round(v, 3) for k, v in out["metrics_A"].items()})
    assert out["promoted"] and out["version"] == 1
    assert ModelRegistry(seeded).active_version("trend") == 1
    assert b["pr_auc"] > out["baselines_B"]["rule"]["pr_auc"]
    assert b["pr_auc"] > out["baselines_B"]["count7"]["pr_auc"]
    assert b["pr_auc"] > 1.5 * b["prevalence"]
    assert 0 <= b["brier"] < 0.25
    reg = ModelRegistry(seeded).load_active("trend")
    assert reg is not None and reg.params["label"] == "B" and reg.metrics["label"] == "B"
    assert {"A", "B", "baselines_A", "baselines_B"} <= set(reg.metrics)
    assert reg.metrics["pr_auc"] == pytest.approx(b["pr_auc"])
    _assert_serving_reads_base_rate(seeded, b["prevalence"], out["metrics_A"]["prevalence"])


def _assert_serving_reads_base_rate(
    url: str, prevalence: float, other: float | None = None
) -> None:
    """Both API readers use the prevalence of the label training wrote (B), not A's."""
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
    if other is not None:
        assert abs(prevalence - other) > 1e-3  # the test would not notice a wrong key otherwise


def test_promotion_refused_when_model_is_worse(
    seeded: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Train on inverted labels, evaluate on the real ones: cannot beat the baselines."""
    real = tm.build_dataset

    def inverted_train(*args: Any, **kwargs: Any) -> Any:
        x, ya, yb, keys, names = real(*args, **kwargs)
        days = sorted({d for _, d in keys})
        cutoff = days[int(len(days) * 0.7)]
        early = np.array([d < cutoff for _, d in keys]) & (yb != -1)
        yb = yb.copy()
        yb[early] = 1 - yb[early]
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
        conn.execute(
            "INSERT INTO model_registry (name, version, artifact, artifact_format, is_active) "
            "VALUES ('trend', 3, ''::bytea, 'joblib', TRUE)"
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


def _trend_row(conn: psycopg.Connection, name: str, day: date) -> None:
    conn.execute(
        "INSERT INTO trends (name, mentions, score, calculated_at, score_version) "
        "VALUES (%s, 3, 9, %s, 2)",
        (name, at(day)),
    )


def test_label_predictions(db_url: str) -> None:
    """Label B: Rust enters the top 10 after t, Go was in it before t only."""
    base = TODAY - timedelta(days=30)
    ids: list[int] = []
    with psycopg.connect(db_url) as conn:
        for tech in ("Rust", "Go"):
            for i in range(21):
                ids.append(
                    add_mention(
                        conn, "hackernews", tech, "x", url=f"https://x/{tech}/{i}",
                        when=at(base + timedelta(days=i)),
                    )
                )  # fmt: skip
        link_mentions(conn, ids)
        backfill(conn, base, TODAY - timedelta(days=1))
        for i in range(5, 21):  # trends run on days 5..20
            _trend_row(conn, "Docker", base + timedelta(days=i))
        for i in range(8, 14):
            _trend_row(conn, "Go", base + timedelta(days=i))
        for i in range(14, 19):
            _trend_row(conn, "Rust", base + timedelta(days=i))
        t = at(base + timedelta(days=13))
        for name, when in [
            ("Rust", t),
            ("Go", t),
            ("Rust", at(TODAY - timedelta(days=2))),  # horizon not over yet
            ("Rust", at(base + timedelta(days=3))),  # fewer than 4 trends days around it: unknown
        ]:
            conn.execute(
                "INSERT INTO predictions (name, confidence, predicted_at) VALUES (%s, 0.5, %s)",
                (name, when),
            )
        # Labeled earlier under label A (label_version NULL): must be labeled again under B.
        conn.execute(
            "INSERT INTO predictions (name, confidence, predicted_at, label, outcome) "
            "VALUES ('Rust', 0.5, %s, 0, 'not_trended')",
            (at(base + timedelta(days=12)),),
        )
        conn.commit()
    assert tm.label_predictions(db_url) == 3
    query = (
        "SELECT name, label, outcome, label_version, labeled_at IS NOT NULL, tech_id IS NOT NULL "
        "FROM predictions ORDER BY id"
    )
    with psycopg.connect(db_url) as conn:
        rows = conn.execute(query).fetchall()
    assert rows[0] == ("Rust", 1, "trended", 2, True, True)
    assert rows[1] == ("Go", 0, "not_trended", 2, True, True)
    assert rows[2][1] is None and rows[2][3] is None and rows[2][5] is True
    assert rows[3][1] is None and rows[3][3] is None  # B unknown: left unlabeled
    assert rows[4] == ("Rust", 1, "trended", 2, True, True)  # legacy row relabeled
    assert tm.label_predictions(db_url) == 0  # idempotent
    with psycopg.connect(db_url) as conn:
        assert conn.execute(query).fetchall() == rows


def test_labeler_agrees_with_training_labels(seeded: str) -> None:
    """Every (tech, day) gets the same B label from the labeler as from build_dataset."""
    from src.features.trend_dataset import build_dataset

    end = TODAY - timedelta(days=1)
    with psycopg.connect(seeded) as conn:
        _, _, y_b, keys, _ = build_dataset(conn, D0 + timedelta(days=28), end, tm.HORIZON)
        expected = dict(zip(keys, y_b.tolist(), strict=True))
        picked = [k for k in keys if (k[1] - D0).days % 3 == 0]
        for tech_id, day in picked:
            conn.execute(
                "INSERT INTO predictions (name, confidence, predicted_at, tech_id) "
                "SELECT canonical_name, 0.5, %s, id FROM tech_names WHERE id = %s",
                (at(day), tech_id),
            )
        conn.commit()
    assert {-1, 0, 1} <= set(expected.values())  # the fixture exercises every case
    tm.label_predictions(seeded)
    with psycopg.connect(seeded) as conn:
        got = {
            (r[0], r[1]): (r[2], r[3])
            for r in conn.execute(
                "SELECT tech_id, (predicted_at AT TIME ZONE 'UTC')::date, label, label_version "
                "FROM predictions"
            ).fetchall()
        }
    assert len(got) == len(picked)
    for key in picked:
        label, version = got[key]
        if expected[key] == -1:
            assert label is None and version is None, key
        else:
            assert (label, version) == (expected[key], 2), key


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


def test_migration_026_adds_label_version_and_reasons(empty_db_url: str) -> None:
    from pathlib import Path

    from src.infra.migrate import run_migrations

    run_migrations(empty_db_url)
    sql = next(Path("migrations").glob("026_*.sql")).read_text()
    with psycopg.connect(empty_db_url) as conn:
        for _ in range(2):  # idempotent
            conn.execute(sql)
        conn.execute("INSERT INTO predictions (name, confidence) VALUES ('Rust', 0.5)")
        row = conn.execute("SELECT label_version, reasons FROM predictions").fetchone()
    assert row == (None, None)


def _register_logreg(url: str) -> int:
    """Register and activate a calibrated logistic-regression bundle on label B."""
    from src.features.trend_dataset import build_dataset

    with psycopg.connect(url) as conn:
        x, _, y_b, keys, names = build_dataset(
            conn, D0 + timedelta(days=28), TODAY - timedelta(days=1), tm.HORIZON
        )
    known = y_b != -1
    x, y = x[known], y_b[known]
    half = len(y) // 2
    model = tm._calibrate(tm._make_lr(0.3).fit(x[:half], y[:half]), x[half:], y[half:])
    bundle = {"model": model, "kind": "logreg", "feature_names": list(names), "label": "B"}
    reg = ModelRegistry(url)
    v = reg.save("trend", dump_joblib(bundle), "joblib", {"label": "B", "B": {"prevalence": 0.2}})
    reg.promote("trend", v)
    return v


def test_contributions_sum_to_the_logit_and_unwrap_the_calibrator(seeded: str) -> None:
    from src.features.trend_dataset import features_for_day

    _register_logreg(seeded)
    loaded = tm.load_active_bundle(seeded)
    assert loaded is not None
    pipe = tm.linear_pipeline(loaded[1]["model"])
    assert pipe is not None
    with psycopg.connect(seeded) as conn:
        x, _, _ = features_for_day(conn, TODAY - timedelta(days=1))
    contribs = tm.linear_contributions(pipe, x)
    logit = pipe.decision_function(x)
    intercept = float(pipe[-1].intercept_[0])
    assert contribs.shape == x.shape
    np.testing.assert_allclose(contribs.sum(axis=1) + intercept, logit, atol=1e-9)
    assert tm.linear_pipeline(tm._make_hgb()) is None
    assert (
        tm.linear_pipeline(
            tm._calibrate(tm._make_hgb().fit(x, np.arange(len(x)) % 2), x, np.arange(len(x)) % 2)
        )
        is None
    )


def test_shadow_reasons_come_from_the_linear_model(seeded: str) -> None:
    _register_logreg(seeded)
    day = TODAY - timedelta(days=1)
    assert tm.shadow_predict(seeded, day, top_n=5) == 5
    with psycopg.connect(seeded, row_factory=dict_row) as conn:
        rows = conn.execute("SELECT confidence, features, reasons FROM predictions").fetchall()
    for r in rows:
        f, reasons = r["features"], r["reasons"]
        print(round(r["confidence"], 3), reasons)
        assert 1 <= len(reasons) <= 3
        for text in reasons:
            if "mention" in text and "this week" in text and "Most" not in text:
                assert int(text.split()[0]) == f["c7"]
            if text.startswith("Mentions up"):
                assert f["g3"] > 1 or f["g7"] > 1
            if text.startswith("Discussed on"):
                assert int(text.split()[2]) == f["nsrc7"]


def test_shadow_reasons_fall_back_to_template_for_boosted_trees(seeded: str) -> None:
    from src.features.trend_dataset import build_dataset

    with psycopg.connect(seeded) as conn:
        x, _, y_b, _, names = build_dataset(
            conn, D0 + timedelta(days=28), TODAY - timedelta(days=1), tm.HORIZON
        )
    known = y_b != -1
    x, y = x[known], y_b[known]
    model = tm._calibrate(tm._make_hgb().fit(x, y), x, y)
    reg = ModelRegistry(seeded)
    v = reg.save(
        "trend",
        dump_joblib({"model": model, "kind": "hgb", "feature_names": list(names), "label": "B"}),
        "joblib",
        {"label": "B"},
    )
    reg.promote("trend", v)
    assert tm.shadow_predict(seeded, TODAY - timedelta(days=1), top_n=3) == 3
    with psycopg.connect(seeded, row_factory=dict_row) as conn:
        rows = conn.execute("SELECT features, reasons FROM predictions").fetchall()
    from src.ml.explain import reasons_from_features

    assert all(r["reasons"] == reasons_from_features(r["features"]) for r in rows)


def test_model_mode_serves_one_batch_of_the_active_version(db_url: str) -> None:
    with psycopg.connect(db_url) as conn:
        conn.execute(
            "INSERT INTO model_registry (name, version, artifact, artifact_format, is_active, "
            "metrics) VALUES ('trend', 2, ''::bytea, 'joblib', TRUE, %s)",
            (json.dumps({"label": "B", "B": {"prevalence": 0.06}}),),
        )
        for name, version, days_ago in [
            ("Rust", "trend:v2", 0),
            ("Go", "trend:v2", 0),
            ("Python", "trend:v2", 1),  # older day of the active version
            ("Docker", "trend:v1", 0),  # other version, same day
            ("Redis", "trend:v3", 0),  # not the active version
        ]:
            conn.execute(
                "INSERT INTO predictions (name, confidence, model_version, predicted_at) "
                "VALUES (%s, 0.3, %s, NOW() - make_interval(days => %s))",
                (name, version, days_ago),
            )
        conn.execute("UPDATE tech_names SET canonical_name = canonical_name")
        conn.commit()
    assert set(asyncio.run(_serve(db_url, "model"))) == {"Rust", "Go"}


def _register_old_logreg(url: str) -> tuple[int, list[str]]:
    """Activate a linear bundle trained before the signal features existed."""
    from sklearn.linear_model import LogisticRegression
    from sklearn.pipeline import make_pipeline
    from sklearn.preprocessing import StandardScaler

    from src.features.trend_dataset import build_dataset

    with psycopg.connect(url) as conn:
        x, _, y_b, _, names = build_dataset(
            conn, D0 + timedelta(days=28), TODAY - timedelta(days=1), tm.HORIZON
        )
    old = list(names[:-4])
    assert "npm_dl7_ratio" not in old and len(old) == 23
    known = y_b != -1
    x, y = x[known][:, :23], y_b[known]
    half = len(y) // 2
    pipe = make_pipeline(StandardScaler(), LogisticRegression(max_iter=500)).fit(x[:half], y[:half])
    model = tm._calibrate(pipe, x[half:], y[half:])
    bundle = {"model": model, "kind": "logreg", "feature_names": old, "label": "B"}
    reg = ModelRegistry(url)
    v = reg.save("trend", dump_joblib(bundle), "joblib", {"label": "B", "B": {"prevalence": 0.2}})
    reg.promote("trend", v)
    return v, old


def test_old_bundle_scores_on_its_own_columns(seeded: str) -> None:
    from src.features.trend_dataset import FEATURE_NAMES, features_for_day

    _, old = _register_old_logreg(seeded)
    loaded = tm.load_active_bundle(seeded)
    assert loaded is not None
    bundle = loaded[1]
    with psycopg.connect(seeded) as conn:
        x, _, names = features_for_day(conn, TODAY - timedelta(days=1))
    assert names == FEATURE_NAMES and x.shape[1] == len(FEATURE_NAMES) > len(old)
    prob = tm.score_bundle(bundle, x, names)
    np.testing.assert_allclose(prob, tm._proba(bundle["model"], x[:, : len(old)]))
    # shuffled columns still resolve by name, not by position
    perm = [names[i] for i in reversed(range(len(names)))]
    np.testing.assert_allclose(tm.score_bundle(bundle, x[:, ::-1], perm), prob)
    with pytest.raises(ValueError, match="feature names differ"):
        tm.score_bundle(bundle, x[:, :5], names[:5])


def test_shadow_predict_keeps_serving_an_old_bundle(seeded: str) -> None:
    v, old = _register_old_logreg(seeded)
    assert tm.shadow_predict(seeded, TODAY - timedelta(days=1), top_n=4) == 4
    with psycopg.connect(seeded, row_factory=dict_row) as conn:
        rows = conn.execute("SELECT model_version, features, reasons FROM predictions").fetchall()
    assert {r["model_version"] for r in rows} == {f"trend:v{v}"}
    for r in rows:
        assert "npm_dl7_ratio" in r["features"]  # all current features are stored
        assert not any("npm" in t or "PyPI" in t or "GitHub star" in t for t in r["reasons"])


def test_old_active_bundle_is_still_compared_for_promotion(seeded: str) -> None:
    _register_old_logreg(seeded)
    out = tm.train_trend(seeded)
    assert out["active_on_test"] is not None and out["active_on_test"]["pr_auc"] > 0
