"""Tests for the trend dataset builder."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, date, datetime, timedelta

import numpy as np
import psycopg
import pytest

from src.features.daily_stats import backfill
from src.features.linking import link_mentions
from src.features.trend_dataset import build_dataset, features_for_day
from tests.test_linking import add_mention

D0 = date(2026, 6, 1)
END = D0 + timedelta(days=20)
T = D0 + timedelta(days=13)


def at(d: date) -> datetime:
    return datetime(d.year, d.month, d.day, 12, tzinfo=UTC)


@pytest.fixture
def conn(db_url: str) -> Iterator[psycopg.Connection]:
    with psycopg.connect(db_url) as c:
        yield c


def tid(conn: psycopg.Connection, name: str) -> int:
    row = conn.execute("SELECT id FROM tech_names WHERE canonical_name = %s", (name,)).fetchone()
    assert row is not None
    return int(row[0])


def add_series(conn: psycopg.Connection, name: str, per_day: dict[int, int], source: str) -> None:
    ids = []
    for offset, n in per_day.items():
        for k in range(n):
            ids.append(
                add_mention(
                    conn,
                    source,
                    name,
                    f"{name} item",
                    url=f"https://x/{name}/{offset}/{k}",
                    when=at(D0 + timedelta(days=offset)),
                    score=float(k),
                    stars=offset,
                )
            )
    link_mentions(conn, ids)


def seed_spike(conn: psycopg.Connection) -> None:
    add_series(
        conn,
        "Rust",
        {**dict.fromkeys(range(14), 1), **dict.fromkeys(range(14, 21), 4)},
        "hackernews",
    )
    add_series(conn, "Go", dict.fromkeys(range(21), 1), "reddit")


def test_spike_labelled_a_and_tail_excluded(conn: psycopg.Connection) -> None:
    seed_spike(conn)
    backfill(conn, D0, END)
    x, ya, yb, keys, names = build_dataset(conn, D0 + timedelta(days=7), END)
    assert x.shape == (len(keys), len(names)) and len(ya) == len(yb) == len(keys)
    rust, go = tid(conn, "Rust"), tid(conn, "Go")
    label = dict(zip(keys, ya, strict=True))
    assert label[(rust, T)] == 1
    assert label[(go, T)] == 0
    assert max(d for _, d in keys) == END - timedelta(days=7)
    assert min(d for _, d in keys) == D0 + timedelta(days=7)


def test_feature_values(conn: psycopg.Connection) -> None:
    seed_spike(conn)
    backfill(conn, D0, END)
    x, _, _, keys, names = build_dataset(conn, T, END)
    row = x[keys.index((tid(conn, "Rust"), T))]
    f = dict(zip(names, row, strict=True))
    assert (f["c1"], f["c3"], f["c7"], f["c14"], f["c28"]) == (1, 3, 7, 14, 14)
    assert f["frac7_28"] == pytest.approx(0.5)
    assert f["nsrc7"] == 1 and f["src7_hackernews"] == 7 and f["src7_reddit"] == 0
    assert f["max_stars28"] == 13
    assert f["days_since_first"] == 13
    assert f["g7"] == pytest.approx(8 / 8)


def test_label_b_top10_entry(conn: psycopg.Connection) -> None:
    seed_spike(conn)
    backfill(conn, D0, END)
    for offset in range(8, 14):  # Go in the top 10 in the past window only
        conn.execute(
            "INSERT INTO trends (name, mentions, score, calculated_at, score_version) VALUES ('Go', 3, 9, %s, 2)",
            (at(D0 + timedelta(days=offset)),),
        )
    for offset in range(14, 19):  # Rust enters afterwards
        conn.execute(
            "INSERT INTO trends (name, mentions, score, calculated_at, score_version) VALUES ('Rust', 3, 9, %s, 2)",
            (at(D0 + timedelta(days=offset)),),
        )
    _, _, yb, keys, _ = build_dataset(conn, T, END)
    label = dict(zip(keys, yb, strict=True))
    assert label[(tid(conn, "Rust"), T)] == 1
    assert label[(tid(conn, "Go"), T)] == 0


def test_label_b_unknown_without_trend_runs(conn: psycopg.Connection) -> None:
    seed_spike(conn)
    backfill(conn, D0, END)
    _, _, yb, _, _ = build_dataset(conn, T, END)
    assert set(yb.tolist()) == {-1}


def test_features_do_not_see_the_future(conn: psycopg.Connection) -> None:
    seed_spike(conn)
    backfill(conn, D0, END)
    x1, _, _, keys1, _ = build_dataset(conn, D0 + timedelta(days=7), END)
    add_series(conn, "Rust", {15: 9, 18: 5}, "lobsters")
    add_series(conn, "Zig", {16: 5}, "reddit")
    backfill(conn, T + timedelta(days=1), END)  # only days after T change
    x2, _, _, keys2, _ = build_dataset(conn, D0 + timedelta(days=7), END)
    idx2 = {k: i for i, k in enumerate(keys2)}
    for i, key in enumerate(keys1):
        if key[1] <= T:
            assert np.array_equal(x1[i], x2[idx2[key]]), key


def test_features_for_day_matches_dataset_row(conn: psycopg.Connection) -> None:
    seed_spike(conn)
    backfill(conn, D0, END)
    x, _, _, keys, names = build_dataset(conn, T, END)
    xs, ks, names2 = features_for_day(conn, T)
    assert names == names2
    for i, k in enumerate(ks):
        assert np.allclose(xs[i], x[keys.index(k)])
    assert features_for_day(conn, D0 - timedelta(days=200))[1] == []


def test_empty_range(conn: psycopg.Connection) -> None:
    x, ya, yb, keys, names = build_dataset(conn, D0, D0 + timedelta(days=3))
    assert x.shape == (0, len(names)) and len(ya) == len(yb) == 0 and keys == []
