"""Tests for lifecycle prediction."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import psycopg
import pytest

from src.analysis.lifecycle import classify_weekly, predict_lifecycle


def test_rising_trend() -> None:
    result = classify_weekly("test", [1.0, 2.0, 3.0, 4.0])
    assert result["phase"] == "rising"
    assert result["momentum"] > 0


def test_declining_trend() -> None:
    result = classify_weekly("test", [10.0, 8.0, 5.0, 2.0])
    assert result["phase"] == "declining"
    assert result["momentum"] < 0


def test_stable_trend() -> None:
    assert classify_weekly("test", [5.0, 5.1, 4.9, 5.0])["phase"] == "stable"


def test_peaking_trend() -> None:
    assert (
        classify_weekly("test", [1.0, 2.0, 3.0, 4.0, 30.0, 40.0, 41.0, 40.0])["phase"] == "peaking"
    )


def test_insufficient_data() -> None:
    for counts in ([], [5.0], [5.0, 6.0]):
        assert classify_weekly("test", counts) == {
            "name": "test",
            "phase": "stable",
            "momentum": 0.0,
        }


def test_tiny_volume_is_stable() -> None:
    assert classify_weekly("test", [0.0, 0.0, 1.0, 2.0])["phase"] == "stable"


def test_momentum_is_scale_free() -> None:
    small = [2.0, 3.0, 4.5, 6.75]
    big = [x * 500 for x in small]
    assert classify_weekly("a", small)["momentum"] == classify_weekly("b", big)["momentum"]
    assert classify_weekly("a", small)["phase"] == classify_weekly("b", big)["phase"] == "rising"


def _seed_weekly(url: str, name: str, weekly: list[int]) -> None:
    """`weekly` mentions per week, oldest first, all on the first day of each 7-day bucket."""
    today = datetime.now(UTC).date()
    with psycopg.connect(url) as c:
        row = c.execute("SELECT id FROM tech_names WHERE canonical_name = %s", (name,)).fetchone()
        assert row is not None
        for i, n in enumerate(weekly):
            day = today - timedelta(days=(len(weekly) - 1 - i) * 7 + 1)
            c.execute(
                "INSERT INTO tech_daily_stats (tech_id, day, mentions, discussion_mentions, "
                "sources, first_seen) VALUES (%s, %s, %s, %s, 1, %s)",
                (row[0], day, n, n, today - timedelta(days=len(weekly) * 7)),
            )
        c.commit()


def test_predict_lifecycle_comparable_across_sizes(
    db_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DATABASE_URL", db_url)
    _seed_weekly(db_url, "Python", [100, 150, 225, 340, 510])
    _seed_weekly(db_url, "Zig", [2, 3, 4, 7, 10])
    big = predict_lifecycle("python")
    small = predict_lifecycle("Zig")
    assert big["phase"] == small["phase"] == "rising"
    assert abs(float(big["momentum"]) - float(small["momentum"])) < 0.1
    assert abs(float(big["momentum"])) < 5  # relative rate, not a raw count slope


def test_predict_lifecycle_unknown_or_no_data(db_url: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DATABASE_URL", db_url)
    assert predict_lifecycle("nonexistent-xyz") == {
        "name": "nonexistent-xyz",
        "phase": "stable",
        "momentum": 0.0,
    }
    assert predict_lifecycle("Python")["phase"] == "stable"


def test_predict_lifecycle_uses_shared_pool(db_url: str, monkeypatch: pytest.MonkeyPatch) -> None:
    from src.infra.db_pool import close_sync_pools

    monkeypatch.setenv("DATABASE_URL", db_url)
    _seed_weekly(db_url, "Python", [100, 150, 225, 340, 510])

    def no_direct_connect(*args: object, **kwargs: object) -> None:
        raise AssertionError("lifecycle must borrow from the shared pool")

    monkeypatch.setattr(psycopg, "connect", no_direct_connect)
    try:
        assert predict_lifecycle("Python")["phase"] == "rising"
    finally:
        close_sync_pools()
