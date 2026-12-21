"""Tests for migrations 027 (tech_packages) and 028 (tech_signals_daily)."""

from __future__ import annotations

from pathlib import Path

import psycopg
import pytest

MIGRATION = Path("migrations/027_tech_packages.sql")


@pytest.fixture
def conn(db_url: str):  # type: ignore[no-untyped-def]
    with psycopg.connect(db_url) as c:
        yield c


def mapping(conn: psycopg.Connection) -> dict[tuple[str, str], str]:
    rows = conn.execute(
        "SELECT t.canonical_name, p.ecosystem, p.package FROM tech_packages p "
        "JOIN tech_names t ON t.id = p.tech_id"
    ).fetchall()
    return {(n, e): p for n, e, p in rows}


def test_seed_maps_known_techs(conn: psycopg.Connection) -> None:
    m = mapping(conn)
    assert m[("React", "npm")] == "react"
    assert m[("Vue", "npm")] == "vue"
    assert m[("Next.js", "npm")] == "next"
    assert m[("Angular", "npm")] == "@angular/core"
    assert m[("PyTorch", "pypi")] == "torch"
    assert m[("PyTorch", "github")] == "pytorch/pytorch"
    assert m[("Bun", "github")] == "oven-sh/bun"
    assert m[("Rust", "github")] == "rust-lang/rust"
    assert 60 <= len(m) <= 260
    assert {e for _, e in m} == {"npm", "pypi", "github"}


def test_seed_is_idempotent_and_skips_missing_techs(conn: psycopg.Connection) -> None:
    before = mapping(conn)
    conn.execute(MIGRATION.read_text())
    assert mapping(conn) == before
    conn.execute("DELETE FROM tech_names WHERE canonical_name = 'Bun'")
    conn.execute(MIGRATION.read_text())  # must not fail for a tech missing from the catalog
    assert ("Bun", "github") not in mapping(conn)


def test_ecosystem_is_constrained(conn: psycopg.Connection) -> None:
    tech = conn.execute("SELECT id FROM tech_names LIMIT 1").fetchone()
    assert tech is not None
    for table, cols in (
        ("tech_packages", "(tech_id, ecosystem, package) VALUES (%s, 'cargo', 'x')"),
        (
            "tech_signals_daily",
            "(tech_id, day, ecosystem, value) VALUES (%s, '2026-01-01', 'cargo', 1)",
        ),
    ):
        with pytest.raises(psycopg.errors.CheckViolation):
            conn.execute(f"INSERT INTO {table} {cols}", (tech[0],))
        conn.rollback()


def test_no_unambiguous_name_collisions(conn: psycopg.Connection) -> None:
    packages = list(mapping(conn).items())
    seen: dict[tuple[str, str], str] = {}
    for (name, eco), pkg in packages:
        assert seen.setdefault((eco, pkg.lower()), name) == name  # one tech per package
