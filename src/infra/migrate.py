"""Migration runner — executes numbered SQL files in order."""

from __future__ import annotations

from pathlib import Path

import psycopg

from src.infra.config import Config
from src.infra.logger import Logger

Logger.setup()
logger = Logger.get(__name__)

MIGRATIONS_DIR = Path(__file__).resolve().parents[2] / "migrations"


def get_applied(conn: psycopg.Connection) -> set[int]:
    """Get set of already-applied migration versions."""
    conn.execute(
        "CREATE TABLE IF NOT EXISTS schema_migrations ("
        "version INTEGER PRIMARY KEY, "
        "name VARCHAR(255) NOT NULL, "
        "applied_at TIMESTAMPTZ DEFAULT NOW())"
    )
    conn.commit()
    rows = conn.execute("SELECT version FROM schema_migrations").fetchall()
    return {row[0] for row in rows}


def migration_files(directory: Path = MIGRATIONS_DIR) -> list[Path]:
    """Return migration files in version order. Fails if none are found."""
    files = sorted(directory.glob("*.sql"))
    if not files:
        raise FileNotFoundError(f"No migration files found in {directory}")
    return files


def run_migrations(database_url: str, directory: Path = MIGRATIONS_DIR) -> list[str]:
    """Apply pending migrations. Returns the names of files applied."""
    files = migration_files(directory)
    applied_now: list[str] = []
    with psycopg.connect(database_url) as conn:
        applied = get_applied(conn)
        for f in files:
            version = int(f.name.split("_")[0])
            if version in applied:
                continue
            logger.info("Applying migration: %s", f.name)
            conn.execute(f.read_text())
            conn.execute(
                "INSERT INTO schema_migrations (version, name) VALUES (%s, %s)",
                (version, f.name),
            )
            conn.commit()
            applied_now.append(f.name)
    logger.info("Migrations complete (%d applied)", len(applied_now))
    return applied_now


def migrate() -> None:
    """Run all pending migrations against the configured database."""
    run_migrations(Config.from_env().database_url)


if __name__ == "__main__":
    migrate()
