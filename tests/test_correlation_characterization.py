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


def seed_counts(url: str, counts: dict[str, list[int]], approved: bool = True) -> None:
    """Insert counts[name][w] mentions for each tech in week w.

    With `approved`, each name becomes a tech with an approved alias and its mentions are
    linked in mention_tech (the input find_correlations reads). Otherwise the mentions are
    raw rows of an unreviewed name.
    """
    with psycopg.connect(url) as conn, conn.cursor() as cur:
        for name, per_week in counts.items():
            tech_id = None
            if approved:
                cur.execute(
                    "INSERT INTO tech_names (canonical_name) VALUES (%s) RETURNING id", (name,)
                )
                row = cur.fetchone()
                assert row
                tech_id = row[0]
                cur.execute(
                    "INSERT INTO tech_aliases (tech_id, alias, status) VALUES (%s, %s, 'approved')",
                    (tech_id, name.lower()),
                )
            for w, n in enumerate(per_week):
                for i in range(n):
                    cur.execute(
                        "INSERT INTO mentions (source, name, url, collected_at) "
                        "VALUES ('test', %s, %s, %s) RETURNING id",
                        (name, f"http://x/{i}", MONDAY + timedelta(weeks=w, hours=i)),
                    )
                    mention = cur.fetchone()
                    assert mention
                    if tech_id is not None:
                        cur.execute(
                            "INSERT INTO mention_tech (mention_id, tech_id, extractor_version) "
                            "VALUES (%s, %s, 'test')",
                            (mention[0], tech_id),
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
    # Unreviewed junk that moves exactly like Corr0..Corr5 must never be reported.
    seed_counts(
        db_url, {"3rd": fixture_counts()["Corr0"], "week": fixture_counts()["Corr1"]}, False
    )
    return db_url


EXPECTED_FILE = Path(__file__).parent / "fixtures" / "correlation_expected.json"
EXPECTED = json.loads(EXPECTED_FILE.read_text()) if EXPECTED_FILE.exists() else {}


def test_default_output_pinned(seeded_url: str) -> None:
    assert find_correlations() == EXPECTED["default"]


def test_low_threshold_output_pinned(seeded_url: str) -> None:
    assert find_correlations(min_correlation=-1.0, min_weeks=2) == EXPECTED["low"]


def test_mentions_from_warming_up_feeds_are_ignored(
    db_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Weekly counts use the same warm-up rule as daily stats, so a backfill adds no jump."""
    monkeypatch.setenv("DATABASE_URL", db_url)
    monkeypatch.setenv("GITHUB_TOKEN", "dummy")
    rng = np.random.default_rng(7)
    base = rng.integers(1, 6, size=10).tolist()
    seed_counts(db_url, {"Alpha": base, "Beta": base})
    assert find_correlations(min_correlation=0.9, min_weeks=4)
    with psycopg.connect(db_url) as conn:
        conn.execute(
            "INSERT INTO feeds (feed, source, started_at) VALUES ('devto:tag:x', 'devto', %s)",
            (MONDAY + timedelta(weeks=9),),
        )
        # Beta's mentions now come from a feed that started in week 9: all held out
        conn.execute(
            "UPDATE mentions SET feed = 'devto:tag:x' WHERE id IN (SELECT mt.mention_id "
            "FROM mention_tech mt JOIN tech_names t ON t.id = mt.tech_id "
            "WHERE t.canonical_name = 'Beta')"
        )
    assert find_correlations(min_correlation=0.9, min_weeks=4) == []
