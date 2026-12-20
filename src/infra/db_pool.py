"""Process-wide synchronous psycopg connection pools, keyed by database URL.

Sync code (``asyncio.to_thread`` workers, CLI and pipeline scripts) borrows
connections here instead of opening a new TLS connection per call. Rows come
back as dicts.
"""

from __future__ import annotations

import atexit
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import psycopg
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool

from src.infra.config import Config

MAX_SIZE = 4

_pools: dict[str, ConnectionPool[psycopg.Connection[dict[str, Any]]]] = {}
_lock = threading.Lock()


def get_sync_pool(url: str | None = None) -> ConnectionPool[psycopg.Connection[dict[str, Any]]]:
    """Return the shared pool for ``url`` (default: ``DATABASE_URL``), creating it on first use."""
    resolved = url or Config.from_env().database_url
    with _lock:
        pool = _pools.get(resolved)
        if pool is None:
            pool = ConnectionPool(
                resolved,
                min_size=0,
                max_size=MAX_SIZE,
                kwargs={"row_factory": dict_row},
                open=True,
            )
            _pools[resolved] = pool
        return pool


@contextmanager
def sync_connection(url: str | None = None) -> Iterator[psycopg.Connection[dict[str, Any]]]:
    """Borrow a pooled connection; commits on success, rolls back on error."""
    with get_sync_pool(url).connection() as conn:
        yield conn


def close_sync_pools() -> None:
    """Close every pool. Safe to call repeatedly; a later get_sync_pool reopens."""
    with _lock:
        pools = list(_pools.values())
        _pools.clear()
    for pool in pools:
        pool.close()


# Pool worker threads are non-daemon-safe only when closed, so CLI scripts exit cleanly.
atexit.register(close_sync_pools)
