"""GitHub trending repositories collector."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from github import Github, GithubException

from src.categorization.stopwords import is_valid_language
from src.collectors import BaseCollector, log_collected, make_mention
from src.infra.logger import Logger
from src.models import Mention
from src.utils import RateLimitError, retry

logger = Logger.get(__name__)

GENERAL_FEED = "github:new"
GENERAL_LIMIT = 30
# Targeted topic feeds; repos are bucketed by language like the general feed.
TOPICS = ["security", "game-engine", "blockchain"]
TOPIC_LIMIT = 15


def topic_feed(topic: str) -> str:
    return f"github:topic:{topic}"


class GitHubCollector(BaseCollector):
    """Collects trending repositories from GitHub."""

    def __init__(self, token: str) -> None:
        self._client = Github(token)

    @property
    def source_name(self) -> str:
        return "github"

    @retry(max_attempts=3, backoff=2.0)
    def collect(self) -> list[Mention]:
        """Fetch repositories created in the last 7 days, sorted by stars."""
        since = (datetime.now(UTC) - timedelta(days=7)).strftime("%Y-%m-%d")
        base = f"created:>{since} stars:>50"

        mentions = self._search(base, GENERAL_FEED, GENERAL_LIMIT)
        log_collected(logger, self.source_name, mentions)
        return mentions

    def _search(self, query: str, feed: str, limit: int) -> list[Mention]:
        logger.info("Collecting GitHub repos", extra={"query": query})
        try:
            repos = self._client.search_repositories(query=query, sort="stars", order="desc")
            found = list(repos[:limit])
        except GithubException as e:
            if e.status == 403:
                raise RateLimitError(f"GitHub rate limit: {e}") from e
            raise

        mentions: list[Mention] = []
        for repo in found:
            name = repo.language
            if not name or not is_valid_language(name):
                continue
            mention = make_mention(
                source=self.source_name,
                name=name,
                url=repo.html_url,
                description=repo.description or "",
                stars=repo.stargazers_count,
                forks=repo.forks_count,
                score=float(repo.stargazers_count),
                feed=feed,
            )
            if mention:
                mentions.append(mention)
        return mentions


class GitHubTopicsCollector(GitHubCollector):
    """Targeted topic feeds with the same recency and stars filters as the general feed."""

    def collect(self) -> list[Mention]:
        since = (datetime.now(UTC) - timedelta(days=7)).strftime("%Y-%m-%d")
        base = f"created:>{since} stars:>50"
        mentions: list[Mention] = []
        for topic in TOPICS:
            try:
                mentions.extend(
                    self._search(f"{base} topic:{topic}", topic_feed(topic), TOPIC_LIMIT)
                )
            except (GithubException, RateLimitError) as e:
                logger.warning("GitHub topic %s error: %s", topic, e)
                break  # search rate limit: the remaining topics would fail too
        log_collected(logger, self.source_name, mentions)
        return mentions
