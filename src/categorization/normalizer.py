"""Name normalization for cross-source deduplication."""

from __future__ import annotations

import re


def normalize(name: str) -> str:
    cleaned = re.sub(r"[^\w\s\-.]", "", name.strip().lower())
    cleaned = re.sub(r"\s+", "-", cleaned)
    from src.categorization.resolver import get_resolver

    result = get_resolver().resolve(cleaned)
    return result.lower() if result else cleaned
