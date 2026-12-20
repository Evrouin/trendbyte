"""Tech name validity checks."""

from __future__ import annotations


def is_valid_tech_name(name: str) -> bool:
    from src.categorization.resolver import get_resolver

    cleaned = name.lower().strip()
    if len(cleaned) < 2:
        return False
    return get_resolver().is_valid(cleaned)


def is_valid_language(name: str) -> bool:
    cleaned = name.lower().strip()
    if len(cleaned) < 2:
        return False
    if cleaned.isdigit():
        return False
    return True
