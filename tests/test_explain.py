from __future__ import annotations

import asyncio
from typing import Any

import psycopg
import pytest
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from api.cache import _cache
from api.routes.predictions import get_predictions
from src.ml.explain import confidence_label, reasons_from_features, reasons_from_signals
from src.repository import Predictions


def test_reasons_from_features_ranked_and_supported() -> None:
    f = {
        "c3": 6, "c7": 12, "c28": 15, "g3": 2.8, "nsrc7": 3,
        "pct_mean7": 0.9, "days_since_first": 12,
    }  # fmt: skip
    r = reasons_from_features(f)
    assert r[0] == "Mentions this week are 3.2x its 4-week average"
    assert "Discussed on 3 sources this week" in r
    assert "New: first seen 12 days ago" in r
    assert len(r) == 4
    assert "Mentions up 180% vs the previous 3 days" in r or "High engagement on its posts" in r


def test_reasons_skip_missing_zero_and_weak() -> None:
    assert reasons_from_features(None) == []
    assert reasons_from_features({}) == []
    weak = {
        "c3": 1,
        "c7": 3,
        "c28": 12,
        "g3": 1.0,
        "nsrc7": 1,
        "pct_mean7": 0.3,
        "days_since_first": 200,
    }
    assert reasons_from_features(weak) == []
    assert reasons_from_features({"c7": 0, "c28": 5, "days_since_first": 3, "nsrc7": 1}) == []


def test_new_reason_singular_day_and_growth() -> None:
    r = reasons_from_features({"c3": 5, "c7": 5, "c28": 5, "g3": 1.8, "days_since_first": 1})
    assert "New: first seen 1 day ago" in r
    assert "Mentions up 80% vs the previous 3 days" in r


def test_reasons_from_signals() -> None:
    assert reasons_from_signals(
        ["new_multi_source", "spike_150%", "multi_source_3", "model", "x"]
    ) == [
        "New this week and seen on multiple sources",
        "Mentions spiked 150%",
        "Discussed on 3 sources",
    ]
    assert reasons_from_signals(None) == []
    assert reasons_from_signals(["spike_40"]) == ["Mentions spiked 40%"]


def test_confidence_label_thresholds() -> None:
    assert confidence_label(0.25, 0.1) == "high"
    assert confidence_label(0.2499, 0.1) == "medium"
    assert confidence_label(0.1, 0.1) == "medium"
    assert confidence_label(0.0999, 0.1) == "low"
    assert confidence_label(0.25, None) == "high"  # fallback base rate 0.1
    assert confidence_label(0.25, 0.0) == "high"
    assert confidence_label(0.6, None, is_model=False) == "high"
    assert confidence_label(0.4, None, is_model=False) == "medium"
    assert confidence_label(0.39, None, is_model=False) == "low"


async def _serve(url: str, source: str, **kw: Any) -> dict[str, Any]:
    _cache.clear()
    async with await psycopg.AsyncConnection.connect(url, row_factory=dict_row) as conn:
        out: dict[str, Any] = await get_predictions(
            min_confidence=kw.get("min_confidence"), limit=10, repo=Predictions(conn), source=source
        )
    return out


def _seed_preds(url: str) -> None:
    feats = {
        "c3": 4,
        "c7": 9,
        "c28": 12,
        "g3": 2.0,
        "nsrc7": 3,
        "pct_mean7": 0.5,
        "days_since_first": 400,
    }
    with psycopg.connect(url) as c:
        for name, conf, version, signals, features in [
            ("Rust", 0.6, "rule:rising_stars", ["new_multi_source", "spike_150%"], None),
            ("Docker", 0.4, None, ["multi_source_3"], None),
            ("Go", 0.3, "trend:v1", ["model"], feats),
            ("Python", 0.05, "trend:v1", ["model"], None),
        ]:
            c.execute(
                "INSERT INTO predictions (name, confidence, model_version, signals, features, status) "
                "VALUES (%s,%s,%s,%s,%s,'active')",
                (name, conf, version, signals, Jsonb(features) if features else None),
            )
        c.commit()


