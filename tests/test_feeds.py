"""Feed provenance: collectors tag mentions, the gateway registers feeds, the migration backfills."""

from __future__ import annotations

import shutil
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import MagicMock, patch

import psycopg
import pytest
from prawcore.exceptions import ResponseException

from src.collectors import (
    devto_collector as dv,
    github_collector as gh,
    lobsters_collector as lb,
    mastodon_collector as md,
    reddit_collector as rd,
    stackoverflow_collector as so,
)
from src.collectors.github_trending_collector import GithubTrendingCollector
from src.collectors.hn_collector import HNCollector
from src.gateway import DatabaseGateway
from src.infra.migrate import MIGRATIONS_DIR, run_migrations
from src.models import Mention


def resp(payload: object, status: int = 200) -> MagicMock:
    return MagicMock(status_code=status, json=lambda: payload)


def feeds_of(mentions: list[Mention]) -> Counter[str | None]:
    return Counter(m.feed for m in mentions)


# --- collectors ---------------------------------------------------------------------------


def devto_article(i: int) -> dict:
    return {
        "tag_list": ["python"],
        "title": f"Article {i}",
        "url": f"https://dev.to/a/{i}",
        "positive_reactions_count": i,
    }


def test_devto_general_and_tag_feeds() -> None:
    def fake_get(url: str, params: dict, **kw: object) -> MagicMock:
        n = 30 if "tag" not in params else 40  # a feed that ignores per_page stays bounded
        return resp([devto_article(i) for i in range(n)])

    with patch.object(dv.requests, "get", side_effect=fake_get) as get:
        general = dv.DevtoCollector().collect()
        tagged = dv.DevtoTagsCollector().collect()
    assert feeds_of(general) == {"devto:top": 30}
    assert feeds_of(tagged) == {f"devto:tag:{t}": 15 for t in ("security", "gamedev", "web3")}
    tag_calls = [c.kwargs["params"] for c in get.call_args_list[1:]]
    assert [p["tag"] for p in tag_calls] == ["security", "gamedev", "web3"]
    assert all(p["top"] == "7" for p in tag_calls)


def test_devto_failing_tag_is_skipped() -> None:
    results = iter([resp([], 500), resp([devto_article(1)]), resp([], 429)])
    with patch.object(dv.requests, "get", side_effect=lambda *a, **k: next(results)):
        mentions = dv.DevtoTagsCollector().collect()
    assert feeds_of(mentions) == {"devto:tag:gamedev": 1}


def so_item(i: int) -> dict:
    return {
        "tags": ["python"],
        "title": f"Q{i}",
        "link": f"https://stackoverflow.com/q/{i}",
        "score": 1,
        "view_count": 100,
    }


def test_stackoverflow_tag_feeds_one_request_per_tag() -> None:
    with patch.object(
        so.requests, "get", return_value=resp({"items": [so_item(i) for i in range(30)]})
    ) as get:
        mentions = so.StackOverflowTagsCollector().collect()
        general = so.StackOverflowCollector().collect()
    assert get.call_count == len(so.TAGS) + 1
    tagged_calls = [c.kwargs["params"] for c in get.call_args_list[: len(so.TAGS)]]
    assert (
        [p["tagged"] for p in tagged_calls]
        == so.TAGS
        == [
            "security",
            "oauth-2.0",
            "unity-game-engine",
            "godot",
            "unreal-engine4",
            "solidity",
            "ethereum",
        ]
    )
    assert all(int(p["pagesize"]) <= 15 for p in tagged_calls)
    assert feeds_of(mentions) == {f"stackoverflow:tag:{t}": 15 for t in so.TAGS}
    assert feeds_of(general) == {"stackoverflow:hot": 30}


def test_stackoverflow_tags_stop_on_backoff() -> None:
    with patch.object(
        so.requests, "get", return_value=resp({"items": [so_item(1)], "backoff": 10})
    ) as get:
        mentions = so.StackOverflowTagsCollector().collect()
    assert get.call_count == 1
    assert feeds_of(mentions) == {"stackoverflow:tag:security": 1}


