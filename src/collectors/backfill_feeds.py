"""Backfill targeted feeds from APIs that expose history.

    python -m src.collectors.backfill_feeds --since 2026-03-01 [--feeds devto:tag:security ...]

Covers Dev.to tags, Stack Overflow tags, Lobste.rs tag pages and Hacker News keyword
searches. Reddit, Mastodon and GitHub search have no usable history, so those feeds
warm up for 28 days instead (see `src.features.daily_stats.WARMUP_DAYS`).

Mentions are saved with their publication time through the normal save and linking path.
A feed gets `feeds.backfilled_from = since` only when its whole range was fetched (no
page cap hit), so a partial run never lets incomplete history into the stats. Rerunning
is safe: the unique index on (source, url, name, UTC day) drops repeats.
"""

from __future__ import annotations

import argparse
import time
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, timedelta
from functools import partial
from typing import Any

import psycopg
import requests

from src.categorization.ner import extract_best_tech_name
from src.collectors import make_mention
from src.collectors.devto_collector import (
    TAGS as DEVTO_TAGS,
    article_to_mention,
    tag_feed as devto_feed,
)
from src.collectors.lobsters_collector import (
    TAGS as LOBSTERS_TAGS,
    story_to_mention,
    tag_feed as lobsters_feed,
)
from src.collectors.stackoverflow_collector import (
    QUESTION_FILTER,
    TAGS as SO_TAGS,
    item_to_mention,
    tag_feed as so_feed,
)
from src.infra.logger import Logger
from src.models import Mention
from src.utils import CollectorError, RateLimitError, retry

logger = Logger.get(__name__)

DEVTO_API = "https://dev.to/api/articles"
SO_API = "https://api.stackexchange.com/2.3/questions"
LOBSTERS_PAGE_URL = "https://lobste.rs/t/{tag}/page/{page}.json"
HN_SEARCH_BY_DATE = "https://hn.algolia.com/api/v1/search_by_date"

HN_KEYWORDS = ["security", "vulnerability", "game engine", "godot", "solidity", "ethereum"]
HN_MIN_POINTS = 20
HN_WINDOW_DAYS = 30  # Algolia returns at most 1000 hits per query: page month by month
DEFAULT_MAX_PAGES = 30
PAUSE_SECONDS = 0.5  # between requests, to stay polite with public APIs
MAX_RETRY_AFTER = 60.0  # longest wait honored from a 429 Retry-After header
SO_MIN_QUOTA = 5


@dataclass
class BackfillReport:
    saved: dict[str, int] = field(default_factory=dict)  # feed -> new mentions saved
    failed: dict[str, str] = field(default_factory=dict)  # feed -> error, nothing saved


@dataclass
class FeedResult:
    mentions: list[Mention] = field(default_factory=list)
    complete: bool = True  # False when a page cap or the API quota stopped the fetch


Fetcher = Callable[[date, date, int], FeedResult]


def hn_feed(keyword: str) -> str:
    return f"hackernews:search:{keyword.replace(' ', '-')}"


def _retry_after(response: requests.Response) -> float:
    """Seconds asked for by a 429 Retry-After header, capped; 0 when absent or not a number."""
    try:
        return min(max(float(response.headers.get("Retry-After", 0)), 0.0), MAX_RETRY_AFTER)
    except ValueError:
        return 0.0


@retry(max_attempts=5, backoff=2.0)
def _get(url: str, params: dict[str, str] | None = None) -> Any:
    response = requests.get(url, params=params, headers={"User-Agent": "trendbyte/1.0"}, timeout=20)
    if response.status_code == 429:
        time.sleep(_retry_after(response))  # then the retry backoff adds its own wait
        raise RateLimitError(f"rate limited: {url}")
    response.raise_for_status()
    time.sleep(PAUSE_SECONDS)
    return response.json()


def _start(d: date) -> datetime:
    return datetime(d.year, d.month, d.day, tzinfo=UTC)


def _stamp(mention: Mention, when: datetime) -> Mention:
    return replace(mention, collected_at=when.astimezone(UTC))


def _parse_time(value: str) -> datetime:
    return datetime.fromisoformat(value).astimezone(UTC)


