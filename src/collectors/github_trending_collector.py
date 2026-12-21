"""GitHub Trending collector: scrapes https://github.com/trending (no auth required)."""

from __future__ import annotations

import re
from dataclasses import dataclass
from html.parser import HTMLParser

import requests

from src.categorization.display_names import to_display_name
from src.categorization.stopwords import is_valid_tech_name
from src.collectors import BaseCollector, clean_text, log_collected, make_mention
from src.infra.logger import Logger
from src.models import Mention
from src.utils import RateLimitError, retry

logger = Logger.get(__name__)

TRENDING_URL = "https://github.com/trending"
MAX_REPOS = 30
FEED = "github_trending:daily"
_STARS_TODAY_RE = re.compile(r"([\d,.]+\s*[kKmM]?)\s+stars?\s+(?:today|this week|this month)")


@dataclass
class TrendingRepo:
    full_name: str = ""
    description: str = ""
    language: str = ""
    stars: int = 0
    stars_today: int = 0

    @property
    def url(self) -> str:
        return f"https://github.com/{self.full_name}"


def _parse_count(raw: str) -> int:
    """Parse '1,241', '1.2k' or '3m' into an int; returns 0 when unparseable."""
    text = raw.strip().lower().replace(",", "").replace(" ", "")
    mult = 1
    if text.endswith("k"):
        mult, text = 1_000, text[:-1]
    elif text.endswith("m"):
        mult, text = 1_000_000, text[:-1]
    try:
        return int(float(text) * mult)
    except ValueError:
        return 0


class _TrendingParser(HTMLParser):
    """Extracts repo cards (`<article class="Box-row">`) from the trending page."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.repos: list[TrendingRepo] = []
        self._repo: TrendingRepo | None = None
        self._article_depth = 0
        self._in_h2 = False
        self._in_desc = False
        self._in_lang = False
        self._in_stars = False
        self._desc: list[str] = []
        self._lang: list[str] = []
        self._stars: list[str] = []
        self._text: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        a = dict(attrs)
        if tag == "article" and "Box-row" in (a.get("class") or "").split():
            self._repo = TrendingRepo()
            self._article_depth = 1
            self._desc, self._lang, self._stars, self._text = [], [], [], []
            return
        if self._repo is None:
            return
        if tag == "article":
            self._article_depth += 1
        href = a.get("href") or ""
        if tag == "h2":
            self._in_h2 = True
        elif tag == "a" and self._in_h2 and not self._repo.full_name:
            parts = [p for p in href.split("/") if p]
            if len(parts) == 2:
                self._repo.full_name = "/".join(parts)
        elif tag == "a" and href.endswith("/stargazers"):
            self._in_stars = True
        elif tag == "p":
            self._in_desc = True
        elif tag == "span" and a.get("itemprop") == "programmingLanguage":
            self._in_lang = True

    def handle_endtag(self, tag: str) -> None:
        if self._repo is None:
            return
        if tag == "h2":
            self._in_h2 = False
        elif tag == "p":
            self._in_desc = False
        elif tag == "span":
            self._in_lang = False
        elif tag == "a":
            self._in_stars = False
        elif tag == "article":
            self._article_depth -= 1
            if self._article_depth == 0:
                self._finish()

    def handle_data(self, data: str) -> None:
        if self._repo is None:
            return
        self._text.append(data)
        if self._in_desc:
            self._desc.append(data)
        if self._in_lang:
            self._lang.append(data)
        if self._in_stars:
            self._stars.append(data)

    def _finish(self) -> None:
        repo = self._repo
        self._repo = None
        if repo is None or not repo.full_name:
            return
        repo.description = clean_text("".join(self._desc))
        repo.language = clean_text("".join(self._lang))
        repo.stars = _parse_count("".join(self._stars))
        match = _STARS_TODAY_RE.search(" ".join("".join(self._text).split()))
        repo.stars_today = _parse_count(match.group(1)) if match else 0
        self.repos.append(repo)


def parse_trending(html_text: str) -> list[TrendingRepo]:
    """Parse the trending page HTML into repo records."""
    parser = _TrendingParser()
    parser.feed(html_text)
    parser.close()
    return parser.repos


class GithubTrendingCollector(BaseCollector):
    """Collects the repos trending today on github.com/trending."""

    @property
    def source_name(self) -> str:
        return "github_trending"

    @retry(max_attempts=3, backoff=2.0)
    def collect(self) -> list[Mention]:
        """Fetch the daily trending page; one mention per repo with a valid language."""
        response = requests.get(
            TRENDING_URL,
            params={"since": "daily"},
            headers={"Accept": "text/html", "User-Agent": "trendbyte/1.0"},
            timeout=10,
        )
        if response.status_code == 429:
            raise RateLimitError("GitHub Trending rate limit")
        response.raise_for_status()

        repos = parse_trending(response.text)
        if not repos:
            raise ValueError("GitHub Trending page contained no repos (markup changed?)")

        mentions: list[Mention] = []
        for repo in repos[:MAX_REPOS]:
            if not repo.language or not is_valid_tech_name(repo.language):
                continue
            mention = make_mention(
                source=self.source_name,
                name=to_display_name(repo.language),
                url=repo.url,
                description=repo.description or repo.full_name,
                stars=repo.stars,
                score=float(repo.stars_today),
                feed=FEED,
            )
            if mention:
                mentions.append(mention)

        log_collected(logger, self.source_name, mentions)
        return mentions
