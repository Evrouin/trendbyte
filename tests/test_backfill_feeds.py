"""Feed backfill: paging per API, linking, backfilled_from and idempotency (no network)."""

from __future__ import annotations

from datetime import UTC, date, datetime
from typing import Any
from unittest.mock import MagicMock, patch

import psycopg
import pytest

from src.collectors import backfill_feeds as bf

SINCE = date(2026, 3, 1)
UNTIL = date(2026, 3, 31)


@pytest.fixture(autouse=True)
def no_pause(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(bf, "PAUSE_SECONDS", 0)


def devto(i: int, published: str) -> dict[str, Any]:
    return {
        "tag_list": ["python"],
        "title": f"Post {i}",
        "url": f"https://dev.to/p/{i}",
        "positive_reactions_count": 3,
        "published_at": published,
    }


def test_devto_pages_until_empty_and_filters_range() -> None:
    pages = {
        "1": [devto(1, "2026-03-10T12:00:00Z"), devto(2, "2026-02-01T00:00:00Z")],
        "2": [devto(3, "2026-03-20T08:30:00Z")],
        "3": [],
    }
    seen: list[dict[str, str]] = []

    def fake_get(url: str, params: dict[str, str] | None = None) -> Any:
        assert params is not None
        seen.append(params)
        return pages[params["page"]]

    with patch.object(bf, "_get", side_effect=fake_get):
        result = bf.fetch_devto("security", SINCE, UNTIL, max_pages=10)
    assert result.complete
    assert [p["page"] for p in seen] == ["1", "2", "3"]
    assert all(p["tag"] == "security" and p["per_page"] == "100" for p in seen)
    assert [m.url for m in result.mentions] == ["https://dev.to/p/1", "https://dev.to/p/3"]
    assert {m.feed for m in result.mentions} == {"devto:tag:security"}
    assert result.mentions[0].collected_at == datetime(2026, 3, 10, 12, tzinfo=UTC)


def test_devto_page_cap_marks_incomplete() -> None:
    with patch.object(bf, "_get", return_value=[devto(1, "2026-03-10T12:00:00Z")]):
        assert not bf.fetch_devto("web3", SINCE, UNTIL, max_pages=2).complete


def so_item(i: int, created: datetime) -> dict[str, Any]:
    return {
        "tags": ["python"],
        "title": f"Q{i}",
        "link": f"https://stackoverflow.com/q/{i}",
        "score": 1,
        "view_count": 10,
        "creation_date": int(created.timestamp()),
    }


def test_stackoverflow_pages_with_dates_and_has_more() -> None:
    calls: list[dict[str, str]] = []

    def fake_get(url: str, params: dict[str, str] | None = None) -> Any:
        assert params is not None
        calls.append(params)
        n = int(params["page"])
        return {
            "items": [so_item(n, datetime(2026, 3, n, 9, tzinfo=UTC))],
            "has_more": n < 3,
            "quota_remaining": 200,
        }

    with patch.object(bf, "_get", side_effect=fake_get):
        result = bf.fetch_stackoverflow("godot", SINCE, UNTIL, max_pages=10)
    assert result.complete and len(result.mentions) == 3
    assert calls[0]["tagged"] == "godot" and calls[0]["sort"] == "creation"
    assert calls[0]["fromdate"] == str(int(datetime(2026, 3, 1, tzinfo=UTC).timestamp()))
    assert int(calls[0]["todate"]) == int(datetime(2026, 4, 1, tzinfo=UTC).timestamp()) - 1
    assert {m.feed for m in result.mentions} == {"stackoverflow:tag:godot"}


def test_stackoverflow_stops_when_quota_is_nearly_gone() -> None:
    data = {"items": [], "has_more": True, "quota_remaining": 3}
    with patch.object(bf, "_get", return_value=data) as get:
        result = bf.fetch_stackoverflow("godot", SINCE, UNTIL, max_pages=10)
    assert get.call_count == 1 and not result.complete


def lobsters(i: int, created: str) -> dict[str, Any]:
    return {
        "tags": ["python"],
        "title": f"S{i}",
        "short_id_url": f"https://lobste.rs/s/{i}",
        "score": 2,
        "created_at": created,
    }


def test_lobsters_pages_until_older_than_since() -> None:
    pages = {
        1: [lobsters(1, "2026-03-25T10:00:00.000-06:00")],
        2: [
            lobsters(2, "2026-03-05T10:00:00.000-06:00"),
            lobsters(3, "2026-02-20T10:00:00.000-06:00"),
        ],
        3: [lobsters(4, "2026-01-01T00:00:00.000-06:00")],
    }
    urls: list[str] = []

    def fake_get(url: str, params: dict[str, str] | None = None) -> Any:
        urls.append(url)
        return pages[int(url.rsplit("/", 1)[1].split(".")[0])]

    with patch.object(bf, "_get", side_effect=fake_get):
        result = bf.fetch_lobsters("security", SINCE, UNTIL, max_pages=10)
    assert urls == [
        "https://lobste.rs/t/security/page/1.json",
        "https://lobste.rs/t/security/page/2.json",
    ]
    assert result.complete
    assert [m.url for m in result.mentions] == ["https://lobste.rs/s/1", "https://lobste.rs/s/2"]
    assert result.mentions[0].collected_at == datetime(2026, 3, 25, 16, tzinfo=UTC)


def test_hackernews_pages_each_window() -> None:
    calls: list[dict[str, str]] = []

    def fake_get(url: str, params: dict[str, str] | None = None) -> Any:
        assert params is not None
        calls.append(params)
        page = int(params["page"])
        hit = {
            "title": "Python and games",
            "objectID": str(len(calls)),
            "url": f"https://x/{len(calls)}",
            "points": 40,
            "created_at_i": int(datetime(2026, 3, 2, tzinfo=UTC).timestamp()) + page,
        }
        return {"hits": [hit], "nbPages": 2}

    with patch.object(bf, "_get", side_effect=fake_get):
        result = bf.fetch_hackernews("game engine", date(2026, 3, 1), date(2026, 4, 5), 10)
    # 36 days -> two 30-day windows, two pages each
    assert [(c["page"]) for c in calls] == ["0", "1", "0", "1"]
    assert all(c["query"] == "game engine" and c["tags"] == "story" for c in calls)
    assert "points>20" in calls[0]["numericFilters"]
    assert result.complete and len(result.mentions) == 4
    assert {m.feed for m in result.mentions} == {"hackernews:search:game-engine"}


def test_registry_covers_feeds_and_cli_rejects_unknown() -> None:
    names = set(bf.BACKFILLABLE_FEEDS)
    assert "devto:tag:security" in names and "stackoverflow:tag:solidity" in names
    assert "lobsters:tag:games" in names and "hackernews:search:ethereum" in names
    assert not any(n.startswith(("reddit", "mastodon", "github")) for n in names)
    with pytest.raises(ValueError):
        bf.run("postgresql://unused", SINCE, UNTIL, ["reddit:netsec"])


def test_run_saves_links_marks_backfilled_and_is_idempotent(db_url: str) -> None:
    feed = "devto:tag:security"
    result = bf.FeedResult(
        mentions=[
            bf._stamp(m, datetime(2026, 3, d, 12, tzinfo=UTC))
            for d, m in [
                (3, bf.article_to_mention(devto(1, "x"), feed)),
                (4, bf.article_to_mention(devto(2, "x"), feed)),
            ]
            if m
        ]
    )
    registry = {feed: ("devto", MagicMock(return_value=result))}
    with patch.object(bf, "_registry", return_value=registry):
        first = bf.run(db_url, SINCE, UNTIL, [feed])
        second = bf.run(db_url, date(2026, 3, 10), UNTIL, [feed])
    assert first.saved == {feed: 2} and second.saved == {feed: 0}
    assert not first.failed and not second.failed
    with psycopg.connect(db_url) as conn:
        assert conn.execute(
            "SELECT COUNT(*) FROM mentions WHERE feed = %s", (feed,)
        ).fetchone() == (2,)
        assert conn.execute("SELECT COUNT(*) FROM mention_tech").fetchone() == (2,)
        row = conn.execute(
            "SELECT source, backfilled_from FROM feeds WHERE feed = %s", (feed,)
        ).fetchone()
        # the earliest `since` is kept
        assert row == ("devto", SINCE)
        days = conn.execute("SELECT COUNT(*) FROM tech_daily_stats").fetchone()
    # the feed is brand new (started today) and 3 March is < 28 days after `since`: held out
    assert days == (0,)


def test_incomplete_backfill_is_not_marked(db_url: str) -> None:
    feed = "lobsters:tag:games"
    result = bf.FeedResult(mentions=[], complete=False)
    with patch.object(
        bf, "_registry", return_value={feed: ("lobsters", MagicMock(return_value=result))}
    ):
        bf.run(db_url, SINCE, UNTIL, [feed])
    with psycopg.connect(db_url) as conn:
        assert (
            conn.execute("SELECT backfilled_from FROM feeds WHERE feed = %s", (feed,)).fetchone()
            is None
        )


def test_backfilled_days_count_once_covered(db_url: str) -> None:
    feed = "devto:tag:gamedev"
    published = datetime(2026, 4, 5, 12, tzinfo=UTC)  # 35 days after `since`
    mention = bf.article_to_mention(devto(1, "x"), feed)
    assert mention is not None
    result = bf.FeedResult(mentions=[bf._stamp(mention, published)])
    with patch.object(
        bf, "_registry", return_value={feed: ("devto", MagicMock(return_value=result))}
    ):
        bf.run(db_url, SINCE, date(2026, 4, 30), [feed])
    with psycopg.connect(db_url) as conn:
        rows = conn.execute("SELECT day, mentions FROM tech_daily_stats").fetchall()
    assert rows == [(date(2026, 4, 5), 1)]


def test_main_parses_arguments(db_url: str) -> None:
    with (
        patch.object(bf, "run", return_value=bf.BackfillReport(saved={"devto:tag:web3": 4})) as run,
        patch("src.infra.config.Config.from_env", return_value=MagicMock(database_url="u")),
    ):
        bf.main(["--since", "2026-03-01", "--feeds", "devto:tag:web3", "--no-stats"])
    run.assert_called_once()
    args, kwargs = run.call_args
    assert args[1] == date(2026, 3, 1) and args[3] == ["devto:tag:web3"]
    assert kwargs == {"rebuild_stats": False}


def test_failing_feed_is_skipped_and_others_still_run(db_url: str) -> None:
    bad, good = "devto:tag:security", "lobsters:tag:games"
    mention = bf.story_to_mention(
        {
            "title": "Godot 4.4 released",
            "url": "https://x/1",
            "score": 50,
            "created_at": "2026-03-05T12:00:00+00:00",
            "tags": ["games"],
        },
        good,
    )
    assert mention is not None
    ok = bf.FeedResult(mentions=[bf._stamp(mention, datetime(2026, 3, 5, 12, tzinfo=UTC))])
    registry = {
        bad: ("devto", MagicMock(side_effect=bf.RateLimitError("rate limited: dev.to"))),
        good: ("lobsters", MagicMock(return_value=ok)),
    }
    with patch.object(bf, "_registry", return_value=registry):
        report = bf.run(db_url, SINCE, UNTIL, [bad, good])
    assert report.saved == {good: 1}
    assert report.failed == {bad: "RateLimitError: rate limited: dev.to"}
    with psycopg.connect(db_url) as conn:
        marked = conn.execute("SELECT feed FROM feeds WHERE backfilled_from IS NOT NULL").fetchall()
    assert marked == [(good,)]  # the failed feed keeps warming up


def test_main_exits_nonzero_when_a_feed_failed(capsys: pytest.CaptureFixture[str]) -> None:
    report = bf.BackfillReport(saved={"lobsters:tag:games": 1}, failed={"devto:tag:web3": "boom"})
    with (
        patch.object(bf, "run", return_value=report),
        patch("src.infra.config.Config.from_env", return_value=MagicMock(database_url="u")),
        pytest.raises(SystemExit) as exit_info,
    ):
        bf.main(["--since", "2026-03-01"])
    assert exit_info.value.code == 1
    assert "devto:tag:web3: FAILED (boom)" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("header", "expected"), [(None, 0.0), ("7", 7.0), ("999", bf.MAX_RETRY_AFTER), ("soon", 0.0)]
)
def test_retry_after_is_parsed_and_capped(header: str | None, expected: float) -> None:
    response = MagicMock(headers={} if header is None else {"Retry-After": header})
    assert bf._retry_after(response) == expected


def test_get_waits_for_retry_after_then_succeeds(monkeypatch: pytest.MonkeyPatch) -> None:
    sleeps: list[float] = []
    monkeypatch.setattr(bf.time, "sleep", sleeps.append)
    monkeypatch.setattr("src.utils.time.sleep", sleeps.append)
    limited = MagicMock(status_code=429, headers={"Retry-After": "3"})
    ok = MagicMock(status_code=200, headers={})
    ok.json.return_value = [1]
    with patch.object(bf.requests, "get", side_effect=[limited, ok]):
        assert bf._get("https://dev.to/api/articles") == [1]
    assert sleeps[:2] == [3.0, 1.0]  # Retry-After, then the first backoff step