def fetch_devto(tag: str, since: date, until: date, max_pages: int) -> FeedResult:
    """Dev.to articles of a tag, newest within the range, paged until an empty page."""
    days = max(1, (datetime.now(UTC).date() - since).days + 1)
    result = FeedResult(complete=False)
    for page in range(1, max_pages + 1):
        articles = _get(
            DEVTO_API,
            {"tag": tag, "top": str(days), "per_page": "100", "page": str(page)},
        )
        if not articles:
            result.complete = True
            break
        for article in articles:
            published = _parse_time(article["published_at"])
            if not _start(since) <= published < _start(until + timedelta(days=1)):
                continue
            mention = article_to_mention(article, devto_feed(tag))
            if mention:
                result.mentions.append(_stamp(mention, published))
    return result


def fetch_stackoverflow(tag: str, since: date, until: date, max_pages: int) -> FeedResult:
    """Stack Overflow questions of a tag created in the range, oldest first."""
    result = FeedResult(complete=False)
    for page in range(1, max_pages + 1):
        data = _get(
            SO_API,
            {
                "tagged": tag,
                "site": "stackoverflow",
                "sort": "creation",
                "order": "asc",
                "pagesize": "100",
                "page": str(page),
                "fromdate": str(int(_start(since).timestamp())),
                "todate": str(int(_start(until + timedelta(days=1)).timestamp()) - 1),
                "filter": QUESTION_FILTER,
            },
        )
        for item in data.get("items", []):
            mention = item_to_mention(item, so_feed(tag))
            if mention and "creation_date" in item:
                created = datetime.fromtimestamp(item["creation_date"], UTC)
                result.mentions.append(_stamp(mention, created))
        if not data.get("has_more"):
            result.complete = True
            break
        if data.get("quota_remaining", SO_MIN_QUOTA + 1) <= SO_MIN_QUOTA:
            logger.warning("Stack Overflow quota nearly used up; stopping tag %s", tag)
            break
        if data.get("backoff"):
            time.sleep(min(int(data["backoff"]), 60))
    return result


def fetch_lobsters(tag: str, since: date, until: date, max_pages: int) -> FeedResult:
    """Lobste.rs tag pages (newest first) until stories are older than `since`."""
    result = FeedResult(complete=False)
    end = _start(until + timedelta(days=1))
    for page in range(1, max_pages + 1):
        stories = _get(LOBSTERS_PAGE_URL.format(tag=tag, page=page))
        if not stories:
            result.complete = True
            break
        oldest = end
        for story in stories:
            created = _parse_time(story["created_at"])
            oldest = min(oldest, created)
            if not _start(since) <= created < end:
                continue
            mention = story_to_mention(story, lobsters_feed(tag))
            if mention:
                result.mentions.append(_stamp(mention, created))
        if oldest < _start(since):
            result.complete = True
            break
    return result


def fetch_hackernews(keyword: str, since: date, until: date, max_pages: int) -> FeedResult:
    """HN stories matching a keyword, searched by date in 30-day windows."""
    result = FeedResult()
    feed = hn_feed(keyword)
    window_start = since
    while window_start <= until:
        window_end = min(until, window_start + timedelta(days=HN_WINDOW_DAYS - 1))
        low = int(_start(window_start).timestamp()) - 1
        high = int(_start(window_end + timedelta(days=1)).timestamp())
        page = 0
        while True:
            data = _get(
                HN_SEARCH_BY_DATE,
                {
                    "query": keyword,
                    "tags": "story",
                    "numericFilters": f"created_at_i>{low},created_at_i<{high},"
                    f"points>{HN_MIN_POINTS}",
                    "hitsPerPage": "100",
                    "page": str(page),
                },
            )
            for hit in data.get("hits", []):
                name = extract_best_tech_name(hit.get("title", ""))
                if not name:
                    continue
                url = hit.get("url") or f"https://news.ycombinator.com/item?id={hit['objectID']}"
                mention = make_mention(
                    source="hackernews",
                    name=name,
                    url=url,
                    description=hit.get("title", ""),
                    stars=hit.get("points", 0),
                    score=float(hit.get("points", 0)),
                    feed=feed,
                )
                if mention:
                    result.mentions.append(
                        _stamp(mention, datetime.fromtimestamp(hit["created_at_i"], UTC))
                    )
            page += 1
            if page >= data.get("nbPages", 0):
                break
            if page >= max_pages:
                result.complete = False
                break
        window_start = window_end + timedelta(days=1)
    return result


