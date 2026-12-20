"""Cleanup and write-time dedupe: history is kept, same-day repeats are removed."""

from __future__ import annotations

import psycopg

from src.gateway import DatabaseGateway
from src.models import Mention
from src.pipeline.cleanup import DataCleaner

DAY_DUP = (
    "INSERT INTO mentions (source, name, url, collected_at) "
    "VALUES ('github', 'Rust', 'http://x', %s)"
)


def _mention() -> Mention:
    return Mention(source="github", name="Rust", url="http://x", description="d")


def _count(url: str, table: str = "mentions") -> int:
    with psycopg.connect(url) as c:
        row = c.execute(f"SELECT COUNT(*) FROM {table}").fetchone()  # noqa: S608
    assert row is not None
    return int(row[0])


def test_save_mentions_same_day_dedupes(db_url: str) -> None:
    db = DatabaseGateway(db_url)
    assert db.save_mentions([_mention()]) == 1
    assert db.save_mentions([_mention()]) == 0
    assert _count(db_url) == 1


def test_save_mentions_next_day_kept(db_url: str) -> None:
    with psycopg.connect(db_url) as c:
        c.execute(DAY_DUP, ("2024-01-01T10:00:00Z",))
        c.commit()
    DatabaseGateway(db_url).save_mentions([_mention()])
    assert _count(db_url) == 2


def test_cleanup_merges_same_day_only(empty_db_url: str) -> None:
    from src.infra.migrate import run_migrations

    run_migrations(empty_db_url)
    with psycopg.connect(empty_db_url) as c:
        c.execute("DROP INDEX idx_mentions_source_url_name_day")
        for ts in ("2024-01-01T01:00:00Z", "2024-01-01T09:00:00Z", "2024-01-02T01:00:00Z"):
            c.execute(DAY_DUP, (ts,))
        c.commit()
    summary = DataCleaner(empty_db_url).run()
    assert summary["mentions_merged"] == 1
    assert _count(empty_db_url) == 2


def test_cleanup_keeps_predictions_across_days(db_url: str) -> None:
    with psycopg.connect(db_url) as c:
        for ts in ("2024-01-01", "2024-02-01", "2024-03-01"):
            c.execute(
                "INSERT INTO predictions (name, confidence, predicted_at) "
                "VALUES ('Rust', 0.9, %s)",
                (ts,),
            )
        c.commit()
    summary = DataCleaner(db_url).run()
    assert "predictions_deduped" not in summary
    assert _count(db_url, "predictions") == 3


def test_save_mentions_keeps_each_tech_on_same_post(db_url: str) -> None:
    db = DatabaseGateway(db_url)
    rust = Mention(source="hackernews", name="Rust", url="http://p", description="Rust vs Zig")
    zig = Mention(source="hackernews", name="Zig", url="http://p", description="Rust vs Zig")
    assert db.save_mentions([rust, zig]) == 2
    assert _count(db_url) == 2


def test_migration_015_removes_existing_same_day_duplicates(empty_db_url: str) -> None:
    from src.infra.migrate import MIGRATIONS_DIR, run_migrations

    run_migrations(empty_db_url)
    with psycopg.connect(empty_db_url) as c:
        c.execute("DROP INDEX idx_mentions_source_url_name_day")
        rows = [
            ("Rust", "2024-01-01T01:00:00Z"),
            ("Rust", "2024-01-01T09:00:00Z"),
            ("rust", "2024-01-01T10:00:00Z"),
            ("Zig", "2024-01-01T09:00:00Z"),
            ("Rust", "2024-01-02T01:00:00Z"),
        ]
        for name, ts in rows:
            c.execute(
                "INSERT INTO mentions (source, name, url, collected_at) "
                "VALUES ('hackernews', %s, 'http://p', %s)",
                (name, ts),
            )
        c.commit()
        c.execute((MIGRATIONS_DIR / "015_mentions_daily_unique.sql").read_text())
        c.commit()
        kept = c.execute(
            "SELECT name, collected_at::date::text FROM mentions ORDER BY collected_at, name"
        ).fetchall()
    assert kept == [("Rust", "2024-01-01"), ("Zig", "2024-01-01"), ("Rust", "2024-01-02")]


def test_cleanup_rejects_unapproved_predictions_without_deleting(db_url: str) -> None:
    with psycopg.connect(db_url) as c:
        for name in ("Rust", "house"):
            c.execute(
                "INSERT INTO predictions (name, confidence, predicted_at) "
                "VALUES (%s, 0.4, '2024-01-01')",
                (name,),
            )
        c.commit()
    summary = DataCleaner(db_url).run()
    assert summary["predictions_rejected"] == 1
    with psycopg.connect(db_url) as c:
        rows = dict(c.execute("SELECT name, status FROM predictions").fetchall())
    assert rows == {"Rust": "active", "house": "rejected"}
