"""Tests for the adoption signal collectors (no network: requests.get is mocked)."""

from __future__ import annotations

import json
from collections.abc import Callable, Iterator
from datetime import date, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import unquote

import psycopg
import pytest
import requests

import src.features.signals as sg

FIX = Path(__file__).parent / "fixtures" / "signals"
DAY = date(2026, 6, 3)


def fixture(name: str) -> Any:
    return json.loads((FIX / name).read_text())


class Resp:
    def __init__(
        self, payload: Any = None, status: int = 200, headers: dict[str, str] | None = None
    ):
        self.payload, self.status_code, self.headers = payload, status, headers or {}

    def json(self) -> Any:
        return self.payload

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise requests.HTTPError(f"{self.status_code}")


class Net:
    """Routes mocked requests.get calls by URL; records them."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.handler: Callable[[str], Resp] = lambda url: Resp(status=500)

    def get(self, url: str, **kwargs: Any) -> Resp:
        self.calls.append((url, kwargs))
        return self.handler(url)


@pytest.fixture(autouse=True)
def net(monkeypatch: pytest.MonkeyPatch) -> Net:
    n = Net()
    monkeypatch.setattr(sg.requests, "get", n.get)
    monkeypatch.setattr(sg.time, "sleep", lambda _s: None)
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    return n


@pytest.fixture
def conn(db_url: str) -> Iterator[psycopg.Connection]:
    with psycopg.connect(db_url) as c:
        yield c


def route(net: Net) -> None:
    """Happy-path handler for every ecosystem, keyed on the URL."""

    def handler(url: str) -> Resp:
        if "api.npmjs.org" in url:
            names = unquote(url.rsplit("/", 1)[1]) if "%2F" in url else url.rsplit("/", 1)[1]
            if names.startswith("@"):
                return Resp(fixture("npm_range_single.json"))
            bulk = fixture("npm_range_bulk.json")
            wanted = names.split(",")
            if len(wanted) == 1:
                return Resp(
                    {"downloads": bulk[wanted[0]]["downloads"]} if bulk.get(wanted[0]) else None,
                    200 if bulk.get(wanted[0]) else 404,
                )
            return Resp({k: bulk.get(k) for k in wanted})
        if "pypistats.org" in url:
            return Resp(fixture("pypistats_overall.json"))
        return Resp(fixture("github_repo.json"))

    net.handler = handler


def stored(conn: psycopg.Connection, eco: str, tech: str) -> dict[date, int]:
    rows = conn.execute(
        "SELECT s.day, s.value FROM tech_signals_daily s JOIN tech_names t ON t.id = s.tech_id "
        "WHERE s.ecosystem = %s AND t.canonical_name = %s",
        (eco, tech),
    ).fetchall()
    return dict(rows)


def only_packages(conn: psycopg.Connection, keep: set[tuple[str, str]]) -> None:
    conn.execute(
        "DELETE FROM tech_packages p USING tech_names t WHERE t.id = p.tech_id "
        "AND (t.canonical_name || '|' || p.ecosystem) <> ALL(%s)",
        ([f"{n}|{e}" for n, e in keep],),
    )


def test_fetch_npm_bulk_scoped_and_missing(net: Net) -> None:
    route(net)
    out = sg.fetch_npm(["react", "vue", "svelte", "@angular/core"], date(2026, 6, 1), DAY)
    assert out["react"] == {
        date(2026, 6, 1): 1336801,
        date(2026, 6, 2): 3288088,
        date(2026, 6, 3): 3381680,
    }
    assert out["svelte"] is None  # null in the bulk answer
    assert out["@angular/core"] is not None and len(out["@angular/core"]) == 3
    urls = [u for u, _ in net.calls]
    assert len(urls) == 2  # one bulk call for the unscoped names, one for the scoped name
    assert any(u.endswith("/react,vue,svelte") for u in urls)
    assert any(u.endswith("/@angular%2Fcore") for u in urls)  # @scope/name is encoded
    assert all(kw["timeout"] == sg.TIMEOUT for _, kw in net.calls)
    assert all("trendbyte" in kw["headers"]["User-Agent"] for _, kw in net.calls)


def test_fetch_npm_splits_long_ranges(net: Net) -> None:
    net.handler = lambda url: Resp({"downloads": []})
    sg.fetch_npm(["vue"], date(2024, 1, 1), date(2025, 12, 31))  # 731 days
    ranges = [u.split("/range/")[1].split("/")[0] for u, _ in net.calls]
    assert ranges == ["2024-01-01:2024-12-30", "2024-12-31:2025-12-30", "2025-12-31:2025-12-31"]


def test_fetch_npm_failed_package_is_none_and_not_retried_on_404(net: Net) -> None:
    net.handler = lambda url: Resp(status=404)
    assert sg.fetch_npm(["nope"], DAY, DAY) == {"nope": None}
    assert len(net.calls) == 1


def test_fetch_pypi_skips_mirror_rows(net: Net) -> None:
    route(net)
    out = sg.fetch_pypi("fastapi")
    assert out == {
        date(2026, 6, 1): 18257808,
        date(2026, 6, 2): 18439267,
        date(2026, 6, 3): 17675196,
    }
    assert net.calls[0][0].endswith("/fastapi/overall")
    assert net.calls[0][1]["params"] == {"mirrors": "false"}


def test_github_token_is_sent_only_when_set(net: Net, monkeypatch: pytest.MonkeyPatch) -> None:
    route(net)
    assert sg.fetch_github_stars("oven-sh/bun") == 80123
    assert "Authorization" not in net.calls[0][1]["headers"]
    assert sg.fetch_github_stars("oven-sh/bun", "tok") == 80123
    assert net.calls[1][1]["headers"]["Authorization"] == "Bearer tok"
    assert net.calls[1][0].endswith("/repos/oven-sh/bun")


def test_rate_limit_is_retried_then_succeeds(net: Net) -> None:
    answers = iter([Resp(status=429), Resp(fixture("github_repo.json"))])
    net.handler = lambda url: next(answers)
    assert sg.fetch_github_stars("oven-sh/bun") == 80123
    assert len(net.calls) == 2


def test_github_403_with_empty_quota_is_a_rate_limit(net: Net) -> None:
    answers = iter(
        [
            Resp(status=403, headers={"X-RateLimit-Remaining": "0"}),
            Resp(fixture("github_repo.json")),
        ]
    )
    net.handler = lambda url: next(answers)
    assert sg.fetch_github_stars("oven-sh/bun") == 80123


def test_collect_signals_upserts_and_is_idempotent(conn: psycopg.Connection, net: Net) -> None:
    route(net)
    only_packages(conn, {("React", "npm"), ("FastAPI", "pypi"), ("Bun", "github")})
    written = sg.collect_signals(conn, DAY)
    assert written == {"npm": 3, "pypi": 3, "github": 1}
    assert stored(conn, "npm", "React")[date(2026, 6, 2)] == 3288088
    assert stored(conn, "pypi", "FastAPI")[date(2026, 6, 3)] == 17675196
    assert stored(conn, "github", "Bun") == {DAY: 80123}
    sg.collect_signals(conn, DAY)
    assert len(stored(conn, "npm", "React")) == 3 and len(stored(conn, "github", "Bun")) == 1


def test_collect_window_only_writes_recent_days(conn: psycopg.Connection, net: Net) -> None:
    route(net)
    only_packages(conn, {("FastAPI", "pypi")})
    sg.collect_signals(conn, DAY + timedelta(days=30))  # fixture days are all older than the window
    assert stored(conn, "pypi", "FastAPI") == {}


def test_one_bad_package_is_skipped(conn: psycopg.Connection, net: Net) -> None:
    route(net)
    only_packages(
        conn, {("FastAPI", "pypi"), ("Django", "pypi"), ("Bun", "github"), ("Deno", "github")}
    )

    def handler(url: str) -> Resp:
        if "/django/" in url or "denoland" in url:
            return Resp(status=404)
        return Resp(fixture("pypistats_overall.json" if "pypistats" in url else "github_repo.json"))

    net.handler = handler
    written = sg.collect_signals(conn, DAY)
    assert written["pypi"] == 3 and written["github"] == 1
    assert stored(conn, "pypi", "Django") == {} and stored(conn, "github", "Deno") == {}


def test_all_requests_of_an_ecosystem_failing_raises_but_keeps_the_rest(
    db_url: str, conn: psycopg.Connection, net: Net
) -> None:
    route(net)
    only_packages(
        conn, {("React", "npm"), ("FastAPI", "pypi"), ("Django", "pypi"), ("Bun", "github")}
    )
    ok = net.handler
    net.handler = lambda url: Resp(status=503) if "pypistats" in url else ok(url)
    with pytest.raises(sg.SignalsError, match="pypi"):
        sg.collect_signals(conn, DAY)
    with psycopg.connect(db_url) as other:  # a separate session sees only committed rows
        assert stored(other, "npm", "React") != {}  # committed despite the raise
        assert stored(other, "github", "Bun") != {}


def test_backfill_loads_history_for_npm_and_pypi_only(conn: psycopg.Connection, net: Net) -> None:
    route(net)
    only_packages(conn, {("Vue", "npm"), ("FastAPI", "pypi"), ("Bun", "github")})
    written = sg.backfill_signals(conn, date(2026, 6, 1), DAY)
    assert written == {"npm": 3, "pypi": 3}
    assert stored(conn, "github", "Bun") == {}
    assert len(stored(conn, "npm", "Vue")) == 3


def test_backfill_raises_when_npm_fully_fails(conn: psycopg.Connection, net: Net) -> None:
    only_packages(conn, {("Vue", "npm")})
    net.handler = lambda url: Resp(status=404)
    with pytest.raises(sg.SignalsError, match="npm"):
        sg.backfill_signals(conn, date(2026, 6, 1), DAY)


def test_pipeline_step_propagates_signal_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    import contextlib

    import src.pipeline.main as pipeline_main

    class DB:
        @contextlib.contextmanager
        def connection(self) -> Iterator[object]:
            yield object()

    def boom(conn: object, day: date) -> None:
        raise sg.SignalsError("npm: all 3 requests failed")

    monkeypatch.setattr(sg, "collect_signals", boom)
    with pytest.raises(sg.SignalsError):
        pipeline_main._collect_signals(DB())  # type: ignore[arg-type]