def _registry() -> dict[str, tuple[str, Fetcher]]:
    """feed name -> (source, fetcher(since, until, max_pages))."""
    reg: dict[str, tuple[str, Fetcher]] = {}
    for t in DEVTO_TAGS:
        reg[devto_feed(t)] = ("devto", partial(fetch_devto, t))
    for t in SO_TAGS:
        reg[so_feed(t)] = ("stackoverflow", partial(fetch_stackoverflow, t))
    for t in LOBSTERS_TAGS:
        reg[lobsters_feed(t)] = ("lobsters", partial(fetch_lobsters, t))
    for k in HN_KEYWORDS:
        reg[hn_feed(k)] = ("hackernews", partial(fetch_hackernews, k))
    return reg


BACKFILLABLE_FEEDS: list[str] = list(_registry())


def run(
    database_url: str,
    since: date,
    until: date,
    feeds: list[str] | None = None,
    max_pages: int = DEFAULT_MAX_PAGES,
    rebuild_stats: bool = True,
) -> BackfillReport:
    """Backfill the given feeds (default all).

    A feed that errors (rate limit, network, bad response) is logged, saves nothing and is
    left unmarked, so it keeps warming up; the remaining feeds and the stats rebuild still run.
    """
    from src.features.daily_stats import backfill as build_stats
    from src.features.linking import link_mentions
    from src.gateway import DatabaseGateway, mark_feed_backfilled

    registry = _registry()
    selected = feeds or list(registry)
    unknown = [f for f in selected if f not in registry]
    if unknown:
        raise ValueError(f"feeds without history support: {', '.join(unknown)}")

    db = DatabaseGateway(database_url)
    report = BackfillReport()
    for feed in selected:
        source, fetcher = registry[feed]
        try:
            result = fetcher(since, until, max_pages)
        except (CollectorError, requests.RequestException, KeyError, ValueError) as e:
            report.failed[feed] = f"{type(e).__name__}: {e}"
            logger.error("Backfill of %s failed, skipping: %s", feed, report.failed[feed])
            continue
        ids = db.save_mentions_returning_ids(result.mentions)
        report.saved[feed] = len(ids)
        with psycopg.connect(database_url) as conn:
            link_mentions(conn, ids)
            if result.complete:
                mark_feed_backfilled(conn, feed, source, since)
            conn.commit()
        logger.info(
            "Backfilled %s: %d fetched, %d new, complete=%s",
            feed,
            len(result.mentions),
            len(ids),
            result.complete,
        )
        if not result.complete:
            logger.warning("%s hit the page cap or quota; not marked as backfilled", feed)

    if rebuild_stats and any(report.saved.values()):
        with psycopg.connect(database_url) as conn:
            build_stats(conn, since, datetime.now(UTC).date())
            conn.commit()
    return report


def main(argv: list[str] | None = None) -> None:
    from src.infra.config import Config

    parser = argparse.ArgumentParser(description="Backfill targeted feeds")
    parser.add_argument("--since", type=date.fromisoformat, required=True)
    parser.add_argument("--until", type=date.fromisoformat, default=None)
    parser.add_argument("--feeds", nargs="+", choices=BACKFILLABLE_FEEDS, default=None)
    parser.add_argument("--max-pages", type=int, default=DEFAULT_MAX_PAGES)
    parser.add_argument("--no-stats", action="store_true", help="skip rebuilding daily stats")
    args = parser.parse_args(argv)
    until = args.until or datetime.now(UTC).date()
    report = run(
        Config.from_env().database_url,
        args.since,
        until,
        args.feeds,
        args.max_pages,
        rebuild_stats=not args.no_stats,
    )
    for feed, n in report.saved.items():
        print(f"{feed}: {n} new mentions")
    for feed, error in report.failed.items():
        print(f"{feed}: FAILED ({error})")
    if report.failed:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