def lobsters_story(i: int) -> dict:
    return {
        "tags": ["python"],
        "title": f"S{i}",
        "short_id_url": f"https://lobste.rs/s/{i}",
        "score": 3,
    }


def test_lobsters_tag_feeds() -> None:
    urls: list[str] = []

    def fake_get(url: str, **kw: object) -> MagicMock:
        urls.append(url)
        return resp([lobsters_story(i) for i in range(25)])

    with patch.object(lb.requests, "get", side_effect=fake_get):
        general = lb.LobstersCollector().collect()
        tagged = lb.LobstersTagsCollector().collect()
    assert feeds_of(general) == {"lobsters:hottest": 25}
    assert urls[1:] == ["https://lobste.rs/t/security.json", "https://lobste.rs/t/games.json"]
    assert feeds_of(tagged) == {"lobsters:tag:security": 15, "lobsters:tag:games": 15}


def status(i: int) -> dict:
    return {
        "content": f"<p>Loving Python {i}</p>",
        "url": f"https://x/{i}",
        "tags": [],
        "favourites_count": 1,
    }


def test_mastodon_instance_and_hashtag_feeds() -> None:
    urls: list[str] = []

    def fake_get(url: str, **kw: object) -> MagicMock:
        urls.append(url)
        return resp([status(i) for i in range(40)])

    with patch.object(md.requests, "get", side_effect=fake_get):
        general = md.MastodonCollector().collect()
        tagged = md.MastodonTagsCollector().collect()
    assert len(general) == 30
    assert set(feeds_of(general)) <= {
        "mastodon:mastodon.social",
        "mastodon:fosstodon.org",
        "mastodon:hachyderm.io",
    }
    assert "https://mastodon.social/api/v1/timelines/tag/infosec" in urls
    assert feeds_of(tagged) == {"mastodon:tag:infosec": 15, "mastodon:tag:gamedev": 15}


def test_mastodon_tag_error_is_skipped() -> None:
    with patch.object(md.requests, "get", side_effect=RuntimeError("down")):
        assert md.MastodonTagsCollector().collect() == []


def fake_repo(i: int) -> MagicMock:
    return MagicMock(
        language="Python",
        html_url=f"https://github.com/o/r{i}",
        description="d",
        stargazers_count=100 + i,
        forks_count=1,
    )


def test_github_topic_feeds() -> None:
    queries: list[str] = []
    collector = gh.GitHubTopicsCollector.__new__(gh.GitHubTopicsCollector)
    client = MagicMock()

    def search(query: str, **kw: object) -> list[MagicMock]:
        queries.append(query)
        return [fake_repo(i) for i in range(40)]

    client.search_repositories.side_effect = search
    collector._client = client
    mentions = collector.collect()
    assert feeds_of(mentions) == {
        "github:topic:security": 15,
        "github:topic:game-engine": 15,
        "github:topic:blockchain": 15,
    }
    assert all("stars:>50" in q and "created:>" in q for q in queries)
    assert [q.split()[-1] for q in queries] == [
        "topic:security",
        "topic:game-engine",
        "topic:blockchain",
    ]


def test_github_general_feed_name() -> None:
    collector = gh.GitHubCollector.__new__(gh.GitHubCollector)
    collector._client = MagicMock()
    collector._client.search_repositories.return_value = [fake_repo(i) for i in range(5)]
    assert feeds_of(collector.collect()) == {"github:new": 5}


def test_github_topics_stop_on_rate_limit() -> None:
    from github import GithubException

    collector = gh.GitHubTopicsCollector.__new__(gh.GitHubTopicsCollector)
    collector._client = MagicMock()
    collector._client.search_repositories.side_effect = GithubException(403, {}, {})
    assert collector.collect() == []
    assert collector._client.search_repositories.call_count == 1


