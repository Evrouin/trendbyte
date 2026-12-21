"""Migration 032 moves trend rows without an approved alias into trends_archive."""

from __future__ import annotations

from pathlib import Path

import psycopg

from src.infra.migrate import MIGRATIONS_DIR, run_migrations


def _tech(c: psycopg.Connection, name: str, status: str = "approved") -> None:
    row = c.execute(
        "INSERT INTO tech_names (canonical_name) VALUES (%s) RETURNING id", (name,)
    ).fetchone()
    assert row
    c.execute(
        "INSERT INTO tech_aliases (tech_id, alias, status) VALUES (%s, %s, %s)",
        (row[0], name.lower(), status),
    )


def _migrate_to(url: str, last: int, tmp_path: Path) -> None:
    for f in MIGRATIONS_DIR.glob("*.sql"):
        if int(f.name.split("_")[0]) <= last:
            (tmp_path / f.name).write_text(f.read_text())
    run_migrations(url, tmp_path)


def test_migration_032_archives_junk_and_is_idempotent(empty_db_url: str, tmp_path: Path) -> None:
    _migrate_to(empty_db_url, 31, tmp_path)
    path = MIGRATIONS_DIR / "032_archive_dirty_trends.sql"
    with psycopg.connect(empty_db_url) as c:
        _tech(c, "Keeper")
        _tech(c, "Candid", status="candidate")
        for name, version in (
            ("Keeper", 1),
            ("keeper", 2),
            ("Candid", 2),
            ("3rd", 1),
            ("3rd", 2),
            ("Zzz Unknown", 1),
        ):
            c.execute(
                "INSERT INTO trends (name, mentions, score, score_version, details) "
                "VALUES (%s, 2, 3, %s, '{\"a\": 1}')",
                (name, version),
            )
        c.commit()
    with psycopg.connect(empty_db_url) as c:
        c.execute(path.read_text())
        c.commit()
        kept = sorted(r[0] for r in c.execute("SELECT name FROM trends").fetchall())
        archived = c.execute(
            "SELECT name, score_version, archive_reason, archived_at IS NOT NULL, details "
            "FROM trends_archive ORDER BY name, score_version"
        ).fetchall()
        assert kept == ["Keeper", "keeper"]
        assert archived == [
            ("3rd", 1, "no approved alias", True, {"a": 1}),
            ("3rd", 2, "no approved alias", True, {"a": 1}),
            ("Candid", 2, "no approved alias", True, {"a": 1}),
            ("Zzz Unknown", 1, "no approved alias", True, {"a": 1}),
        ]
        c.execute(path.read_text())
        c.commit()
        assert c.execute("SELECT COUNT(*) FROM trends").fetchone() == (2,)
        assert c.execute("SELECT COUNT(*) FROM trends_archive").fetchone() == (4,)
