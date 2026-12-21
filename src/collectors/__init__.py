"""Abstract base class for all data collectors."""

from __future__ import annotations

import html
import re
from abc import ABC, abstractmethod
from collections import Counter
from typing import Any

from src.models import Mention


class BaseCollector(ABC):
    """Interface that all data source collectors must implement."""

    @abstractmethod
    def collect(self) -> list[Mention]:
        """Fetch and return normalized mentions from the source."""
        ...

    @property
    @abstractmethod
    def source_name(self) -> str:
        """Return the identifier for this data source."""
        ...


_TAG_RE = re.compile(r"<[^>]*>")
_DANGLING_TAG_RE = re.compile(r"<[^>]*$")
_WS_RE = re.compile(r"\s+")
_BAD_NAME_CHARS = frozenset('<>&"')


def clean_text(value: str | None) -> str:
    """Unescape HTML entities, strip tags and trailing tag fragments, collapse whitespace."""
    if not value:
        return ""
    text = html.unescape(value)
    text = _TAG_RE.sub(" ", text)
    text = _DANGLING_TAG_RE.sub("", text)
    return _WS_RE.sub(" ", text).strip()


def clean_name(value: str | None) -> str | None:
    """Return a cleaned tech name, or None if it still contains HTML-like characters."""
    name = clean_text(value)
    if not name or any(ch in _BAD_NAME_CHARS for ch in name):
        return None
    return name


def make_mention(
    *,
    source: str,
    name: str | None,
    url: str,
    description: str | None,
    stars: int | None = None,
    forks: int | None = None,
    score: float = 0.0,
    feed: str | None = None,
) -> Mention | None:
    """Build a Mention with a cleaned name/description and non-negative stars/score.

    Returns None when the name is empty or still contains HTML after cleaning.
    """
    cleaned = clean_name(name)
    if cleaned is None:
        return None
    return Mention(
        source=source,
        name=cleaned,
        url=url,
        description=clean_text(description),
        stars=None if stars is None else max(0, int(stars)),
        forks=forks,
        score=max(0.0, float(score)),
        feed=feed,
    )


def log_collected(log: Any, source: str, mentions: list[Mention]) -> None:
    """Log the mention total for a source plus the count per feed."""
    per_feed = Counter(m.feed or f"{source}:default" for m in mentions)
    log.info(
        "Collected %d mentions from %s", len(mentions), source, extra={"feeds": dict(per_feed)}
    )
    for feed, n in sorted(per_feed.items()):
        log.info("Feed %s: %d mentions", feed, n)
