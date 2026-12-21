"""Feature/label matrix for the trend model, built only from `tech_daily_stats`.

Unit: (tech, day t). Candidates are techs with at least one mention in t-6..t.
Features at t use stats rows with day <= t. Days without a stats row count as zero,
so stats must be built for the whole range (see daily_stats.backfill).

Labels (horizon h, default 7):
  A: mentions in t+1..t+h >= 2x mentions in t-h+1..t, and >= 3.
  B: the tech is in the current-version (emergence) trends top 10 during t+1..t+h and was not during t-h+1..t.
     Trends are matched to techs through approved aliases. B is -1 (unknown) if fewer
     than 4 of the h future days or fewer than 4 of the h past days have any trends run.
Rows whose label window extends past `end` are excluded.

Adoption signals come from `tech_signals_daily` (see `src/features/signals.py`). Downloads
for a day are final only once it has ended (and PyPI lags), so features at t use download
days <= t - SIGNAL_LAG_DAYS. GitHub stars are snapshots taken during the day, used up to t.
A missing signal gives 0, and `has_package` is 0 when the tech has no signal rows in the
window t-36..t.
"""

from __future__ import annotations

from collections import defaultdict
from datetime import date, timedelta
from typing import Any

import numpy as np
import numpy.typing as npt
import psycopg
from psycopg.rows import tuple_row

from src.score_version import CURRENT_SCORE_VERSION

SOURCES = (
    "arxiv",
    "devto",
    "github",
    "github_trending",
    "hackernews",
    "lobsters",
    "mastodon",
    "reddit",
    "stackoverflow",
)
HISTORY_DAYS = 28
SIGNAL_LAG_DAYS = 2
SIGNAL_LOOKBACK = SIGNAL_LAG_DAYS + 7 + 28  # oldest day a feature at t may read: t - 37
STAR_FILL_DAYS = 2  # carry the last star snapshot over at most this many missing days
STAR_WINDOW = 7
MIN_TREND_DAYS = 4
TOP_N = 10

FEATURE_NAMES: list[str] = [
    "c1",
    "c3",
    "c7",
    "c14",
    "c28",
    "frac7_28",
    "g3",
    "g7",
    "nsrc7",
    *[f"src7_{s}" for s in SOURCES],
    "pct_mean7",
    "pct_max7",
    "max_stars28",
    "sentiment_mean7",
    "days_since_first",
    "npm_dl7_ratio",
    "pypi_dl7_ratio",
    "stars_gain7",
    "has_package",
]

FloatArray = npt.NDArray[np.float64]
IntArray = npt.NDArray[np.int64]
Keys = list[tuple[int, date]]


def _cumsum(a: FloatArray) -> FloatArray:
    out: FloatArray = np.concatenate([np.zeros((*a.shape[:-1], 1)), a.cumsum(-1)], axis=-1)
    return out


def _window(cs: FloatArray, j: int, lo: int, hi: int) -> FloatArray:
    """Sum over day offsets [lo, hi] relative to day index j (clipped to the panel)."""
    n = cs.shape[-1] - 1
    left, right = min(max(j + lo, 0), n), min(max(j + hi + 1, 0), n)
    out: FloatArray = cs[..., right] - cs[..., left]
    return out


class _Panel:
    """Dense per-tech daily arrays over [first, last]."""

    def __init__(self, first: date, last: date, tech_ids: list[int]) -> None:
        self.first = first
        self.n_days = (last - first).days + 1
        self.tech_index = {t: i for i, t in enumerate(tech_ids)}
        self.tech_of = dict(enumerate(tech_ids))
        n = len(tech_ids)
        self.count = np.zeros((n, self.n_days))
        self.src = np.zeros((len(SOURCES), n, self.n_days))
        self.pct_sum = np.zeros((n, self.n_days))
        self.pct_max = np.zeros((n, self.n_days))
        self.stars = np.zeros((n, self.n_days))
        self.sent_sum = np.zeros((n, self.n_days))
        self.sent_n = np.zeros((n, self.n_days))
        self.first_seen = np.zeros(n, dtype=np.int64)
        self._cs: dict[str, FloatArray] = {}

    def day_index(self, d: date) -> int:
        return (d - self.first).days

    def cs(self, name: str) -> FloatArray:
        if not self._cs:
            self._cs = {
                "count": _cumsum(self.count),
                "pct_sum": _cumsum(self.pct_sum),
                "sent_sum": _cumsum(self.sent_sum),
                "sent_n": _cumsum(self.sent_n),
                "src": _cumsum(self.src),
            }
        return self._cs[name]


