"""TrendByte entry point — orchestrates the full pipeline."""

from __future__ import annotations

import logging
import os
import sys
import time
import traceback
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor, TimeoutError as FutureTimeoutError
from datetime import UTC, datetime
from typing import Any

from src.analysis import TrendScorer
from src.analysis.rising_stars import RisingStarDetector
from src.bot import TwitterBot
from src.collectors import BaseCollector
from src.collectors.devto_collector import DevtoCollector, DevtoTagsCollector
from src.collectors.github_collector import GitHubCollector, GitHubTopicsCollector
from src.collectors.github_trending_collector import GithubTrendingCollector
from src.collectors.hn_collector import HNCollector
from src.collectors.lobsters_collector import LobstersCollector, LobstersTagsCollector
from src.collectors.mastodon_collector import MastodonCollector, MastodonTagsCollector
from src.collectors.reddit_collector import RedditCollector, RedditTargetedCollector
from src.collectors.stackoverflow_collector import (
    StackOverflowCollector,
    StackOverflowTagsCollector,
)
from src.gateway import DatabaseGateway
from src.infra.circuit_breaker import CircuitBreaker
from src.infra.config import Config
from src.infra.logger import Logger
from src.infra.migrate import migrate
from src.models import Mention, Trend
from src.rendering import ImageRenderer
from src.report import generate_report
from src.score_version import CURRENT_SCORE_VERSION

Logger.setup()
logger = Logger.get(__name__)


DEFAULT_COLLECTOR_TIMEOUT_SECONDS = 180.0
MAX_COLLECTOR_WORKERS = 8

# Threads of timed-out collectors that were abandoned (still running when collect_all returned).
_abandoned_threads = 0


def _collector_timeout() -> float:
    raw = os.environ.get("COLLECTOR_TIMEOUT_SECONDS", "")
    try:
        value = float(raw) if raw else DEFAULT_COLLECTOR_TIMEOUT_SECONDS
    except ValueError:
        logger.warning("Invalid COLLECTOR_TIMEOUT_SECONDS=%r, using default", raw)
        return DEFAULT_COLLECTOR_TIMEOUT_SECONDS
    return value if value > 0 else DEFAULT_COLLECTOR_TIMEOUT_SECONDS


def _timed(collector: BaseCollector, durations: dict[BaseCollector, float]) -> Callable[[], Any]:
    def run_collector() -> list[Mention]:
        t0 = time.monotonic()
        try:
            return collector.collect()
        finally:
            durations[collector] = time.monotonic() - t0

    return run_collector


def collect_all(
    collectors: list[BaseCollector],
    breakers: dict[BaseCollector, CircuitBreaker],
    timeout: float | None = None,
) -> list[Mention]:
    """Run all collectors concurrently and aggregate mentions in collector order.

    Each collector has its own breaker (keyed by instance), so one failing source
    never opens another's circuit. Each collector gets a wall-clock budget (``timeout``
    seconds, default env COLLECTOR_TIMEOUT_SECONDS or 180) measured from submission. A
    collector over budget counts as a breaker failure and its late result is discarded.
    Breakers are only touched from the calling thread, so a late worker cannot alter them.
    """
    global _abandoned_threads
    if not collectors:
        return []
    budget = _collector_timeout() if timeout is None else timeout
    executor = ThreadPoolExecutor(
        max_workers=min(len(collectors), MAX_COLLECTOR_WORKERS),
        thread_name_prefix="collector",
    )
    started = time.monotonic()
    futures: dict[BaseCollector, Future[list[Mention]]] = {}
    durations: dict[BaseCollector, float] = {}
    for collector in collectors:
        if not breakers[collector].is_blocking():
            futures[collector] = executor.submit(_timed(collector, durations))

    mentions: list[Mention] = []
    timed_out = False
    try:
        for collector in collectors:
            name = collector.source_name
            maybe_future = futures.get(collector)
            if maybe_future is None:
                logger.error("Collector %s skipped (circuit open)", name)
                continue
            pending: Future[list[Mention]] = maybe_future
            failed = False

            def _await(future: Future[list[Mention]] = pending, name: str = name) -> list[Mention]:
                nonlocal failed, timed_out
                try:
                    return future.result(timeout=max(0.0, started + budget - time.monotonic()))
                except FutureTimeoutError:
                    if future.done():  # the collector itself raised a TimeoutError
                        failed = True
                        logger.exception("Collector %s failed", name)
                        raise
                    failed = timed_out = True
                    future.cancel()
                    logger.error(
                        "Collector %s timed out after %.1fs (budget %.1fs); result discarded",
                        name,
                        time.monotonic() - started,
                        budget,
                    )
                    raise
                except Exception:
                    failed = True
                    logger.exception("Collector %s failed", name)
                    raise

            result = breakers[collector].call(_await)
            elapsed = durations.get(collector, time.monotonic() - started)
            if result:
                mentions.extend(result)
                logger.info("Collected %d mentions from %s in %.1fs", len(result), name, elapsed)
            elif not failed:
                logger.warning("Collected 0 mentions from %s in %.1fs", name, elapsed)
    finally:
        # Never wait on a hung collector thread.
        if timed_out:
            _abandoned_threads += sum(1 for f in futures.values() if not f.done())
        executor.shutdown(wait=False, cancel_futures=True)
    return mentions


