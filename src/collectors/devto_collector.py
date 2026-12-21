"""Dev.to collector — no auth required."""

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

DEVTO_API = "https://dev.to/api/articles"
GENERAL_FEED = "devto:top"
# Targeted tag feeds: top articles of the week, bounded per feed.
TAGS = ["security", "gamedev", "web3"]
TAG_LIMIT = 15


def tag_feed(tag: str) -> str:
    return f"devto:tag:{tag}"


def extract_tech_name(article: dict[str, Any]) -> str:
    """Extract tech name from tags or title using NER."""
    for tag in article.get("tag_list", []):
        if is_valid_tech_name(tag):
            return str(tag)
    return extract_best_tech_name(article.get("title", ""))


def article_to_mention(article: dict[str, Any], feed: str) -> Mention | None:
    """Build a mention from a Dev.to article, or None when no valid tech name is found."""
    name = extract_tech_name(article)
    if not name:
        return None
    reactions = article.get("positive_reactions_count", 0)
    return make_mention(
        source="devto",
        name=name,
        url=article.get("url", ""),
        description=article.get("title", ""),
        stars=reactions,
        score=float(reactions),
        feed=feed,
    )


class DevtoCollector(BaseCollector):
    """Collects trending articles from Dev.to."""

    @property
    def source_name(self) -> str:
        return "devto"

    @retry(max_attempts=3, backoff=2.0)
    def collect(self) -> list[Mention]:
        """Fetch top articles from the past week."""
        response = requests.get(
            DEVTO_API,
            params={"top": 7, "per_page": 30},
            timeout=10,
        )

        if response.status_code == 429:
            raise RateLimitError("Dev.to rate limit")
        response.raise_for_status()

        mentions: list[Mention] = []
        for article in response.json():
            mention = article_to_mention(article, GENERAL_FEED)
            if mention:
                mentions.append(mention)

        log_collected(logger, self.source_name, mentions)
        return mentions

    def _extract_tech_name(self, article: dict[str, Any]) -> str:
        return extract_tech_name(article)


class DevtoTagsCollector(BaseCollector):
    """Collects the targeted tag feeds (security, gamedev, web3) from Dev.to."""

    @property
    def source_name(self) -> str:
        return "devto"

    def collect(self) -> list[Mention]:
        mentions: list[Mention] = []
        for tag in TAGS:
            mentions.extend(self._collect_tag(tag))
        log_collected(logger, self.source_name, mentions)
        return mentions

    def _collect_tag(self, tag: str) -> list[Mention]:
        """Top articles of the week for one tag. A failing tag never fails the run."""
        try:
            response = requests.get(
                DEVTO_API,
                params={"tag": tag, "top": "7", "per_page": str(TAG_LIMIT)},
                timeout=10,
            )
            if response.status_code != 200:
                logger.warning("Dev.to tag %s returned %d", tag, response.status_code)
                return []
            articles = response.json()[:TAG_LIMIT]
        except (requests.RequestException, ValueError) as e:
            logger.warning("Dev.to tag %s error: %s", tag, e)
            return []
        found = (article_to_mention(a, tag_feed(tag)) for a in articles)
        return [m for m in found if m]
