"""App startup logs a failed DB pool init instead of hiding it."""

from __future__ import annotations

import asyncio
import importlib
import logging

import pytest

app_module = importlib.import_module("api.app")


def test_lifespan_logs_pool_failure(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    async def boom() -> None:
        raise RuntimeError("db down")

    async def noop() -> None:
        return None

    monkeypatch.setattr(app_module, "init_pool", boom)
    monkeypatch.setattr(app_module, "close_pool", noop)

    async def run() -> None:
        async with app_module.lifespan(app_module.FastAPI()):
            pass

    with caplog.at_level(logging.ERROR):
        asyncio.run(run())
    assert "Database pool init failed" in caplog.text
