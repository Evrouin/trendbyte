"""Mastodon collector — public tech posts from popular instances."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from typing import Any
from urllib.parse import urlparse

import requests

from src.categorization.ner import extract_best_tech_name
from src.collectors import BaseCollector, log_collected, make_mention
from src.infra.logger import Logger
from src.models import Mention
from src.utils import RateLimitError, retry

logger = Logger.get(__name__)

INSTANCES = [
    "https://mastodon.social",
    "https://fosstodon.org",
    "https://hachyderm.io",
]

# (connect, read) seconds: a dead instance fails fast instead of stalling the run.
REQUEST_TIMEOUT = (5, 10)

HASHTAGS = ["programming", "python", "rust", "javascript", "ai", "machinelearning", "opensource"]

# Targeted hashtag feeds, read from one instance (one request per tag).
TAG_INSTANCE = "https://mastodon.social"
TARGETED_HASHTAGS = ["infosec", "gamedev"]
TAG_LIMIT = 15
GENERAL_LIMIT = 30


def instance_feed(instance: str) -> str:
    return f"mastodon:{urlparse(instance).hostname or instance}"


def tag_feed(tag: str) -> str:
    return f"mastodon:tag:{tag}"


def statuses_to_mentions(source: str, statuses: list[dict[str, Any]], feed: str) -> list[Mention]:
    mentions: list[Mention] = []

    for status in statuses:
        content = status.get("content", "")
        # Strip HTML tags
        text = content.replace("<p>", " ").replace("</p>", " ")
        for tag in ["<br>", "<br/>", "<a", "</a>", "<span", "</span>"]:
            text = text.split(tag)[0] if tag in text else text

        tags = [t["name"] for t in status.get("tags", [])]
        name = ""
        for tag in tags:
            extracted = extract_best_tech_name(tag)
            if extracted:
                name = extracted
                break
        if not name:
            name = extract_best_tech_name(text[:200])
        if not name:
            continue

        mention = make_mention(
            source=source,
            name=name,
            url=status.get("url", ""),
            description=text[:200].strip(),
            stars=status.get("favourites_count", 0),
            score=float(status.get("favourites_count", 0) + status.get("reblogs_count", 0)),
            feed=feed,
        )
        if mention:
            mentions.append(mention)

    return mentions


class MastodonCollector(BaseCollector):
    """Collects trending posts from Mastodon tech instances."""

    @property
    def source_name(self) -> str:
        return "mastodon"

    @retry(max_attempts=3, backoff=2.0)
    def collect(self) -> list[Mention]:
        """Fetch trending posts from tech-focused Mastodon instances."""
        mentions: list[Mention] = []

        # Instances are independent: fetch them concurrently, keep INSTANCES order.
        with ThreadPoolExecutor(max_workers=len(INSTANCES)) as pool:
            for batch in pool.map(self._collect_trending, INSTANCES):
                mentions.extend(batch)

        mentions = mentions[:GENERAL_LIMIT]
        log_collected(logger, self.source_name, mentions)
        return mentions

    def _collect_trending(self, instance: str) -> list[Mention]:
        """Fetch trending statuses from a single instance."""
        try:
            response = requests.get(
                f"{instance}/api/v1/trends/statuses",
                params={"limit": "20"},
                timeout=REQUEST_TIMEOUT,
            )

            if response.status_code == 429:
                raise RateLimitError(f"Mastodon {instance} rate limit")
            if response.status_code != 200:
                return []

            return statuses_to_mentions(self.source_name, response.json(), instance_feed(instance))

        except Exception as e:
            logger.warning("Mastodon %s error: %s", instance, e)
            return []


class MastodonTagsCollector(BaseCollector):
    """Collects the targeted hashtag feeds (infosec, gamedev)."""

    @property
    def source_name(self) -> str:
        return "mastodon"

    def collect(self) -> list[Mention]:
        mentions: list[Mention] = []
        for tag in TARGETED_HASHTAGS:
            mentions.extend(self._collect_tag(tag))
        log_collected(logger, self.source_name, mentions)
        return mentions

    def _collect_tag(self, tag: str) -> list[Mention]:
        """Recent public posts for one hashtag. A failing tag never fails the run."""
        try:
            response = requests.get(
                f"{TAG_INSTANCE}/api/v1/timelines/tag/{tag}",
                params={"limit": str(TAG_LIMIT)},
                timeout=REQUEST_TIMEOUT,
            )
            if response.status_code != 200:
                logger.warning("Mastodon tag %s returned %d", tag, response.status_code)
                return []
            return statuses_to_mentions(
                self.source_name, response.json()[:TAG_LIMIT], tag_feed(tag)
            )
        except Exception as e:
            logger.warning("Mastodon tag %s error: %s", tag, e)
            return []
