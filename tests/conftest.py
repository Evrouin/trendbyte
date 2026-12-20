"""Shared test fixtures.

Integration tests use a real Postgres when TEST_DATABASE_URL is set, e.g.
TEST_DATABASE_URL=postgresql://trendbyte:trendbyte@localhost:55432/trendbyte
Each test gets a fresh, migrated, throwaway database. Without the variable,
integration tests are skipped.
"""

from __future__ import annotations

import os
import uuid
from collections.abc import Iterator
from urllib.parse import urlparse, urlunparse

import psycopg
import pytest

ADMIN_URL = os.environ.get("TEST_DATABASE_URL", "")


def _with_db(url: str, dbname: str) -> str:
    parts = urlparse(url)
    return urlunparse(parts._replace(path=f"/{dbname}"))


@pytest.fixture
def empty_db_url() -> Iterator[str]:
    """A fresh empty database, dropped after the test."""
    if not ADMIN_URL:
        pytest.skip("TEST_DATABASE_URL not set")
    host = urlparse(ADMIN_URL).hostname or ""
    if host not in ("localhost", "127.0.0.1"):
        pytest.fail("TEST_DATABASE_URL must point to a local database")
    name = f"tb_test_{uuid.uuid4().hex[:10]}"
    with psycopg.connect(ADMIN_URL, autocommit=True) as admin:
        admin.execute(f'CREATE DATABASE "{name}"')
    try:
        yield _with_db(ADMIN_URL, name)
    finally:
        with psycopg.connect(ADMIN_URL, autocommit=True) as admin:
            admin.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')


@pytest.fixture
def db_url(empty_db_url: str) -> str:
    """A fresh database with all migrations applied."""
    from src.infra.migrate import run_migrations

    run_migrations(empty_db_url)
    return empty_db_url
