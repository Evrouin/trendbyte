"""Tests for mention -> tech linking and mention kind."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime

import psycopg
import pytest

from src.features.linking import AliasIndex, extract_techs, link_mentions


@pytest.fixture
def conn(db_url: str) -> Iterator[psycopg.Connection]:
    with psycopg.connect(db_url) as c:
        yield c


def add_mention(
    conn: psycopg.Connection,
    source: str,
    name: str,
    description: str = "",
    url: str | None = None,
    when: datetime | None = None,
    score: float = 1.0,
    stars: int | None = None,
) -> int:
    row = conn.execute(
        "INSERT INTO mentions (source, name, url, description, score, stars, collected_at) "
        "VALUES (%s, %s, %s, %s, %s, %s, %s) RETURNING id",
        (
            source,
            name,
            url or f"https://x/{source}/{name}/{description}",
            description,
            score,
            stars,
            when or datetime(2026, 6, 1, 12, tzinfo=UTC),
        ),
    ).fetchone()
    assert row is not None
    return int(row[0])


def linked(conn: psycopg.Connection, mention_id: int) -> set[str]:
    rows = conn.execute(
        "SELECT tn.canonical_name FROM mention_tech mt JOIN tech_names tn ON tn.id = mt.tech_id "
        "WHERE mt.mention_id = %s",
        (mention_id,),
    ).fetchall()
    return {r[0] for r in rows}


def test_title_with_three_techs_links_three(conn: psycopg.Connection) -> None:
    mid = add_mention(conn, "hackernews", "Rust vs Go for Kubernetes operators")
    link_mentions(conn, [mid])
    assert linked(conn, mid) == {"Rust", "Go", "Kubernetes"}


def test_name_match_has_full_confidence_and_text_match_less(conn: psycopg.Connection) -> None:
    mid = add_mention(conn, "reddit", "Django", "Moving from Flask to Django")
    link_mentions(conn, [mid])
    conf = dict(
        conn.execute(
            "SELECT tn.canonical_name, mt.confidence FROM mention_tech mt "
            "JOIN tech_names tn ON tn.id = mt.tech_id WHERE mt.mention_id = %s",
            (mid,),
        ).fetchall()
    )
    assert conf["Django"] == 1.0
    assert 0 < conf["Flask"] < 1.0


def test_word_boundaries_and_ambiguous_case(conn: psycopg.Connection) -> None:
    mid = add_mention(conn, "reddit", "Nothing", "we will go to the rusty shed, reactor ok")
    link_mentions(conn, [mid])
    assert linked(conn, mid) == set()


def test_unapproved_aliases_are_ignored(conn: psycopg.Connection) -> None:
    conn.execute("UPDATE tech_aliases SET status = 'candidate' WHERE alias = 'kubernetes'")
    mid = add_mention(conn, "hackernews", "Kubernetes and Rust")
    link_mentions(conn, [mid])
    assert linked(conn, mid) == {"Rust"}


def test_repo_language_rows_flagged_and_name_linked_only(conn: psycopg.Connection) -> None:
    conn.execute(
        "UPDATE tech_names SET category_id = (SELECT id FROM categories WHERE name='languages') "
        "WHERE canonical_name IN ('Python', 'Go')"
    )
    lang = add_mention(conn, "github", "Python", "A Python web framework using Rust")
    nomatch = add_mention(conn, "github_trending", "Zig", "Fast database engine")
    real = add_mention(conn, "github", "Django", "Django web framework")
    hn = add_mention(conn, "hackernews", "Go", "Nothing about it")
    link_mentions(conn, [lang, nomatch, real, hn])
    kinds = dict(conn.execute("SELECT id, kind FROM mentions").fetchall())
    assert kinds == {
        lang: "repo_language",
        nomatch: "repo_language",
        real: "discussion",
        hn: "discussion",
    }
    assert linked(conn, lang) == {"Python"}


def test_link_is_idempotent(conn: psycopg.Connection) -> None:
    mid = add_mention(conn, "hackernews", "Rust vs Go for Kubernetes operators")
    first = link_mentions(conn, [mid])
    assert first == 3
    assert link_mentions(conn, [mid]) == 0
    assert conn.execute("SELECT COUNT(*) FROM mention_tech").fetchone() == (3,)


def test_empty_ids_is_noop(conn: psycopg.Connection) -> None:
    assert link_mentions(conn, []) == 0


def test_extract_techs_pure() -> None:
    idx = AliasIndex.from_rows([("rust", 1, True, False), ("c++", 2, False, False)])
    assert extract_techs("x", "C++ and rust", idx) == {2: 0.8}
    assert extract_techs("x", "C++ and Rust", idx) == {2: 0.8, 1: 0.5}


def test_migration_backfill_links_and_flags(empty_db_url: str) -> None:
    # Apply everything up to 016, add rows, then apply 017 and re-run it.
    import shutil
    import tempfile
    from pathlib import Path

    from src.infra.migrate import MIGRATIONS_DIR, run_migrations

    with tempfile.TemporaryDirectory() as d:
        for f in MIGRATIONS_DIR.glob("*.sql"):
            if int(f.name.split("_")[0]) <= 16:
                shutil.copy(f, d)
        run_migrations(empty_db_url, Path(d))
    with psycopg.connect(empty_db_url) as c:
        c.execute(
            "UPDATE tech_names SET category_id = (SELECT id FROM categories WHERE name='languages')"
            " WHERE canonical_name = 'Rust'"
        )
        for src, name, desc in [
            ("github", "Rust", "Some kubernetes tool"),
            ("github", "Django", "Django app"),
            ("github", "Flask", "A tool"),
            ("hackernews", "Kubernetes", "post"),
        ]:
            c.execute(
                "INSERT INTO mentions (source, name, url, description) VALUES (%s,%s,%s,%s)",
                (src, name, f"https://x/{name}", desc),
            )
        c.commit()
    run_migrations(empty_db_url)
    sql = (MIGRATIONS_DIR / "017_mention_tech_and_kind.sql").read_text()
    with psycopg.connect(empty_db_url) as c:
        c.execute(sql)  # idempotent re-run
        kinds = dict(c.execute("SELECT name, kind FROM mentions").fetchall())
        n_links = c.execute("SELECT COUNT(*) FROM mention_tech").fetchone()
        versions = c.execute("SELECT DISTINCT extractor_version FROM mention_tech").fetchall()
    assert kinds == {
        "Rust": "repo_language",
        "Django": "discussion",
        "Flask": "repo_language",
        "Kubernetes": "discussion",
    }
    assert n_links == (4,)
    assert versions == [("alias-backfill-v1",)]
