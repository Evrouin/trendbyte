"""Adoption signals per tech (`tech_signals_daily`), mapped through `tech_packages`.

- npm:    daily downloads from api.npmjs.org (history up to ~18 months, so it can be backfilled).
- pypi:   daily downloads without mirrors from pypistats.org (~180 days of history).
- github: cumulative stargazers, a snapshot of today only (GitHub has no free history).

No credentials are required. `GITHUB_TOKEN`, when set, raises the GitHub rate limit.
A package that fails is logged and skipped. If every request of an ecosystem fails the
run raises `SignalsError`, so the daily job surfaces a broken source.
"""

from __future__ import annotations

import argparse
import os
import time
from collections import defaultdict
from collections.abc import Iterator
from datetime import UTC, date, datetime, timedelta
from typing import Any
from urllib.parse import quote

import psycopg
import requests  # type: ignore[import-untyped]
from psycopg.rows import tuple_row

from src.infra.logger import Logger
from src.utils import CollectorError, RateLimitError, retry

logger = Logger.get(__name__)

ECOSYSTEMS = ("npm", "pypi", "github")
USER_AGENT = "trendbyte/1.0 (+https://github.com/trendbyte)"
TIMEOUT = 20
NPM_URL = "https://api.npmjs.org/downloads/range/{start}:{end}/{package}"
NPM_MAX_DAYS = 365  # one request spans at most 18 months; stay well inside
NPM_BULK_SIZE = 64  # the bulk endpoint takes up to 128 unscoped names
PYPI_URL = "https://pypistats.org/api/packages/{package}/overall"
GITHUB_URL = "https://api.github.com/repos/{repo}"
PYPI_DELAY_SECONDS = 1.0
GITHUB_DELAY_SECONDS = 0.1
REFRESH_DAYS = 7  # a daily run rewrites this many trailing days so late corrections land


class SignalsError(CollectorError):
    """Every request of an ecosystem failed."""


class PackageNotFoundError(CollectorError):
    """The package or repository does not exist (not retried)."""


Series = dict[date, int]


