"""The API pool must not use server-side prepared statements (generic-plan slowdowns)."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from api import database


def test_pool_disables_prepared_statements(db_url: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DATABASE_URL", db_url)
    monkeypatch.setenv("GITHUB_TOKEN", "dummy")
    from api.settings import get_settings

    get_settings.cache_clear()

    async def run() -> list[Any]:
        await database.init_pool()
        assert database.pool is not None
        try:
            async with database.pool.connection() as conn:
                assert conn.prepare_threshold is None
                # the same statement many times must never become a prepared statement
                for _ in range(10):
                    await conn.execute("SELECT 1")
                cur = await conn.execute("SELECT count(*) AS n FROM pg_prepared_statements")
                return await cur.fetchall()
        finally:
            await database.close_pool()

    rows = asyncio.run(run())
    assert rows[0]["n"] == 0
    get_settings.cache_clear()
