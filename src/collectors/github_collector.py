"""GitHub trending repositories collector."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from github import Github, GithubException

from src.categorization.stopwords import is_valid_language
from src.collectors import BaseCollector, make_mention
from src.infra.logger import Logger
from src.models import Mention
from src.utils import RateLimitError, retry

logger = Logger.get(__name__)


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
        query = f"created:>{since} stars:>50"

        logger.info("Collecting GitHub repos", extra={"query": query})

        try:
            repos = self._client.search_repositories(query=query, sort="stars", order="desc")
        except GithubException as e:
            if e.status == 403:
                raise RateLimitError(f"GitHub rate limit: {e}") from e
            raise

        mentions: list[Mention] = []
        for repo in repos[:30]:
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
            )
            if mention:
                mentions.append(mention)

        logger.info("Collected %d mentions from %s", len(mentions), self.source_name)
        return mentions
