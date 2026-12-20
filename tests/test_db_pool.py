"""Tests for the shared synchronous connection pool."""

from __future__ import annotations

from collections.abc import Iterator

import pytest

from src.analysis.correlation import find_correlations
from src.infra import db_pool
from src.infra.db_pool import close_sync_pools, get_sync_pool, sync_connection


@pytest.fixture(autouse=True)
def clean_pools() -> Iterator[None]:
    close_sync_pools()
    yield
    close_sync_pools()


def test_pool_is_reused_for_same_url(db_url: str) -> None:
    assert get_sync_pool(db_url) is get_sync_pool(db_url)
    with sync_connection(db_url) as first:
        first.execute("SELECT 1")
    with sync_connection(db_url) as second:
        assert second is first  # the connection was returned and reused
    assert get_sync_pool(db_url).get_stats()["connections_num"] == 1


def test_pools_are_isolated_per_url(db_url: str) -> None:
    other = f"{db_url}?application_name=other"
    assert get_sync_pool(db_url) is not get_sync_pool(other)
    with sync_connection(db_url) as a, sync_connection(other) as b:
        assert a is not b
        assert b.execute("SHOW application_name").fetchone() == {"application_name": "other"}
    close_sync_pools()
    assert get_sync_pool(other).closed is False


def test_rows_are_dicts(db_url: str) -> None:
    with sync_connection(db_url) as conn:
        assert conn.execute("SELECT 1 AS one").fetchone() == {"one": 1}


def test_close_drops_pools_and_allows_reopen(db_url: str) -> None:
    pool = get_sync_pool(db_url)
    close_sync_pools()
    assert pool.closed
    assert db_pool._pools == {}
    with sync_connection(db_url) as conn:
        assert conn.execute("SELECT 1 AS one").fetchone() == {"one": 1}
    close_sync_pools()
    close_sync_pools()  # idempotent


def test_default_url_comes_from_env(db_url: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DATABASE_URL", db_url)
    monkeypatch.setenv("GITHUB_TOKEN", "dummy")
    assert get_sync_pool() is get_sync_pool(db_url)


def test_find_correlations_uses_pool(db_url: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DATABASE_URL", db_url)
    monkeypatch.setenv("GITHUB_TOKEN", "dummy")
    assert find_correlations() == []
    assert find_correlations() == []
    assert get_sync_pool(db_url).get_stats()["connections_num"] == 1
