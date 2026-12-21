"""Stack Overflow collector — trending tags and hot questions."""

from __future__ import annotations

from typing import Any

import requests

from src.categorization.display_names import to_display_name
from src.categorization.stopwords import is_valid_tech_name
from src.collectors import BaseCollector, log_collected, make_mention
from src.infra.logger import Logger
from src.models import Mention
from src.utils import RateLimitError, retry

logger = Logger.get(__name__)

HOT_QUESTIONS_URL = "https://api.stackexchange.com/2.3/questions"
GENERAL_FEED = "stackoverflow:hot"
# Targeted feeds: hot questions per tag, one request each (the API quota is 300/day
# per IP without a key, so tags stay few and pages small).
TAGS = [
    "security",
    "oauth-2.0",
    "unity-game-engine",
    "godot",
    "unreal-engine4",
    "solidity",
    "ethereum",
]
TAG_PAGESIZE = 15
QUESTION_FILTER = "!nNPvSNVZJS"


def tag_feed(tag: str) -> str:
    return f"stackoverflow:tag:{tag}"


def item_to_mention(item: dict[str, Any], feed: str) -> Mention | None:
    """Build a mention from a question using its first valid tag."""
    for tag in item.get("tags", []):
        if is_valid_tech_name(tag):
            return make_mention(
                source="stackoverflow",
                name=to_display_name(tag),
                url=item.get("link", ""),
                description=item.get("title", ""),
                stars=item.get("score", 0),
                score=float(item.get("view_count", 0) / 100),
                feed=feed,
            )
    return None


class StackOverflowCollector(BaseCollector):
    """Collects hot questions from Stack Overflow."""

    @property
    def source_name(self) -> str:
        return "stackoverflow"

    @retry(max_attempts=3, backoff=2.0)
    def collect(self) -> list[Mention]:
        """Fetch hot questions and extract tech from tags."""
        response = requests.get(
            HOT_QUESTIONS_URL,
            params={
                "order": "desc",
                "sort": "hot",
                "site": "stackoverflow",
                "pagesize": "50",
                "filter": QUESTION_FILTER,
            },
            timeout=10,
        )

        if response.status_code == 429:
            raise RateLimitError("Stack Overflow rate limit")
        response.raise_for_status()

        data = response.json()
        mentions: list[Mention] = []
        for item in data.get("items", []):
            mention = item_to_mention(item, GENERAL_FEED)
            if mention:
                mentions.append(mention)

        log_collected(logger, self.source_name, mentions)
        return mentions


class StackOverflowTagsCollector(BaseCollector):
    """Collects the targeted tag feeds (security, game engines, solidity...)."""

    @property
    def source_name(self) -> str:
        return "stackoverflow"

    def collect(self) -> list[Mention]:
        mentions: list[Mention] = []
        for tag in TAGS:
            found, stop = self._collect_tag(tag)
            mentions.extend(found)
            if stop:  # quota, bad request or `backoff`: the API asks clients to pause
                break
        log_collected(logger, self.source_name, mentions)
        return mentions

    def _collect_tag(self, tag: str) -> tuple[list[Mention], bool]:
        """Hot questions for one tag. Returns (mentions, stop_requesting)."""
        try:
            response = requests.get(
                HOT_QUESTIONS_URL,
                params={
                    "order": "desc",
                    "sort": "hot",
                    "tagged": tag,
                    "site": "stackoverflow",
                    "pagesize": str(TAG_PAGESIZE),
                    "filter": QUESTION_FILTER,
                },
                timeout=10,
            )
            if response.status_code != 200:
                logger.warning("Stack Overflow tag %s returned %d", tag, response.status_code)
                return [], response.status_code in (400, 429)
            data = response.json()
        except (requests.RequestException, ValueError) as e:
            logger.warning("Stack Overflow tag %s error: %s", tag, e)
            return [], False
        found = (item_to_mention(i, tag_feed(tag)) for i in data.get("items", [])[:TAG_PAGESIZE])
        return [m for m in found if m], bool(data.get("backoff"))