def _emergence_trends(db: DatabaseGateway) -> list[Trend]:
    """Score today with the emergence formula and store it (replacing any earlier run today).

    Everything is saved; only the posting candidates are filtered by recent posts.
    """
    from src.analysis.emergence import delete_day, score_day

    today = datetime.now(UTC).date()
    with db.connection() as conn:
        trends = score_day(conn, today)
        delete_day(conn, today)
        conn.commit()
    db.save_trends(trends, score_version=CURRENT_SCORE_VERSION)
    recent = set(db.get_recent_posts(days=3))
    return [t for t in trends if t.name not in recent]


def _dry_run_output(trends: list, renderer: ImageRenderer) -> None:
    logger.info("--- DRY RUN RESULTS ---")
    for i, t in enumerate(trends[:3], 1):
        logger.info(
            "#%d %s | score=%.1f | growth=%.1f%% | sources=%s",
            i,
            t.name,
            t.score,
            t.growth_pct,
            t.sources,
        )
    image = renderer.render_trending_card(
        trends=[
            {"name": t.name, "stars": str(t.mentions), "forks": "—", "growth": t.growth_pct}
            for t in trends[:3]
        ],
        date=datetime.now(UTC).strftime("%B %d, %Y"),
    )
    logger.info("Image generated: %s", image)


def _link_and_build_stats(db: DatabaseGateway, mention_ids: list[int]) -> None:
    """Link new mentions to techs, then rebuild yesterday's and today's daily stats.

    Failures propagate so the daily job fails visibly; training depends on these rows.
    """
    from datetime import timedelta

    from src.features.daily_stats import build_day
    from src.features.linking import link_mentions

    with db.connection() as conn:
        link_mentions(conn, mention_ids)
        today = datetime.now(UTC).date()
        build_day(conn, today - timedelta(days=1))
        build_day(conn, today)


def _collect_signals(db: DatabaseGateway) -> None:
    """Store today's npm/PyPI/GitHub adoption signals.

    Single packages that fail are skipped inside the collector. It raises only when every
    request of an ecosystem fails, so the daily job fails visibly then.
    """
    from src.features.signals import collect_signals

    with db.connection() as conn:
        collect_signals(conn, datetime.now(UTC).date())


def _shadow_predict(database_url: str, top_n: int = 20) -> None:
    """Store today's top trend-model predictions (shadow mode). Failures propagate."""
    from src.ml.trend_model import shadow_predict

    written = shadow_predict(database_url, top_n=top_n)
    logger.info("Trend model shadow predictions written: %d", written)


