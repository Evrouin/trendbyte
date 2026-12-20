"""Tests for the migration runner."""

from pathlib import Path

import psycopg
import pytest

from src.infra.migrate import MIGRATIONS_DIR, migration_files, run_migrations


def test_migrations_dir_points_at_repo_migrations() -> None:
    assert MIGRATIONS_DIR.is_dir()
    assert (MIGRATIONS_DIR / "000_create_schema_migrations.sql").exists()


def test_migration_files_sorted_by_version() -> None:
    versions = [int(f.name.split("_")[0]) for f in migration_files()]
    assert versions == sorted(versions)
    assert len(versions) == len(set(versions)), "duplicate migration version numbers"


def test_migration_files_fails_on_empty_dir(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        migration_files(tmp_path)


def test_run_migrations_applies_all_then_nothing(empty_db_url: str) -> None:
    first = run_migrations(empty_db_url)
    assert len(first) == len(migration_files())
    assert run_migrations(empty_db_url) == []
    with psycopg.connect(empty_db_url) as conn:
        count = conn.execute("SELECT COUNT(*) FROM schema_migrations").fetchone()
    assert count is not None and count[0] == len(first)


def test_migrations_008_to_010_are_idempotent(empty_db_url: str) -> None:
    run_migrations(empty_db_url)
    with psycopg.connect(empty_db_url) as conn:
        for f in migration_files():
            if int(f.name.split("_")[0]) in (8, 9, 10):
                conn.execute(f.read_text())
        conn.commit()
