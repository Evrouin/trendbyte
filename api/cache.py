from __future__ import annotations

import functools
import time
from collections.abc import Callable
from typing import Any

# key -> (stored_at, value, ttl). Insertion order is age order, oldest first.
_cache: dict[str, tuple[float, Any, float]] = {}
TTL = 60
CONTENT_TTL = 300
MAX_ENTRIES = 500
_PLAIN = (str, int, float, bool, type(None))


def _key_args(kwargs: dict[str, Any]) -> dict[str, Any]:
    """Only request values (path/query params) form the key, never connections or repos."""
    return {k: v for k, v in sorted(kwargs.items()) if isinstance(v, _PLAIN)}


def _get(key: str, now: float) -> tuple[bool, Any]:
    entry = _cache.get(key)
    if entry is not None and now - entry[0] < entry[2]:
        return True, entry[1]
    return False, None


def _store(key: str, now: float, value: Any, ttl: float) -> None:
    """Insert an entry, keeping the cache at or below MAX_ENTRIES."""
    _cache.pop(key, None)  # a refreshed key becomes the newest entry
    if len(_cache) >= MAX_ENTRIES:
        for k in [k for k, (t, _, e) in _cache.items() if now - t >= e]:
            del _cache[k]
        while len(_cache) >= MAX_ENTRIES:
            del _cache[next(iter(_cache))]
    _cache[key] = (now, value, ttl)


def cached(fn: Callable[..., Any]) -> Callable[..., Any]:
    @functools.wraps(fn)
    async def wrapper(*args: Any, **kwargs: Any) -> Any:
        key = f"{fn.__module__}.{fn.__qualname__}:{_key_args(kwargs)}"
        now = time.time()
        hit, value = _get(key, now)
        if hit:
            return value
        result = await fn(*args, **kwargs)
        _store(key, now, result, TTL)
        return result

    return wrapper


def cached_content(fn: Callable[..., Any]) -> Callable[..., Any]:
    @functools.wraps(fn)
    async def wrapper(*args: Any, **kwargs: Any) -> Any:
        key = f"{fn.__module__}.{fn.__qualname__}"
        now = time.time()
        hit, value = _get(key, now)
        if hit:
            return value
        result = await fn(*args, **kwargs)
        _store(key, now, result, CONTENT_TTL)
        return result

    return wrapper