class _Signals:
    """Dense per-tech signal arrays over [first, last]; indexes follow the stats panel's tech order."""

    def __init__(self, first: date, last: date, n_techs: int) -> None:
        self.first = first
        n_days = (last - first).days + 1
        self.npm = np.zeros((n_techs, n_days))
        self.pypi = np.zeros((n_techs, n_days))
        self.stars = np.full((n_techs, n_days), np.nan)
        self.present = np.zeros((n_techs, n_days))
        self._npm_cs = self._pypi_cs = self._present_cs = np.zeros((0, 0))

    def finish(self) -> None:
        """Carry stars forward over short gaps and build the prefix sums."""
        filled = self.stars
        for k in range(1, STAR_FILL_DAYS + 1):
            gap = np.isnan(filled[:, k:])
            filled[:, k:] = np.where(gap, filled[:, :-k], filled[:, k:])
        self._npm_cs, self._pypi_cs = _cumsum(self.npm), _cumsum(self.pypi)
        self._present_cs = _cumsum(self.present)

    def ratio(self, cs: FloatArray, j: int) -> FloatArray:
        """7d downloads / weekly average of the 28d before them, ending at day index j - lag."""
        e = j - SIGNAL_LAG_DAYS
        recent = _window(cs, e, -6, 0)
        prior = _window(cs, e, -34, -7) / 4
        out: FloatArray = np.where(prior > 0, recent / np.maximum(prior, 1e-9), 0.0)
        return out

    def stars_gain(self, j: int) -> FloatArray:
        now, then = self.stars[:, j], self.stars[:, j - STAR_WINDOW]
        out: FloatArray = np.where(np.isnan(now) | np.isnan(then), 0.0, np.maximum(now - then, 0.0))
        return out

    def has_package(self, j: int) -> FloatArray:
        out: FloatArray = (_window(self._present_cs, j, -SIGNAL_LOOKBACK + 1, 0) > 0).astype(float)
        return out


def _load_signals(conn: psycopg.Connection[Any], panel: _Panel, last: date) -> _Signals:
    """Signal arrays covering SIGNAL_LOOKBACK days before the panel start, up to `last`."""
    first = panel.first - timedelta(days=SIGNAL_LOOKBACK)
    sig = _Signals(first, last, len(panel.tech_index))
    if panel.tech_index:
        with conn.cursor(row_factory=tuple_row) as cur:
            cur.execute(
                "SELECT tech_id, day, ecosystem, value FROM tech_signals_daily "
                "WHERE day BETWEEN %s AND %s AND tech_id = ANY(%s)",
                (first, last, list(panel.tech_index)),
            )
            for tech_id, day, eco, value in cur.fetchall():
                i, j = panel.tech_index[tech_id], (day - first).days
                if eco == "npm":
                    sig.npm[i, j] = value
                elif eco == "pypi":
                    sig.pypi[i, j] = value
                elif eco == "github":
                    sig.stars[i, j] = value
                else:
                    continue
                sig.present[i, j] = 1
    sig.finish()
    return sig