def run(dry_run: bool = False) -> None:
    """Execute the daily TrendByte pipeline."""
    config = Config.from_env()

    if not dry_run:
        db = DatabaseGateway(config.database_url)
        migrate()

    collectors: list[BaseCollector] = [
        GitHubCollector(config.github_token),
        GithubTrendingCollector(),
        RedditCollector(
            config.reddit_client_id, config.reddit_client_secret, config.reddit_user_agent
        ),
        HNCollector(),
        DevtoCollector(),
        LobstersCollector(),
        StackOverflowCollector(),
        MastodonCollector(),
        # Targeted feeds run as separate collectors (own circuit breaker and time budget)
        # so a failing niche feed never discards the general ones.
        GitHubTopicsCollector(config.github_token),
        RedditTargetedCollector(
            config.reddit_client_id, config.reddit_client_secret, config.reddit_user_agent
        ),
        DevtoTagsCollector(),
        LobstersTagsCollector(),
        StackOverflowTagsCollector(),
        MastodonTagsCollector(),
    ]

    renderer = ImageRenderer()

    logger.info("Starting TrendByte pipeline (dry_run=%s)", dry_run)

    breakers = {c: CircuitBreaker() for c in collectors}
    mentions = collect_all(collectors, breakers)
    logger.info("Total mentions: %d", len(mentions))

    if not dry_run:
        new_ids = db.save_mentions_returning_ids(mentions)
        _register_new_techs(mentions, config.database_url)
        _link_and_build_stats(db, new_ids)
        _collect_signals(db)

    # Dry run has no database (so no tech_daily_stats): rank the raw mentions with the legacy
    # size-based scorer, for display only. Nothing is saved.
    trends = TrendScorer().score(mentions) if dry_run else _emergence_trends(db)

    if not trends:
        logger.warning("No new trends to post")
        return

    logger.info("Top trend: %s (score: %.1f)", trends[0].name, trends[0].score)

    if dry_run:
        _dry_run_output(trends, renderer)
        return

    from src.analysis.lifecycle import predict_lifecycle

    for t in trends[:10]:
        lc = predict_lifecycle(t.name)
        logger.info("Lifecycle %s: phase=%s momentum=%.4f", lc["name"], lc["phase"], lc["momentum"])

    today = datetime.now(UTC).strftime("%B %d, %Y")
    image = renderer.render_trending_card(
        trends=[
            {"name": t.name, "stars": str(t.mentions), "forks": "—", "growth": t.growth_pct}
            for t in trends[:3]
        ],
        date=today,
    )
    logger.info("Image generated: %s", image)

    report_path = generate_report(trends, len(mentions), image)
    logger.info("Report: %s", report_path)

    previous = db.get_previous_mentions(days=7)
    detector = RisingStarDetector(min_confidence=0.4)
    rising = detector.detect(mentions, previous)
    if rising:
        db.save_predictions(rising)
        logger.info("Rising stars detected: %d", len(rising))
        for star in rising[:3]:
            logger.info(
                "  ⭐ %s (confidence=%.2f, signals=%s)", star.name, star.confidence, star.signals
            )

    _shadow_predict(config.database_url)

    if not config.twitter_api_key or "--no-post" in sys.argv:
        logger.info("Twitter posting disabled — skipping")
        logger.info("Pipeline complete (collect + analyze only)")
        return

    bot = TwitterBot(
        config={
            "api_key": config.twitter_api_key,
            "api_secret": config.twitter_api_secret,
            "access_token": config.twitter_access_token,
            "access_secret": config.twitter_access_secret,
            "bearer_token": config.twitter_bearer_token,
        },
        renderer=renderer,
    )

    post = bot.post_daily_trends(trends, today)

    if post:
        db.save_post(post)
        logger.info("Pipeline complete — tweet: %s", post.tweet_id)
    else:
        logger.warning("Pipeline complete — no tweet posted")

    try:
        from src.content.generator import ContentGenerator

        content_gen = ContentGenerator(config.database_url)
        daily_content = content_gen.generate_daily()
        logger.info("Daily content generated: %s", daily_content.get("headline"))

        if not dry_run and config.twitter_api_key:
            bot.post_daily(daily_content)
    except Exception as e:
        logger.error("Content generation/posting failed: %s", e)


def _register_new_techs(mentions: list, database_url: str) -> None:
    """Record names seen 3+ times as unreviewed candidates (never valid until approved)."""
    from collections import Counter

    import psycopg

    counts = Counter(m.name.lower().strip() for m in mentions if len(m.name.strip()) >= 2)

    try:
        with psycopg.connect(database_url) as conn:
            for alias, count in counts.items():
                if count < 3:
                    continue
                exists = conn.execute(
                    "SELECT 1 FROM tech_aliases WHERE alias = %s", (alias,)
                ).fetchone()
                if exists:
                    continue
                canonical = next(
                    (m.name for m in mentions if m.name.lower().strip() == alias), alias
                )
                conn.execute(
                    "INSERT INTO tech_names (canonical_name) VALUES (%s) ON CONFLICT DO NOTHING",
                    (canonical,),
                )
                row = conn.execute(
                    "SELECT id FROM tech_names WHERE canonical_name = %s", (canonical,)
                ).fetchone()
                if row:
                    conn.execute(
                        "INSERT INTO tech_aliases (tech_id, alias, source, status) "
                        "VALUES (%s, %s, 'discovered', 'candidate') ON CONFLICT DO NOTHING",
                        (row[0], alias),
                    )
            conn.commit()
    except Exception:
        logger.exception("Failed to register new tech candidates")
        raise


if __name__ == "__main__":
    dry = "--dry-run" in sys.argv
    exit_code = 0
    try:
        run(dry_run=dry)
    except BaseException:
        exit_code = 1
        traceback.print_exc()
        raise
    finally:
        if _abandoned_threads:
            # Timed-out collector threads are non-daemon and would keep the process alive.
            logging.shutdown()
            sys.stdout.flush()
            sys.stderr.flush()
            os._exit(exit_code)