@retry(max_attempts=3, backoff=3.0)
def _get_json(url: str, params: dict[str, str] | None = None, token: str | None = None) -> Any:
    headers = {"User-Agent": USER_AGENT, "Accept": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    resp = requests.get(url, params=params, headers=headers, timeout=TIMEOUT)
    if resp.status_code == 404:
        raise PackageNotFoundError(url)
    if resp.status_code == 429 or (
        resp.status_code == 403 and resp.headers.get("X-RateLimit-Remaining") == "0"
    ):
        raise RateLimitError(f"rate limited: {url}")
    resp.raise_for_status()
    return resp.json()


def _npm_name(package: str) -> str:
    """`@scope/name` -> `@scope%2Fname` (the registry form); plain names are quoted as-is."""
    return quote(package, safe="@")


def _npm_series(payload: Any) -> Series:
    out: Series = {}
    for item in (payload or {}).get("downloads", []):
        out[date.fromisoformat(item["day"])] = max(0, int(item["downloads"]))
    return out


def _chunks(start: date, end: date, days: int) -> Iterator[tuple[date, date]]:
    d = start
    while d <= end:
        e = min(d + timedelta(days=days - 1), end)
        yield d, e
        d = e + timedelta(days=1)


def fetch_npm(packages: list[str], start: date, end: date) -> dict[str, Series | None]:
    """Daily downloads per package for [start, end]. None marks a package that failed.

    Unscoped names go through the bulk endpoint in groups; scoped names (`@a/b`) cannot be
    batched and are requested one by one. Long ranges are split into <= 365-day requests.
    """
    result: dict[str, Series | None] = {p: {} for p in packages}
    failed: set[str] = set()

    def merge(pkg: str, series: Series) -> None:
        cur = result[pkg]
        if cur is not None:
            cur.update(series)

    unscoped = [p for p in packages if not p.startswith("@")]
    scoped = [p for p in packages if p.startswith("@")]
    groups = [unscoped[i : i + NPM_BULK_SIZE] for i in range(0, len(unscoped), NPM_BULK_SIZE)]
    groups += [[p] for p in scoped]
    for lo, hi in _chunks(start, end, NPM_MAX_DAYS):
        for group in groups:
            names = ",".join(_npm_name(p) for p in group)
            try:
                payload = _get_json(NPM_URL.format(start=lo, end=hi, package=names))
            except (CollectorError, requests.RequestException, ValueError) as e:
                logger.warning("npm request failed for %s: %s", group[:3], e)
                failed.update(group)
                continue
            if len(group) == 1:
                merge(group[0], _npm_series(payload))
                continue
            for pkg in group:
                if (payload or {}).get(pkg) is None:
                    logger.warning("npm has no data for %s", pkg)
                    failed.add(pkg)
                else:
                    merge(pkg, _npm_series(payload[pkg]))
    for pkg in failed:
        result[pkg] = None
    return result


def fetch_pypi(package: str) -> Series:
    """Daily downloads (mirrors excluded) for the ~180 days pypistats keeps."""
    payload = _get_json(PYPI_URL.format(package=quote(package, safe="")), {"mirrors": "false"})
    out: Series = {}
    for item in payload.get("data", []):
        if item.get("category") == "with_mirrors":
            continue
        out[date.fromisoformat(item["date"])] = max(0, int(item["downloads"]))
    return out


def fetch_github_stars(repo: str, token: str | None = None) -> int:
    payload = _get_json(GITHUB_URL.format(repo=quote(repo, safe="/")), token=token)
    return max(0, int(payload["stargazers_count"]))


def _packages(conn: psycopg.Connection[Any], ecosystem: str) -> dict[int, str]:
    with conn.cursor(row_factory=tuple_row) as cur:
        cur.execute(
            "SELECT tech_id, package FROM tech_packages WHERE ecosystem = %s ORDER BY tech_id",
            (ecosystem,),
        )
        return {int(t): str(p) for t, p in cur.fetchall()}


def _upsert(
    conn: psycopg.Connection[Any], ecosystem: str, rows: list[tuple[int, date, int]]
) -> None:
    if not rows:
        return
    with conn.cursor() as cur:
        cur.executemany(
            "INSERT INTO tech_signals_daily (tech_id, day, ecosystem, value) "
            "VALUES (%s, %s, %s, %s) "
            "ON CONFLICT (tech_id, day, ecosystem) DO UPDATE SET value = EXCLUDED.value",
            [(t, d, ecosystem, v) for t, d, v in rows],
        )


def _ensure_some_succeeded(ecosystem: str, ok: int, total: int) -> None:
    if total and ok == 0:
        raise SignalsError(f"{ecosystem}: all {total} requests failed")


def _collect_npm(conn: psycopg.Connection[Any], start: date, end: date) -> int:
    pkgs = _packages(conn, "npm")
    if not pkgs:
        return 0
    by_pkg = fetch_npm(list(pkgs.values()), start, end)
    rows: list[tuple[int, date, int]] = []
    ok = 0
    for tech_id, pkg in pkgs.items():
        series = by_pkg.get(pkg)
        if series is None:
            continue
        ok += 1
        rows += [(tech_id, d, v) for d, v in series.items() if start <= d <= end]
    _ensure_some_succeeded("npm", ok, len(pkgs))
    _upsert(conn, "npm", rows)
    return len(rows)


def _collect_pypi(
    conn: psycopg.Connection[Any], start: date, end: date, delay: float = PYPI_DELAY_SECONDS
) -> int:
    pkgs = _packages(conn, "pypi")
    rows: list[tuple[int, date, int]] = []
    ok = 0
    for n, (tech_id, pkg) in enumerate(pkgs.items()):
        if n:
            time.sleep(delay)
        try:
            series = fetch_pypi(pkg)
        except (CollectorError, requests.RequestException, ValueError, KeyError) as e:
            logger.warning("pypi request failed for %s: %s", pkg, e)
            continue
        ok += 1
        rows += [(tech_id, d, v) for d, v in series.items() if start <= d <= end]
    _ensure_some_succeeded("pypi", ok, len(pkgs))
    _upsert(conn, "pypi", rows)
    return len(rows)


def _collect_github(
    conn: psycopg.Connection[Any], day: date, delay: float = GITHUB_DELAY_SECONDS
) -> int:
    token = os.environ.get("GITHUB_TOKEN") or None
    pkgs = _packages(conn, "github")
    rows: list[tuple[int, date, int]] = []
    ok = 0
    for n, (tech_id, repo) in enumerate(pkgs.items()):
        if n:
            time.sleep(delay)
        try:
            stars = fetch_github_stars(repo, token)
        except (CollectorError, requests.RequestException, ValueError, KeyError) as e:
            logger.warning("github request failed for %s: %s", repo, e)
            continue
        ok += 1
        rows.append((tech_id, day, stars))
    _ensure_some_succeeded("github", ok, len(pkgs))
    _upsert(conn, "github", rows)
    return len(rows)


def collect_signals(conn: psycopg.Connection[Any], day: date) -> dict[str, int]:
    """Upsert the latest signals as of `day`. Commits only when it raises (to keep partial work). Returns rows written per ecosystem.

    npm and PyPI rewrite the trailing REFRESH_DAYS days (the newest day is often partial).
    GitHub stores today's stargazer snapshot. Every ecosystem runs even if one raises;
    the first `SignalsError` is re-raised at the end.
    """
    start = day - timedelta(days=REFRESH_DAYS - 1)
    written: dict[str, int] = {}
    errors: list[SignalsError] = []
    steps = {
        "npm": lambda: _collect_npm(conn, start, day),
        "pypi": lambda: _collect_pypi(conn, start, day),
        "github": lambda: _collect_github(conn, day),
    }
    for eco, step in steps.items():
        try:
            written[eco] = step()
        except SignalsError as e:
            logger.error("Signals failed: %s", e)
            errors.append(e)
            written[eco] = 0
    logger.info("Signals %s: %s", day, written)
    if errors:
        conn.commit()  # keep the ecosystems that worked before surfacing the failure
        raise errors[0]
    return written


def backfill_signals(conn: psycopg.Connection[Any], start: date, end: date) -> dict[str, int]:
    """Load npm and PyPI history for [start, end]. GitHub has none. Commits only when it raises."""
    written: dict[str, int] = {}
    errors: list[SignalsError] = []
    for eco, step in {
        "npm": lambda: _collect_npm(conn, start, end),
        "pypi": lambda: _collect_pypi(conn, start, end),
    }.items():
        try:
            written[eco] = step()
        except SignalsError as e:
            logger.error("Signals backfill failed: %s", e)
            errors.append(e)
            written[eco] = 0
    logger.info("Backfilled signals %s..%s: %s", start, end, written)
    if errors:
        conn.commit()
        raise errors[0]
    return written


def main() -> None:
    from src.infra.config import Config

    parser = argparse.ArgumentParser(description="Collect adoption signals")
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--day", type=date.fromisoformat)
    group.add_argument("--backfill", type=date.fromisoformat, metavar="START")
    parser.add_argument("--end", type=date.fromisoformat, default=None)
    args = parser.parse_args()
    today = datetime.now(UTC).date()
    with psycopg.connect(Config.from_env().database_url) as conn:
        counts: dict[str, int] = defaultdict(int)
        if args.day:
            counts.update(collect_signals(conn, args.day))
        else:
            counts.update(backfill_signals(conn, args.backfill, args.end or today))
    print(dict(counts))


if __name__ == "__main__":
    main()
