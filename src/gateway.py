"""Database gateway — single entry point for all DB operations."""

from __future__ import annotations

from datetime import UTC, date, datetime
from typing import Any

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from src.infra.logger import Logger
from src.models import Mention, Post, Trend

logger = Logger.get(__name__)


_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


def feed_of(mention: Mention) -> str:
    """The feed a mention is stored under (`<source>:default` when the collector set none)."""
    return mention.feed or f"{mention.source}:default"


def register_feeds(conn: psycopg.Connection[Any], feeds: set[tuple[str, str]]) -> None:
    """Register unknown (feed, source) pairs. Does not commit.

    A new feed starts now, so it warms up before it counts in daily stats. The
    `<source>:default` feed is the source's baseline and starts at the epoch.
    """
    for feed, source in sorted(feeds):
        started = _EPOCH if feed.endswith(":default") else datetime.now(UTC)
        conn.execute(
            "INSERT INTO feeds (feed, source, started_at) VALUES (%s, %s, %s) "
            "ON CONFLICT (feed) DO NOTHING",
            (feed, source, started),
        )


def mark_feed_backfilled(
    conn: psycopg.Connection[Any], feed: str, source: str, since: date
) -> None:
    """Record that `feed` has complete history from `since` (keeps the earliest). No commit."""
    register_feeds(conn, {(feed, source)})
    conn.execute(
        "UPDATE feeds SET backfilled_from = LEAST(COALESCE(backfilled_from, %s), %s) "
        "WHERE feed = %s",
        (since, since, feed),
    )


