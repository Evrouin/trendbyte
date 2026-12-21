"""Lobste.rs collector — public RSS/JSON, no auth required."""

from __future__ import annotations

from typing import Any

import requests

from src.categorization.ner import extract_best_tech_name
from src.categorization.stopwords import is_valid_tech_name
from src.collectors import BaseCollector, log_collected, make_mention
from src.infra.logger import Logger
from src.models import Mention
from src.utils import RateLimitError, retry

logger = Logger.get(__name__)

LOBSTERS_URL = "https://lobste.rs/hottest.json"
LOBSTERS_TAG_URL = "https://lobste.rs/t/{tag}.json"
GENERAL_FEED = "lobsters:hottest"
# Lobste.rs tag name for each targeted feed.
TAGS = ["security", "games"]
TAG_LIMIT = 15


def tag_feed(tag: str) -> str:
    return f"lobsters:tag:{tag}"


def story_to_mention(story: dict[str, Any], feed: str) -> Mention | None:
    """Build a mention from a story, or None when no valid tech name is found."""
    tags = story.get("tags", [])
    valid_tags = [t for t in tags if is_valid_tech_name(t)]
    name = valid_tags[0] if valid_tags else extract_best_tech_name(story.get("title", ""))
    if not name:
        return None
    return make_mention(
        source="lobsters",
        name=name,
        url=story.get("url") or story.get("short_id_url", ""),
        description=story.get("title", ""),
        stars=story.get("score", 0),
        score=float(story.get("score", 0)),
        feed=feed,
    )


class LobstersCollector(BaseCollector):
    """Collects hottest stories from Lobste.rs."""

    @property
    def source_name(self) -> str:
        return "lobsters"

    @retry(max_attempts=3, backoff=2.0)
    def collect(self) -> list[Mention]:
        """Fetch hottest stories."""
        response = requests.get(LOBSTERS_URL, timeout=10)

        if response.status_code == 429:
            raise RateLimitError("Lobste.rs rate limit")
        response.raise_for_status()

        mentions: list[Mention] = []
        for story in response.json()[:30]:
            mention = story_to_mention(story, GENERAL_FEED)
            if mention:
                mentions.append(mention)

        log_collected(logger, self.source_name, mentions)
        return mentions

    def _extract_tech_name(self, title: str) -> str:
        """Extract tech name using NER."""
        return extract_best_tech_name(title)


class LobstersTagsCollector(BaseCollector):
    """Collects the targeted tag feeds (security, games) from Lobste.rs."""

    @property
    def source_name(self) -> str:
        return "lobsters"

    def collect(self) -> list[Mention]:
        mentions: list[Mention] = []
        for tag in TAGS:
            mentions.extend(self._collect_tag(tag))
        log_collected(logger, self.source_name, mentions)
        return mentions

    def _collect_tag(self, tag: str) -> list[Mention]:
        """Front page of a tag. A failing tag never fails the run."""
        try:
            response = requests.get(LOBSTERS_TAG_URL.format(tag=tag), timeout=10)
            if response.status_code != 200:
                logger.warning("Lobste.rs tag %s returned %d", tag, response.status_code)
                return []
            stories = response.json()[:TAG_LIMIT]
        except (requests.RequestException, ValueError) as e:
            logger.warning("Lobste.rs tag %s error: %s", tag, e)
            return []
        found = (story_to_mention(s, tag_feed(tag)) for s in stories)
        return [m for m in found if m]