def _seed_model(url: str, prevalence: float = 0.095, active: bool = True) -> None:
    with psycopg.connect(url) as c:
        c.execute(
            "INSERT INTO model_registry (name, version, metrics, params, artifact, artifact_format, is_active) "
            "VALUES ('trend', 1, %s, '{}', %s, 'npz', %s)",
            (Jsonb({"A": {"prevalence": prevalence}}), b"x", active),
        )
        c.commit()


def test_rule_mode_response(db_url: str) -> None:
    _seed_preds(db_url)
    out = asyncio.run(_serve(db_url, "rule"))
    assert out["count"] == 2 and out["base_rate"] is None and out["as_of"] is not None
    by = {p["name"]: p for p in out["predictions"]}
    rust = by["Rust"]
    assert rust["confidence"] == 0.6 and rust["signals"] == ["new_multi_source", "spike_150%"]
    assert {"url", "predicted_at"} <= rust.keys() and "features" not in rust
    assert rust["source"] == "rule" and rust["model_version"] == "rule:rising_stars"
    assert rust["reasons"] == ["New this week and seen on multiple sources", "Mentions spiked 150%"]
    assert rust["confidence_label"] == "high" and by["Docker"]["confidence_label"] == "medium"
    assert by["Docker"]["source"] == "rule" and by["Docker"]["model_version"] is None
    assert sorted(p["rank"] for p in out["predictions"]) == [1, 2]
    assert out["as_of"] == max(p["predicted_at"] for p in out["predictions"])


def test_model_mode_response_with_registry(db_url: str) -> None:
    _seed_preds(db_url)
    _seed_model(db_url)
    out = asyncio.run(_serve(db_url, "model"))
    assert out["base_rate"] == 0.095 and out["count"] == 2
    go, py = out["predictions"]
    assert (go["name"], go["rank"], py["rank"]) == ("Go", 1, 2) or (py["name"], go["name"]) == (
        "Python",
        "Go",
    )
    by = {p["name"]: p for p in out["predictions"]}
    assert by["Go"]["source"] == "model" and by["Go"]["model_version"] == "trend:v1"
    assert by["Go"]["confidence"] == 0.3 and by["Go"]["signals"] == ["model"]
    assert by["Go"]["confidence_label"] == "high" and by["Python"]["confidence_label"] == "low"
    assert by["Go"]["reasons"][0] == "Mentions this week are 3.0x its 4-week average"
    assert by["Python"]["reasons"] == []
    assert "features" not in by["Go"]
    assert sorted(p["rank"] for p in out["predictions"]) == [1, 2]


def test_model_mode_prefers_stored_reasons_and_label_b_base_rate(db_url: str) -> None:
    _seed_preds(db_url)
    with psycopg.connect(db_url) as c:
        c.execute(
            "UPDATE predictions SET reasons = %s WHERE name = 'Go'",
            (Jsonb(["9 mentions this week"]),),
        )
        c.execute(
            "INSERT INTO model_registry (name, version, metrics, params, artifact, "
            "artifact_format, is_active) VALUES ('trend', 1, %s, '{}', %s, 'npz', TRUE)",
            (Jsonb({"label": "B", "A": {"prevalence": 0.5}, "B": {"prevalence": 0.06}}), b"x"),
        )
        c.commit()
    out = asyncio.run(_serve(db_url, "model"))
    by = {p["name"]: p for p in out["predictions"]}
    assert out["base_rate"] == 0.06
    assert by["Go"]["reasons"] == ["9 mentions this week"] and "reasons" in by["Go"]
    assert by["Go"]["confidence_label"] == "high"


def test_model_mode_without_active_model(db_url: str) -> None:
    _seed_preds(db_url)
    _seed_model(db_url, active=False)
    out = asyncio.run(_serve(db_url, "model"))
    assert out["base_rate"] is None and out["predictions"] == []  # no active model, no batch