class FakePost:
    def __init__(self, i: int) -> None:
        self.title = f"Python tooling {i}"
        self.url = f"https://r/{i}"
        self.score = 10


def test_reddit_general_and_targeted_feeds() -> None:
    seen: list[tuple[str, int]] = []
    with patch.object(rd.praw, "Reddit") as reddit_cls:

        def subreddit(name: str) -> MagicMock:
            sub = MagicMock()

            def top(time_filter: str, limit: int) -> list[FakePost]:
                seen.append((name, limit))
                return [FakePost(i) for i in range(limit)]

            sub.top.side_effect = top
            return sub

        reddit_cls.return_value.subreddit.side_effect = subreddit
        general = rd.RedditCollector("i", "s", "ua").collect()
        targeted = rd.RedditTargetedCollector("i", "s", "ua").collect()
    assert set(feeds_of(general)) == {
        "reddit:programming",
        "reddit:webdev",
        "reddit:machinelearning",
        "reddit:localllama",
        "reddit:database",
        "reddit:devops",
    }
    assert feeds_of(targeted) == {
        f"reddit:{s}": 10
        for s in ("netsec", "cybersecurity", "gamedev", "godot", "unity3d", "ethdev")
    }
    assert all(limit == 10 for _, limit in seen)


def test_reddit_targeted_skips_missing_subreddit_but_general_raises() -> None:
    err = ResponseException(MagicMock(status_code=404))
    with patch.object(rd.praw, "Reddit") as reddit_cls:
        sub = reddit_cls.return_value.subreddit.return_value
        sub.top.side_effect = err
        assert rd.RedditTargetedCollector("i", "s", "ua").collect() == []
        with patch("src.utils.time.sleep"), pytest.raises(ResponseException):
            rd.RedditCollector("i", "s", "ua").collect()


def test_hn_and_trending_feed_names() -> None:
    hit = {"title": "Python is fast", "objectID": "1", "points": 99, "url": "https://x"}
    with patch("src.collectors.hn_collector.requests.get", return_value=resp({"hits": [hit]})):
        assert feeds_of(HNCollector().collect()) == {"hackernews:front": 1}
    html = (
        '<article class="Box-row"><h2><a href="/o/r">o / r</a></h2>'
        '<span itemprop="programmingLanguage">Python</span></article>'
    )
    with patch(
        "src.collectors.github_trending_collector.requests.get",
        return_value=MagicMock(status_code=200, text=html),
    ):
        assert feeds_of(GithubTrendingCollector().collect()) == {"github_trending:daily": 1}


# --- gateway and migration -----------------------------------------------------------------


def test_save_registers_feeds_and_stores_feed(db_url: str) -> None:
    db = DatabaseGateway(db_url)
    ms = [
        Mention("reddit", "Python", "u1", "d", feed="reddit:netsec"),
        Mention("reddit", "Python", "u2", "d", feed="reddit:netsec"),
        Mention("arxiv", "Python", "u3", "d"),
        Mention("newsrc", "Python", "u4", "d"),
    ]
    assert db.save_mentions(ms) == 4
    with psycopg.connect(db_url) as conn:
        stored = dict(conn.execute("SELECT url, feed FROM mentions").fetchall())
        feeds = {
            r[0]: (r[1], r[2])
            for r in conn.execute("SELECT feed, source, started_at FROM feeds").fetchall()
        }
    assert stored == {
        "u1": "reddit:netsec",
        "u2": "reddit:netsec",
        "u3": "arxiv:default",
        "u4": "newsrc:default",
    }
    assert feeds["reddit:netsec"][0] == "reddit"
    started = (
        conn.execute("SELECT started_at FROM feeds WHERE feed = 'reddit:netsec'") if False else None
    )
    assert started is None
    # the default feed is a baseline: it starts at the epoch and never warms up
    with psycopg.connect(db_url) as conn:
        row = conn.execute(
            "SELECT started_at FROM feeds WHERE feed IN ('newsrc:default', 'reddit:netsec') "
            "ORDER BY feed"
        ).fetchall()
    assert row[0][0] == datetime(1970, 1, 1, tzinfo=UTC)
    assert (datetime.now(UTC) - row[1][0]).total_seconds() < 120
    # saving again does not move started_at
    db.save_mentions([Mention("reddit", "Go", "u9", "d", feed="reddit:netsec")])
    with psycopg.connect(db_url) as conn:
        again = conn.execute("SELECT started_at FROM feeds WHERE feed = 'reddit:netsec'").fetchone()
    assert again is not None and again[0] == row[1][0]