def _load_panel(conn: psycopg.Connection[Any], first: date, last: date) -> _Panel:
    with conn.cursor(row_factory=tuple_row) as cur:
        cur.execute(
            "SELECT tech_id, day, mentions, per_source, score_pct_mean, score_pct_max, "
            "max_stars, sentiment_mean, first_seen FROM tech_daily_stats "
            "WHERE day BETWEEN %s AND %s ORDER BY tech_id, day",
            (first, last),
        )
        rows = cur.fetchall()
    panel = _Panel(first, last, sorted({r[0] for r in rows}))
    src_index = {s: i for i, s in enumerate(SOURCES)}
    for tech_id, day, mentions, per_source, pmean, pmax, stars, sent, first_seen in rows:
        i, j = panel.tech_index[tech_id], panel.day_index(day)
        panel.count[i, j] = mentions
        for s, n in (per_source or {}).items():
            if s in src_index:
                panel.src[src_index[s], i, j] = n
        panel.pct_sum[i, j] = (pmean or 0.0) * mentions
        panel.pct_max[i, j] = pmax or 0.0
        panel.stars[i, j] = stars or 0
        if sent is not None:
            panel.sent_sum[i, j] = sent
            panel.sent_n[i, j] = 1
        panel.first_seen[i] = (first_seen - first).days
    return panel


def _rolling_max(a: FloatArray, j: int, length: int) -> FloatArray:
    out: FloatArray = a[:, max(j - length + 1, 0) : j + 1].max(axis=1)
    return out


def _candidates(panel: _Panel, j: int) -> IntArray:
    c7 = _window(panel.cs("count"), j, -6, 0)
    out: IntArray = np.where(c7 > 0)[0].astype(np.int64)
    return out


def _features(panel: _Panel, sig: _Signals, j: int, rows: IntArray) -> FloatArray:
    sj = j + (panel.first - sig.first).days
    cs = panel.cs("count")
    c1, c3, c7 = (_window(cs, j, -k + 1, 0) for k in (1, 3, 7))
    c14, c28 = _window(cs, j, -13, 0), _window(cs, j, -27, 0)
    p7, p3 = _window(cs, j, -13, -7), _window(cs, j, -5, -3)
    src7 = _window(panel.cs("src"), j, -6, 0)
    sent_n = _window(panel.cs("sent_n"), j, -6, 0)
    cols: list[FloatArray] = [
        c1,
        c3,
        c7,
        c14,
        c28,
        c7 / np.maximum(c28, 1),
        (c3 + 1) / (p3 + 1),
        (c7 + 1) / (p7 + 1),
        (src7 > 0).sum(axis=0).astype(float),
        *src7,
        _window(panel.cs("pct_sum"), j, -6, 0) / np.maximum(c7, 1),
        _rolling_max(panel.pct_max, j, 7),
        _rolling_max(panel.stars, j, 28),
        _window(panel.cs("sent_sum"), j, -6, 0) / np.maximum(sent_n, 1),
        (j - panel.first_seen).astype(float),
        sig.ratio(sig._npm_cs, sj),
        sig.ratio(sig._pypi_cs, sj),
        sig.stars_gain(sj),
        sig.has_package(sj),
    ]
    return np.stack([c[rows] for c in cols], axis=1)


def _trend_top_days(
    conn: psycopg.Connection[Any], first: date, last: date
) -> tuple[dict[int, set[int]], set[int]]:
    """({tech_id: day offsets in the top 10}, {day offsets with a trends run}); offsets from `first`."""
    with conn.cursor(row_factory=tuple_row) as cur:
        cur.execute(
            "SELECT (t.calculated_at AT TIME ZONE 'UTC')::date, ta.tech_id, MAX(t.score) "
            "FROM trends t "
            "JOIN tech_aliases ta ON ta.alias = LOWER(t.name) AND ta.status = 'approved' "
            "WHERE (t.calculated_at AT TIME ZONE 'UTC')::date BETWEEN %s AND %s "
            "AND t.score_version = %s "
            "GROUP BY 1, 2",
            (first, last, CURRENT_SCORE_VERSION),
        )
        per_day: dict[date, list[tuple[float, int]]] = defaultdict(list)
        for d, tech_id, score in cur.fetchall():
            per_day[d].append((score or 0.0, tech_id))
        cur.execute(
            "SELECT DISTINCT (calculated_at AT TIME ZONE 'UTC')::date FROM trends "
            "WHERE (calculated_at AT TIME ZONE 'UTC')::date BETWEEN %s AND %s "
            "AND score_version = %s",
            (first, last, CURRENT_SCORE_VERSION),
        )
        run_days = {(r[0] - first).days for r in cur.fetchall()}
    top: dict[int, set[int]] = defaultdict(set)
    for d, entries in per_day.items():
        for _, tech_id in sorted(entries, reverse=True)[:TOP_N]:
            top[tech_id].add((d - first).days)
    return top, run_days


