"""Migrations 011-014: alias status, curated seed, review decisions."""

from pathlib import Path

import psycopg

from src.infra.migrate import MIGRATIONS_DIR, run_migrations


def _run(conn: psycopg.Connection, prefix: str) -> None:
    conn.execute(next(MIGRATIONS_DIR.glob(f"{prefix}_*.sql")).read_text())


def _migrate_to(url: str, last: int, tmp_path: Path) -> None:
    for f in MIGRATIONS_DIR.glob("*.sql"):
        if int(f.name.split("_")[0]) <= last:
            (tmp_path / f.name).write_text(f.read_text())
    run_migrations(url, tmp_path)


def test_fresh_db_has_curated_approved(db_url: str) -> None:
    with psycopg.connect(db_url) as conn:
        rows = dict(conn.execute("SELECT alias, status FROM tech_aliases").fetchall())
        assert rows["python"] == "approved"
        assert rows["golang"] == "approved"
        assert set(rows.values()) == {"approved"}
        canon = conn.execute(
            "SELECT tn.canonical_name FROM tech_aliases ta JOIN tech_names tn ON tn.id=ta.tech_id "
            "WHERE ta.alias='golang'"
        ).fetchone()
        assert canon is not None and canon[0] == "Go"


def test_migrations_011_to_014_idempotent(db_url: str) -> None:
    with psycopg.connect(db_url) as conn:
        before = conn.execute("SELECT COUNT(*) FROM tech_aliases").fetchone()
        for prefix in ("011", "012", "013", "014"):
            _run(conn, prefix)
        conn.commit()
        after = conn.execute("SELECT COUNT(*) FROM tech_aliases").fetchone()
        assert before is not None and after is not None
        # 014 adds systemd on a fresh DB the first time only
        assert after[0] == before[0]


def test_review_decisions_on_existing_catalog(empty_db_url: str, tmp_path: Path) -> None:
    _migrate_to(empty_db_url, 10, tmp_path)
    with psycopg.connect(empty_db_url) as conn:
        for name, source in [
            ("Makefile", "discovered"),
            ("privacy", "discovered"),
            ("Shell", "discovered"),
            ("Docker", "stackshare"),
            ("component", "stackshare"),
            ("Zed", "stackshare"),
            ("Curated", "manual"),
        ]:
            conn.execute("INSERT INTO tech_names (canonical_name) VALUES (%s)", (name,))
            conn.execute(
                "INSERT INTO tech_aliases (tech_id, alias, source) "
                "SELECT id, LOWER(canonical_name), %s FROM tech_names WHERE canonical_name=%s",
                (source, name),
            )
        conn.execute(
            "INSERT INTO predictions (name, confidence, signals, url) VALUES "
            "('Makefile', 0.5, '{}', ''), ('privacy', 0.5, '{}', ''), ('Python', 0.5, '{}', ''), ('Nonsense', 0.5, '{}', '')"
        )
        conn.commit()

    run_migrations(empty_db_url)

    with psycopg.connect(empty_db_url) as conn:
        status = dict(conn.execute("SELECT alias, status FROM tech_aliases").fetchall())
        assert status["makefile"] == "approved"
        assert status["privacy"] == "rejected"
        assert status["shell"] == "candidate"
        assert status["component"] == "rejected"
        assert status["zed"] == "candidate"
        assert status["curated"] == "approved"
        assert status["docker"] == "approved"  # promoted by the curated seed
        assert status["systemd"] == "approved"
        preds = dict(conn.execute("SELECT name, status FROM predictions").fetchall())
        assert preds == {
            "Makefile": "active",
            "privacy": "rejected",
            "Python": "active",
            "Nonsense": "rejected",
        }

        # a later review decision survives re-running 011 and 014
        conn.execute(
            "UPDATE tech_aliases SET status='approved', reviewed_at=NOW() WHERE alias='zed'"
        )
        _run(conn, "011")
        _run(conn, "014")
        conn.commit()
        row = conn.execute("SELECT status FROM tech_aliases WHERE alias='zed'").fetchone()
        assert row is not None and row[0] == "approved"


def test_status_constraint(db_url: str) -> None:
    import pytest

    with psycopg.connect(db_url) as conn, pytest.raises(psycopg.errors.CheckViolation):
        conn.execute("UPDATE tech_aliases SET status='bogus' WHERE alias='python'")