def test_save_keeps_collected_at(db_url: str) -> None:
    when = datetime(2026, 1, 5, 8, tzinfo=UTC)
    DatabaseGateway(db_url).save_mentions(
        [Mention("devto", "Python", "u", "d", collected_at=when, feed="devto:top")]
    )
    with psycopg.connect(db_url) as conn:
        row = conn.execute("SELECT collected_at FROM mentions").fetchone()
    assert row is not None and row[0] == when


def test_migration_backfills_legacy_feeds(empty_db_url: str, tmp_path: Path) -> None:
    before = tmp_path / "before"
    before.mkdir()
    for f in MIGRATIONS_DIR.glob("*.sql"):
        if int(f.name.split("_")[0]) < 30:
            shutil.copy(f, before / f.name)
    run_migrations(empty_db_url, before)
    first = datetime(2026, 1, 3, tzinfo=UTC)
    with psycopg.connect(empty_db_url) as conn:
        for src, name, when in [
            ("reddit", "Python", first),
            ("reddit", "Go", datetime(2026, 2, 1, tzinfo=UTC)),
            ("hackernews", "Rust", datetime(2026, 1, 20, tzinfo=UTC)),
        ]:
            conn.execute(
                "INSERT INTO mentions (source, name, url, collected_at) VALUES (%s,%s,%s,%s)",
                (src, name, f"https://x/{name}", when),
            )
    assert [n for n in run_migrations(empty_db_url) if n.startswith("030_")] == [
        next(MIGRATIONS_DIR.glob("030_*.sql")).name
    ]
    with psycopg.connect(empty_db_url) as conn:
        assert {r[0] for r in conn.execute("SELECT feed FROM mentions")} == {
            "reddit:legacy",
            "hackernews:legacy",
        }
        started = dict(
            conn.execute("SELECT feed, started_at FROM feeds WHERE feed LIKE '%:legacy'").fetchall()
        )
        assert started == {
            "reddit:legacy": first,
            "hackernews:legacy": datetime(2026, 1, 20, tzinfo=UTC),
        }
        # general feeds are registered as old as their source, targeted ones are not registered
        general = dict(conn.execute("SELECT feed, started_at FROM feeds").fetchall())
        assert general["reddit:programming"] == first
        assert general["hackernews:front"] == datetime(2026, 1, 20, tzinfo=UTC)
        assert general["devto:top"] == datetime(1970, 1, 1, tzinfo=UTC)
        assert "reddit:netsec" not in general
        cols = conn.execute(
            "SELECT column_name FROM information_schema.columns WHERE table_name = 'feeds'"
        ).fetchall()
        assert {c[0] for c in cols} == {"feed", "source", "started_at", "backfilled_from"}


def test_migration_030_is_idempotent(db_url: str) -> None:
    sql = next(MIGRATIONS_DIR.glob("030_*.sql")).read_text()
    with psycopg.connect(db_url) as conn:
        conn.execute("INSERT INTO mentions (source, name, url) VALUES ('x', 'Go', 'u')")
        conn.execute(sql)
        conn.execute(sql)
        assert conn.execute("SELECT COUNT(*) FROM feeds WHERE feed = 'x:legacy'").fetchone() == (1,)
        row = conn.execute("SELECT feed FROM mentions").fetchone()
        assert row == ("x:legacy",)
