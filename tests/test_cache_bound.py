from __future__ import annotations

import asyncio
from collections.abc import Iterator
from typing import Any

import pytest

from api import cache


@pytest.fixture(autouse=True)
def _clean(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    cache._cache.clear()
    monkeypatch.setattr(cache, "MAX_ENTRIES", 5)
    yield
    cache._cache.clear()


def _clock(monkeypatch: pytest.MonkeyPatch, start: float = 1000.0) -> list[float]:
    now = [start]
    monkeypatch.setattr(cache.time, "time", lambda: now[0])
    return now


def test_size_never_exceeds_max() -> None:
    for i in range(20):
        cache._store(f"k{i}", 1000.0, i, cache.TTL)
        assert len(cache._cache) <= cache.MAX_ENTRIES


def test_expired_purged_before_live_evicted() -> None:
    for i in range(3):
        cache._store(f"old{i}", 0.0, i, cache.TTL)
    for i in range(2):
        cache._store(f"live{i}", 1000.0, i, cache.TTL)
    cache._store("new", 1000.0, "n", cache.TTL)
    assert set(cache._cache) == {"live0", "live1", "new"}


def test_oldest_evicted_when_all_live() -> None:
    for i in range(5):
        cache._store(f"k{i}", 1000.0 + i, i, cache.TTL)
    cache._store("new", 1005.0, "n", cache.TTL)
    assert "k0" not in cache._cache
    assert set(cache._cache) == {"k1", "k2", "k3", "k4", "new"}


def test_hit_within_ttl_and_recompute_after(monkeypatch: pytest.MonkeyPatch) -> None:
    now = _clock(monkeypatch)
    calls: list[int] = []

    @cache.cached
    async def f(q: str = "") -> object:
        calls.append(1)
        return {"q": q}

    first = asyncio.run(f(q="a"))
    now[0] += cache.TTL - 1
    assert asyncio.run(f(q="a")) is first
    assert len(calls) == 1
    now[0] += 2
    assert asyncio.run(f(q="a")) is not first
    assert len(calls) == 2


def test_content_ttl_respected_during_purge(monkeypatch: pytest.MonkeyPatch) -> None:
    now = _clock(monkeypatch)

    @cache.cached_content
    async def page() -> str:
        return "content"

    asyncio.run(page())
    key = next(iter(cache._cache))
    # Age 100s: past TTL (60) but inside CONTENT_TTL (300), so it must survive a purge.
    now[0] += 100
    for i in range(4):
        cache._store(f"k{i}", now[0], i, cache.TTL)
    cache._store("new", now[0], "n", cache.TTL)
    assert key not in cache._cache  # full of live entries: oldest evicted
    # Re-run with room for one more: purge keeps the content entry.
    cache._cache.clear()
    asyncio.run(page())
    now[0] += 100
    for i in range(3):
        cache._store(f"x{i}", now[0] - 70, i, cache.TTL)  # expired
    cache._store("y", now[0], 1, cache.TTL)
    cache._store("z", now[0], 1, cache.TTL)
    assert key in cache._cache
    assert not any(k.startswith("x") for k in cache._cache)
    # After CONTENT_TTL it is expired and gets purged.
    now[0] += 250
    for i in range(4):
        cache._store(f"n{i}", now[0], i, cache.TTL)
    assert key not in cache._cache


def test_10000_distinct_keys_stay_bounded(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cache, "MAX_ENTRIES", 500)

    @cache.cached
    async def search(q: str = "") -> Any:
        return q

    async def run() -> None:
        for i in range(10_000):
            assert await search(q=f"term-{i}") == f"term-{i}"
            assert len(cache._cache) <= 500

    asyncio.run(run())
    assert len(cache._cache) == 500
