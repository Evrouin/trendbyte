"""Canonical display names, resolved from the approved catalog."""

from __future__ import annotations


def to_display_name(name: str) -> str:
    from src.categorization.resolver import get_resolver

    result = get_resolver().resolve(name)
    if result is not None:
        return result
    return name