def _flag_cumsum(days: set[int], n_days: int) -> FloatArray:
    return _cumsum(np.isin(np.arange(n_days), list(days)).astype(float))


class LabelB:
    """Label B lookups over day indexes [0, n_days) counted from `first`.

    Shared by `build_dataset` (training) and the prediction labeler so both use one definition.
    """

    def __init__(
        self, conn: psycopg.Connection[Any], first: date, last: date, horizon: int = 7
    ) -> None:
        self.first = first
        self.horizon = horizon
        n_days = (last - first).days + 1
        top, run_days = _trend_top_days(conn, first, last)
        self._top_cs = {t: _flag_cumsum(days, n_days) for t, days in top.items()}
        self._run_cs = _flag_cumsum(run_days, n_days)

    def known(self, j: int) -> bool:
        h = self.horizon
        future = float(_window(self._run_cs, j, 1, h))
        past = float(_window(self._run_cs, j, -h + 1, 0))
        return future >= MIN_TREND_DAYS and past >= MIN_TREND_DAYS

    def label(self, tech_id: int, j: int) -> int:
        """1/0 for a tech on day index j; -1 when trends coverage is too thin."""
        if not self.known(j):
            return -1
        cs = self._top_cs.get(tech_id)
        if cs is None:
            return 0
        h = self.horizon
        in_future = float(_window(cs, j, 1, h)) > 0
        in_past = float(_window(cs, j, -h + 1, 0)) > 0
        return int(in_future and not in_past)

    def label_on(self, tech_id: int, day: date) -> int:
        return self.label(tech_id, (day - self.first).days)


def features_for_day(
    conn: psycopg.Connection[Any], day: date
) -> tuple[FloatArray, Keys, list[str]]:
    """Features for scoring on `day` (no labels). Returns (X, keys, feature_names)."""
    panel = _load_panel(conn, day - timedelta(days=HISTORY_DAYS - 1), day)
    sig = _load_signals(conn, panel, day)
    j = panel.day_index(day)
    rows = _candidates(panel, j)
    if not len(rows):
        return np.zeros((0, len(FEATURE_NAMES))), [], list(FEATURE_NAMES)
    keys = [(panel.tech_of[int(r)], day) for r in rows]
    return _features(panel, sig, j, rows), keys, list(FEATURE_NAMES)


def build_dataset(
    conn: psycopg.Connection[Any], start: date, end: date, horizon: int = 7
) -> tuple[FloatArray, IntArray, IntArray, Keys, list[str]]:
    """Return (X, y_A, y_B, keys, feature_names) for days start..end-horizon.

    Rows are ordered by (day, tech_id). y_B is -1 where trends coverage is too thin.
    """
    first = start - timedelta(days=HISTORY_DAYS - 1)
    panel = _load_panel(conn, first, end)
    sig = _load_signals(conn, panel, end)
    label_b = LabelB(conn, first, end, horizon)
    cs = panel.cs("count")

    xs: list[FloatArray] = []
    ya: list[int] = []
    yb: list[int] = []
    keys: Keys = []
    d = start
    while d + timedelta(days=horizon) <= end:
        j = panel.day_index(d)
        rows = _candidates(panel, j)
        if len(rows):
            xs.append(_features(panel, sig, j, rows))
            past = _window(cs, j, -horizon + 1, 0)
            fut = _window(cs, j, 1, horizon)
            for r in rows:
                tech_id = panel.tech_of[int(r)]
                ya.append(int(fut[r] >= 2 * past[r] and fut[r] >= 3))
                yb.append(label_b.label(tech_id, j))
                keys.append((tech_id, d))
        d += timedelta(days=1)
    x = np.vstack(xs) if xs else np.zeros((0, len(FEATURE_NAMES)))
    return x, np.array(ya, dtype=np.int64), np.array(yb, dtype=np.int64), keys, list(FEATURE_NAMES)
