"""Shared test fixtures.

Integration tests use a real Postgres when TEST_DATABASE_URL is set, e.g.
TEST_DATABASE_URL=postgresql://trendbyte:trendbyte@localhost:55432/trendbyte
Each test gets a fresh, migrated, throwaway database. Without the variable,
integration tests are skipped.
"""

from __future__ import annotations

import json
import os
import uuid
from collections.abc import Iterator
from pathlib import Path
from urllib.parse import urlparse, urlunparse

import psycopg
import pytest

from src.categorization.resolver import TechResolver, set_resolver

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


CATALOG_FIXTURES = Path(__file__).parent / "fixtures" / "catalog"


def curated_mapping() -> dict[str, str]:
    """alias -> canonical name for the curated catalog (same data migration 013 seeds)."""
    display = json.loads((CATALOG_FIXTURES / "display_names.json").read_text())
    known = json.loads((CATALOG_FIXTURES / "known_tech.json").read_text())
    aliases = json.loads((CATALOG_FIXTURES / "aliases.json").read_text())
    mapping: dict[str, str] = {}
    for alias, canonical in display.items():
        mapping.setdefault(alias.lower(), canonical)
        mapping.setdefault(canonical.lower(), canonical)
    for tech in known:
        mapping.setdefault(tech.lower(), display.get(tech.lower(), tech))
    for alias, target in aliases.items():
        mapping.setdefault(alias.lower(), display.get(target, target))
    return mapping


@pytest.fixture(autouse=True)
def tech_resolver() -> Iterator[TechResolver]:
    """Install a DB-free resolver holding the curated catalog for every test."""
    resolver = TechResolver.from_mapping(curated_mapping())
    set_resolver(resolver)
    yield resolver
    set_resolver(None)


@pytest.fixture(autouse=True)
def ner_no_model() -> Iterator[None]:
    """Serve NER from the alias ruler only; no registry lookups in unit tests."""
    from src.categorization import ner

    ner.set_model_source(lambda: None)
    yield
    ner.set_model_source(None)