def test_ranks_follow_filtered_list(db_url: str) -> None:
    _seed_preds(db_url)
    _seed_model(db_url)
    out = asyncio.run(_serve(db_url, "model", min_confidence=0.1))
    assert [(p["name"], p["rank"]) for p in out["predictions"]] == [("Go", 1)]


def test_empty_result(db_url: str) -> None:
    out = asyncio.run(_serve(db_url, "rule"))
    assert out == {"predictions": [], "count": 0, "base_rate": None, "as_of": None}


def test_reasons_from_contributions_only_state_supported_facts() -> None:
    from src.ml.explain import reasons_from_contributions

    feats = {
        "c7": 8, "c28": 10, "nsrc7": 3, "g3": 1.0, "frac7_28": 0.8,
        "pct_mean7": 0.4, "days_since_first": 12, "src7_reddit": 2, "src7_arxiv": 0,
    }  # fmt: skip
    contribs = {
        "g3": 0.9,  # large but g3 <= 1: must not claim growth
        "c7": 0.8,
        "pct_mean7": 0.7,  # engagement below average: must not claim it
        "src7_arxiv": 0.6,  # zero mentions there: must not claim it
        "nsrc7": 0.5,
        "src7_reddit": 0.4,
        "frac7_28": 0.3,
        "days_since_first": 0.01,  # below threshold
    }
    assert reasons_from_contributions(feats, contribs) == [
        "8 mentions this week",
        "Discussed on 3 sources this week",
        "Active on Reddit",
    ]
    assert reasons_from_contributions(feats, {"c7": -1.0}) == []
    assert reasons_from_contributions(None, contribs) == []
    up = reasons_from_contributions({"g3": 2.5, "c7": 1}, {"g3": 1.0, "c7": 0.5})
    assert up == ["Mentions up 150% in the last 3 days", "1 mention this week"]


def test_signal_reasons_need_supporting_values() -> None:
    from src.ml.explain import reasons_from_contributions

    f = {"npm_dl7_ratio": 1.8, "pypi_dl7_ratio": 1.5, "stars_gain7": 1234, "has_package": 1}
    c = {"npm_dl7_ratio": 0.9, "pypi_dl7_ratio": 0.5, "stars_gain7": 0.4, "has_package": 0.3}
    assert reasons_from_contributions(f, c) == [
        "npm downloads up 80% this week vs its monthly average",
        "PyPI downloads up 50% this week vs its monthly average",
        "1,234 new GitHub stars this week",
    ]
    weak = {"npm_dl7_ratio": 1.24, "pypi_dl7_ratio": 0.0, "stars_gain7": 0.0, "has_package": 1}
    assert reasons_from_contributions(weak, c) == []
    assert reasons_from_contributions({**weak, "stars_gain7": 1}, c) == [
        "1 new GitHub star this week"
    ]
    assert reasons_from_contributions({**f, "npm_dl7_ratio": 1.25}, {"npm_dl7_ratio": 1.0}) == [
        "npm downloads up 25% this week vs its monthly average"
    ]
    # a signal that did not push the score up is not a reason
    assert reasons_from_contributions(f, {"npm_dl7_ratio": -0.5, "stars_gain7": 0.01}) == []


@pytest.mark.parametrize(
    ("days", "expected"),
    [
        (0, ["New: first seen 0 days ago"]),
        (1, ["New: first seen 1 day ago"]),
        (29, ["New: first seen 29 days ago"]),
        (30, []),
        (59, []),
        (60, ["Established: tracked for 2 months"]),
        (400, ["Established: tracked for 13 months"]),
    ],
)
def test_days_since_first_reason_wording(days: int, expected: list[str]) -> None:
    from src.ml.explain import reasons_from_contributions

    got = reasons_from_contributions({"days_since_first": days}, {"days_since_first": 0.5})
    assert got == expected
