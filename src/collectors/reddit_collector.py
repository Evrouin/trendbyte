"""Reddit collector using PRAW."""

from __future__ import annotations

import praw
from prawcore.exceptions import ResponseException

from src.categorization.display_names import to_display_name
from src.categorization.ner import extract_best_tech_name
from src.collectors import BaseCollector, log_collected, make_mention
from src.infra.logger import Logger
from src.models import Mention
from src.utils import RateLimitError, retry

logger = Logger.get(__name__)

SUBREDDITS = ["programming", "webdev", "machinelearning", "LocalLLaMA", "Database", "devops"]
# Targeted feeds for security, gaming and crypto; a failing one never fails the run.
TARGETED_SUBREDDITS = ["netsec", "cybersecurity", "gamedev", "godot", "unity3d", "ethdev"]
POSTS_PER_SUBREDDIT = 10


def sub_feed(sub_name: str) -> str:
    return f"reddit:{sub_name.lower()}"


class RedditCollector(BaseCollector):
    """Collects trending posts from programming subreddits."""

    def __init__(self, client_id: str, client_secret: str, user_agent: str) -> None:
        self._reddit = praw.Reddit(
            client_id=client_id,
            client_secret=client_secret,
            user_agent=user_agent,
        )

    _subreddits = SUBREDDITS
    _tolerate_errors = False

    @property
    def source_name(self) -> str:
        return "reddit"

    @retry(max_attempts=3, backoff=2.0)
    def collect(self) -> list[Mention]:
        """Fetch top posts from the past week across target subreddits."""
        mentions: list[Mention] = []

        for sub_name in self._subreddits:
            try:
                subreddit = self._reddit.subreddit(sub_name)
                for post in subreddit.top(time_filter="week", limit=POSTS_PER_SUBREDDIT):
                    name = extract_best_tech_name(post.title)
                    if not name:
                        continue
                    mention = make_mention(
                        source=self.source_name,
                        name=to_display_name(name),
                        url=post.url,
                        description=post.title,
                        stars=post.score,
                        score=float(post.score),
                        feed=sub_feed(sub_name),
                    )
                    if mention:
                        mentions.append(mention)
            except ResponseException as e:
                if e.response.status_code == 429:
                    raise RateLimitError(f"Reddit rate limit: {e}") from e
                if not self._tolerate_errors:
                    raise
                logger.warning("Reddit r/%s error: %s", sub_name, e)

        log_collected(logger, self.source_name, mentions)
        return mentions


class RedditTargetedCollector(RedditCollector):
    """Targeted subreddits. Runs apart from the general feeds with its own circuit breaker,
    and a missing or private subreddit is skipped instead of failing the run."""

    _subreddits = TARGETED_SUBREDDITS
    _tolerate_errors = True