class DatabaseGateway:
    """Encapsulates all database interactions."""

    def __init__(self, database_url: str) -> None:
        self._url = database_url

    def _connect(self) -> psycopg.Connection[dict[str, Any]]:
        return psycopg.connect(self._url, row_factory=dict_row)  # type: ignore[return-value]

    def connection(self) -> psycopg.Connection[dict[str, Any]]:
        """Return a connection for external use (e.g., categorizer)."""
        return self._connect()

    def save_mentions(self, mentions: list[Mention]) -> int:
        """Insert mentions and return count saved."""
        return len(self.save_mentions_returning_ids(mentions))

    def save_mentions_returning_ids(self, mentions: list[Mention]) -> list[int]:
        """Insert mentions (skipping duplicates) and return the ids of the new rows."""
        from src.categorization.display_names import to_display_name

        ids: list[int] = []
        with self._connect() as conn:
            register_feeds(conn, {(feed_of(m), m.source) for m in mentions})
            for m in mentions:
                name = to_display_name(m.name)
                row = conn.execute(
                    "INSERT INTO mentions (source, name, url, description, stars, forks, score, "
                    "feed, collected_at) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s) "
                    "ON CONFLICT DO NOTHING RETURNING id",
                    (
                        m.source,
                        name,
                        m.url,
                        m.description,
                        m.stars,
                        m.forks,
                        m.score,
                        feed_of(m),
                        m.collected_at,
                    ),
                ).fetchone()
                if row is not None:
                    ids.append(row["id"])
            conn.commit()
        logger.info("Saved %d of %d mentions", len(ids), len(mentions))
        return ids

    def save_trends(self, trends: list[Trend], score_version: int = 1) -> None:
        """Insert calculated trends tagged with the formula version that produced them."""
        with self._connect() as conn:
            for t in trends:
                conn.execute(
                    "INSERT INTO trends (name, mentions, growth_pct, score, sources, top_url, "
                    "score_version, details) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
                    (
                        t.name,
                        t.mentions,
                        t.growth_pct,
                        t.score,
                        t.sources,
                        t.top_url,
                        score_version,
                        Jsonb(t.details) if t.details is not None else None,
                    ),
                )
            conn.commit()
        logger.info("Saved %d trends", len(trends))

    def save_post(self, post: Post) -> None:
        """Record a published tweet."""
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO posts (trend_name, tweet_id, tweet_text, image_path) "
                "VALUES (%s, %s, %s, %s)",
                (post.trend_name, post.tweet_id, post.tweet_text, post.image_path),
            )
            conn.commit()
        logger.info("Saved post: %s", post.tweet_id)

    def was_posted_today(self, trend_name: str) -> bool:
        """Check if a trend was already posted today."""
        with self._connect() as conn:
            result = conn.execute(
                "SELECT 1 FROM posts WHERE trend_name = %s AND posted_at::date = %s",
                (trend_name, datetime.now(UTC).date()),
            ).fetchone()
        return result is not None

    def get_recent_posts(self, days: int = 7) -> list[str]:
        """Get trend names posted in the last N days."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT DISTINCT trend_name FROM posts "
                "WHERE posted_at > NOW() - make_interval(days => %s)",
                (days,),
            ).fetchall()
        return [row["trend_name"] for row in rows]

    def get_weekly_trends(self, limit: int = 5) -> list[dict[str, Any]]:
        """Get top trends from the past 7 days aggregated by mentions."""
        from src.catalog_sql import approved_name
        from src.score_version import CURRENT_SCORE_VERSION

        with self._connect() as conn:
            rows = conn.execute(
                "SELECT name, SUM(mentions) as mentions, AVG(score) as score "
                "FROM trends WHERE calculated_at > NOW() - INTERVAL '7 days' "
                "AND score_version = %s AND " + approved_name("name") + " "
                "GROUP BY name ORDER BY mentions DESC LIMIT %s",
                (CURRENT_SCORE_VERSION, limit),
            ).fetchall()
        return [dict(row) for row in rows]

    def get_recent_post_ids(self, days: int = 7) -> list[str]:
        """Get tweet IDs from the last N days."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT tweet_id FROM posts WHERE posted_at > NOW() - make_interval(days => %s)",
                (days,),
            ).fetchall()
        return [row["tweet_id"] for row in rows]

    def get_previous_mentions(self, days: int = 7) -> list[Mention]:
        """Get mentions from previous runs for comparison."""
        from src.models import Mention

        with self._connect() as conn:
            rows = conn.execute(
                "SELECT source, name, url, description, stars, forks, score, collected_at "
                "FROM mentions WHERE collected_at < NOW() - INTERVAL '1 day' "
                "AND collected_at > NOW() - make_interval(days => %s)",
                (days,),
            ).fetchall()
        return [
            Mention(
                source=r["source"],
                name=r["name"],
                url=r["url"],
                description=r["description"],
                stars=r["stars"],
                forks=r["forks"],
                score=r["score"],
                collected_at=r["collected_at"],
            )
            for r in rows
        ]

    def save_predictions(self, rising_stars: list[Any]) -> None:
        """Store rising star predictions, skipping duplicates from same day."""
        from src.categorization.display_names import to_display_name

        with self._connect() as conn:
            for star in rising_stars:
                name = to_display_name(star.name)
                conn.execute(
                    "INSERT INTO predictions (name, confidence, signals, url, model_version, tech_id) "
                    "SELECT %s, %s, %s, %s, 'rule:rising_stars', "
                    "(SELECT tech_id FROM tech_aliases "
                    " WHERE alias = LOWER(%s) AND status = 'approved' LIMIT 1) "
                    "WHERE NOT EXISTS ("
                    "  SELECT 1 FROM predictions WHERE name = %s "
                    "  AND model_version = 'rule:rising_stars' "
                    "  AND predicted_at > NOW() - INTERVAL '1 day'"
                    ")",
                    (name, star.confidence, star.signals, star.url, name, name),
                )
            conn.commit()
        logger.info("Saved predictions (deduped)", extra={"count": len(rising_stars)})

    def save_analytics(self, metrics: Any) -> None:
        """Store tweet engagement metrics."""
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO analytics (tweet_id, impressions, likes, retweets, replies) "
                "VALUES (%s, %s, %s, %s, %s)",
                (
                    metrics.tweet_id,
                    metrics.impressions,
                    metrics.likes,
                    metrics.retweets,
                    metrics.replies,
                ),
            )
            conn.commit()
