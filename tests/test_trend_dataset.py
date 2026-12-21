"""Tests for the trend dataset builder."""

from __future__ import annotations

from collections.abc import Callable, Iterator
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


def add_signals(
    conn: psycopg.Connection, name: str, eco: str, value: Callable[[int], int], lo: int, hi: int
) -> None:
    """One tech_signals_daily row per day offset in [lo, hi] (offsets from D0)."""
    with conn.cursor() as cur:
        cur.executemany(
            "INSERT INTO tech_signals_daily (tech_id, day, ecosystem, value) VALUES (%s,%s,%s,%s)",
            [(tid(conn, name), D0 + timedelta(days=o), eco, value(o)) for o in range(lo, hi + 1)],
        )


def seed_signals(conn: psycopg.Connection) -> None:
    # npm: 100/day, 200/day over the 7 download days that count at T (T-8..T-2 = offsets 5..11)
    add_signals(conn, "Rust", "npm", lambda o: 200 if 5 <= o <= 11 else 100, -45, 20)
    add_signals(conn, "Rust", "github", lambda o: 1000 + 5 * o, -45, 20)  # +35 stars in 7 days
    add_signals(conn, "Go", "pypi", lambda o: 50, -45, 20)  # flat


def test_signal_feature_values(conn: psycopg.Connection) -> None:
    seed_spike(conn)
    seed_signals(conn)
    backfill(conn, D0, END)
    x, _, _, keys, names = build_dataset(conn, T, END)
    assert names[-4:] == ["npm_dl7_ratio", "pypi_dl7_ratio", "stars_gain7", "has_package"]
    rust = dict(zip(names, x[keys.index((tid(conn, "Rust"), T))], strict=True))
    assert rust["npm_dl7_ratio"] == pytest.approx(2.0)
    assert rust["pypi_dl7_ratio"] == 0
    assert rust["stars_gain7"] == 35
    assert rust["has_package"] == 1
    go = dict(zip(names, x[keys.index((tid(conn, "Go"), T))], strict=True))
    assert go["pypi_dl7_ratio"] == pytest.approx(1.0)
    assert go["npm_dl7_ratio"] == 0 and go["stars_gain7"] == 0 and go["has_package"] == 1


def test_missing_signals_are_zero(conn: psycopg.Connection) -> None:
    seed_spike(conn)
    backfill(conn, D0, END)
    x, _, _, keys, names = build_dataset(conn, T, END)
    assert (x[:, -4:] == 0).all() and len(keys) > 0
    # a single star snapshot gives no gain, and a young download series gives no ratio
    add_signals(conn, "Rust", "github", lambda o: 900, 13, 13)
    add_signals(conn, "Rust", "npm", lambda o: 100, 10, 13)
    x, _, _, keys, names = build_dataset(conn, T, END)
    f = dict(zip(names, x[keys.index((tid(conn, "Rust"), T))], strict=True))
    assert f["stars_gain7"] == 0 and f["npm_dl7_ratio"] == 0 and f["has_package"] == 1


def test_signal_features_do_not_see_the_future(conn: psycopg.Connection) -> None:
    seed_spike(conn)
    seed_signals(conn)
    backfill(conn, D0, END)
    x1, _, _, keys1, _ = build_dataset(conn, D0 + timedelta(days=7), END)
    cut = (T - D0).days
    conn.execute("DELETE FROM tech_signals_daily WHERE day > %s", (T,))
    x_cut, _, _, keys_cut, _ = build_dataset(conn, D0 + timedelta(days=7), END)
    add_signals(conn, "Rust", "npm", lambda o: 10**7, cut + 1, 20)  # future rows change
    add_signals(conn, "Rust", "github", lambda o: 10**7, cut + 1, 20)
    add_signals(conn, "Go", "pypi", lambda o: 10**7, cut + 1, 20)
    x2, _, _, keys2, _ = build_dataset(conn, D0 + timedelta(days=7), END)
    assert keys1 == keys_cut == keys2
    for i, (_, d) in enumerate(keys1):
        if d <= T:
            assert np.array_equal(x_cut[i], x2[i]), keys1[i]
            assert np.array_equal(x1[i], x_cut[i]), keys1[i]
    # and the day itself: the latest two download days are not used (lag)
    conn.execute(
        "UPDATE tech_signals_daily SET value = 10000000 WHERE ecosystem = 'npm' AND day >= %s "
        "AND day <= %s",
        (T - timedelta(days=1), T),
    )
    x3, _, _, keys3, _ = build_dataset(conn, D0 + timedelta(days=7), END)
    i = keys3.index((tid(conn, "Rust"), T))
    assert x3[i][-4] == pytest.approx(x_cut[keys_cut.index((tid(conn, "Rust"), T))][-4])


def test_features_for_day_includes_signals(conn: psycopg.Connection) -> None:
    seed_spike(conn)
    seed_signals(conn)
    backfill(conn, D0, END)
    x, _, _, keys, names = build_dataset(conn, T, END)
    xs, ks, names2 = features_for_day(conn, T)
    assert names == names2
    for i, k in enumerate(ks):
        assert np.array_equal(xs[i], x[keys.index(k)])
