"""Pins find_correlations output on a deterministic DB fixture."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import numpy as np
import psycopg
import pytest

from src.analysis.correlation import find_correlations

MONDAY = datetime(2024, 1, 1, 12, tzinfo=UTC)


def seed_counts(url: str, counts: dict[str, list[int]]) -> None:
    """Insert counts[name][w] mentions for each tech in week w."""
    rows = []
    for name, per_week in counts.items():
        for w, n in enumerate(per_week):
            rows.extend(
                ("test", name, f"http://x/{i}", MONDAY + timedelta(weeks=w, hours=i))
                for i in range(n)
            )
    with psycopg.connect(url) as conn, conn.cursor() as cur:
        cur.executemany(
            "INSERT INTO mentions (source, name, url, collected_at) VALUES (%s,%s,%s,%s)",
            rows,
        )


def fixture_counts() -> dict[str, list[int]]:
    rng = np.random.default_rng(42)
    base = rng.integers(1, 6, size=10)
    counts: dict[str, list[int]] = {}
    for k in range(6):  # correlated with base
        counts[f"Corr{k}"] = [int(b * (k + 1) + rng.integers(0, 2)) for b in base]
    for k in range(4):  # random sparse
        counts[f"rand{k}"] = [int(x) for x in rng.integers(0, 4, size=10)]
    counts["flat"] = [3] * 10  # zero variance
    counts["rare"] = [0] * 8 + [5, 9]  # fewer than min_weeks co-occurrences
    counts["late"] = [0] * 5 + [1, 2, 3, 4, 5]  # non-overlapping with early
    counts["early"] = [5, 4, 3, 2, 1] + [0] * 5
    return counts


@pytest.fixture
def seeded_url(db_url: str, monkeypatch: pytest.MonkeyPatch) -> str:
    monkeypatch.setenv("DATABASE_URL", db_url)
    monkeypatch.setenv("GITHUB_TOKEN", "dummy")
    seed_counts(db_url, fixture_counts())
    return db_url


EXPECTED_FILE = Path(__file__).parent / "fixtures" / "correlation_expected.json"
EXPECTED = json.loads(EXPECTED_FILE.read_text()) if EXPECTED_FILE.exists() else {}


def test_default_output_pinned(seeded_url: str) -> None:
    assert find_correlations() == EXPECTED["default"]


def test_low_threshold_output_pinned(seeded_url: str) -> None:
    assert find_correlations(min_correlation=-1.0, min_weeks=2) == EXPECTED["low"]
