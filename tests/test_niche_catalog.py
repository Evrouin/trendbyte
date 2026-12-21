"""Migration 031: niche catalog expansion and the Unreal duplicate merge."""

from pathlib import Path

import psycopg

from src.infra.migrate import MIGRATIONS_DIR, run_migrations

COMMON_WORDS = Path(__file__).resolve().parent.parent / "src" / "ml" / "data" / "common_words.txt"
MIGRATION = next(MIGRATIONS_DIR.glob("031_*.sql"))


def _migrate_to(url: str, last: int, tmp_path: Path) -> None:
    for f in MIGRATIONS_DIR.glob("*.sql"):
        if int(f.name.split("_")[0]) <= last:
            (tmp_path / f.name).write_text(f.read_text())
    run_migrations(url, tmp_path)


def _one(conn: psycopg.Connection, sql: str, params: tuple = ()) -> int:
    row = conn.execute(sql, params).fetchone()
    assert row is not None
    return int(row[0])


def test_applies_twice(db_url: str) -> None:
    with psycopg.connect(db_url) as conn:
        before = [
            _one(conn, f"SELECT COUNT(*) FROM {t}")
            for t in ("tech_names", "tech_aliases", "category_keywords", "tech_packages")
        ]
        conn.execute(MIGRATION.read_text())
        conn.commit()
        after = [
            _one(conn, f"SELECT COUNT(*) FROM {t}")
            for t in ("tech_names", "tech_aliases", "category_keywords", "tech_packages")
        ]
    assert before == after


def test_unreal_merge_repoints_rows(empty_db_url: str, tmp_path: Path) -> None:
    _migrate_to(empty_db_url, 29, tmp_path)
    with psycopg.connect(empty_db_url) as conn:
        dup = _one(conn, "SELECT id FROM tech_names WHERE canonical_name = 'unreal'")
        keep = _one(conn, "SELECT id FROM tech_names WHERE canonical_name = 'Unreal Engine'")
        m1 = _one(
            conn,
            "INSERT INTO mentions (source, name, url, description) "
            "VALUES ('hn', 'Unreal 5', 'u1', 'd') RETURNING id",
        )
        m2 = _one(
            conn,
            "INSERT INTO mentions (source, name, url, description) "
            "VALUES ('hn', 'Unreal 6', 'u2', 'd') RETURNING id",
        )
        conn.execute(
            "INSERT INTO mention_tech VALUES (%s, %s, 0.8, 'v'), (%s, %s, 0.5, 'v'), "
            "(%s, %s, 0.9, 'v')",
            (m1, dup, m1, keep, m2, dup),
        )
        for tid, mentions, per_source in (
            (dup, 2, '{"hn": 2}'),
            (keep, 3, '{"hn": 1, "reddit": 2}'),
        ):
            conn.execute(
                "INSERT INTO tech_daily_stats (tech_id, day, mentions, discussion_mentions, "
                "sources, per_source, first_seen) VALUES (%s, '2026-01-01', %s, %s, 1, %s, "
                "'2026-01-01')",
                (tid, mentions, mentions, per_source),
            )
        conn.execute(
            "INSERT INTO tech_daily_stats (tech_id, day, mentions, discussion_mentions, "
            "sources, per_source, first_seen) VALUES (%s, '2026-01-02', 1, 1, 1, '{}', "
            "'2026-01-02')",
            (dup,),
        )
        conn.execute(
            "INSERT INTO predictions (name, confidence, tech_id) VALUES ('unreal', 0.9, %s)",
            (dup,),
        )
        conn.execute(
            "INSERT INTO tech_signals_daily VALUES (%s, '2026-01-01', 'github', 10), "
            "(%s, '2026-01-01', 'github', 12)",
            (dup, keep),
        )
        conn.execute(
            "INSERT INTO category_suggestions (tech_id, confidence) VALUES (%s, 0.4)", (dup,)
        )
        conn.execute(
            "INSERT INTO tech_packages VALUES (%s, 'github', 'EpicGames/UnrealEngine')", (dup,)
        )
        conn.commit()

    run_migrations(empty_db_url)

    with psycopg.connect(empty_db_url) as conn:
        names = conn.execute(
            "SELECT id FROM tech_names WHERE LOWER(canonical_name) LIKE 'unreal%'"
        ).fetchall()
        assert names == [(keep,)]
        mt = dict(
            conn.execute(
                "SELECT mention_id, confidence FROM mention_tech WHERE tech_id = %s", (keep,)
            )
        )
        assert mt == {m1: 0.8, m2: 0.9}
        assert _one(conn, "SELECT COUNT(*) FROM mention_tech WHERE tech_id = %s", (dup,)) == 0
        days = conn.execute(
            "SELECT day::text, mentions, sources, per_source FROM tech_daily_stats "
            "WHERE tech_id = %s ORDER BY day",
            (keep,),
        ).fetchall()
        assert days == [
            ("2026-01-01", 5, 2, {"hn": 3, "reddit": 2}),
            ("2026-01-02", 1, 1, {}),
        ]
        assert _one(conn, "SELECT COUNT(*) FROM predictions WHERE tech_id = %s", (keep,)) == 1
        assert _one(conn, "SELECT value FROM tech_signals_daily WHERE tech_id = %s", (keep,)) == 12
        assert (
            _one(conn, "SELECT COUNT(*) FROM category_suggestions WHERE tech_id = %s", (keep,)) == 1
        )
        assert conn.execute(
            "SELECT package FROM tech_packages WHERE tech_id = %s AND ecosystem = 'github'", (keep,)
        ).fetchone() == ("EpicGames/UnrealEngine",)
        aliases = dict(
            conn.execute(
                "SELECT alias, status FROM tech_aliases WHERE tech_id = %s "
                "AND alias IN ('unreal', 'unreal engine', 'ue5', 'ue4')",
                (keep,),
            )
        )
        assert aliases == dict.fromkeys(("unreal", "unreal engine", "ue5", "ue4"), "approved")


def test_new_techs_are_categorised_with_approved_aliases(db_url: str) -> None:
    expected = {
        "Semgrep": "security",
        "WebAuthn": "security",
        "OpenSSL": "security",
        "raylib": "gaming",
        "Vulkan": "gaming",
        "Love2D": "gaming",
        "Three.js": "web",
        "ethers.js": "crypto",
        "OpenZeppelin": "crypto",
        "foundry-rs": "crypto",
    }
    with psycopg.connect(db_url) as conn:
        for tech, category in expected.items():
            row = conn.execute(
                "SELECT c.name, t.category_status FROM tech_names t "
                "JOIN categories c ON c.id = t.category_id WHERE t.canonical_name = %s",
                (tech,),
            ).fetchone()
            assert row == (category, "approved"), tech
            assert _one(
                conn,
                "SELECT COUNT(*) FROM tech_aliases ta JOIN tech_names t ON t.id = ta.tech_id "
                "WHERE t.canonical_name = %s AND ta.status = 'approved' AND ta.source = 'curated'",
                (tech,),
            ), tech
        for cat, count in (("security", 30), ("gaming", 25), ("crypto", 30)):
            assert (
                _one(
                    conn,
                    "SELECT COUNT(*) FROM tech_names t JOIN categories c ON c.id = t.category_id "
                    "WHERE c.name = %s AND t.category_status = 'approved'",
                    (cat,),
                )
                >= count
            )
        kw = conn.execute(
            "SELECT status FROM category_keywords ck JOIN categories c ON c.id = ck.category_id "
            "WHERE c.name = 'crypto' AND ck.keyword = 'foundry-rs'"
        ).fetchone()
        assert kw == ("approved",)
        assert (
            conn.execute(
                "SELECT 1 FROM category_keywords WHERE keyword = 'foundry' AND status = 'approved' "
                "AND category_id = (SELECT id FROM categories WHERE name = 'crypto')"
            ).fetchone()
            is None
        )
        assert _one(conn, "SELECT COUNT(*) FROM tech_names WHERE canonical_name = 'unreal'") == 0


def test_new_aliases_are_not_common_words(db_url: str) -> None:
    common = {w.strip().lower() for w in COMMON_WORDS.read_text().splitlines()}
    with psycopg.connect(db_url) as conn:
        aliases = [
            r[0] for r in conn.execute("SELECT alias FROM tech_aliases WHERE source = 'curated'")
        ]
    assert aliases
    assert not [a for a in aliases if a in common or len(a) < 2]
    assert "foundry" not in aliases and "anchor" not in aliases and "love" not in aliases


def test_rejected_alias_and_reviewed_category_untouched(empty_db_url: str, tmp_path: Path) -> None:
    _migrate_to(empty_db_url, 29, tmp_path)
    with psycopg.connect(empty_db_url) as conn:
        tool = _one(conn, "SELECT id FROM categories WHERE name = 'tools'")
        conn.execute(
            "INSERT INTO tech_names (canonical_name, category_id, category_status) "
            "VALUES ('Semgrep', %s, 'approved')",
            (tool,),
        )
        sid = _one(conn, "SELECT id FROM tech_names WHERE canonical_name = 'Semgrep'")
        conn.execute(
            "INSERT INTO tech_aliases (tech_id, alias, source, status) "
            "VALUES (%s, 'wazuh', 'manual', 'rejected')",
            (sid,),
        )
        conn.commit()
    run_migrations(empty_db_url)
    with psycopg.connect(empty_db_url) as conn:
        assert conn.execute(
            "SELECT status, tech_id FROM tech_aliases WHERE alias = 'wazuh'"
        ).fetchone() == ("rejected", sid)
        assert conn.execute(
            "SELECT category_id FROM tech_names WHERE id = %s", (sid,)
        ).fetchone() == (tool,)
        assert conn.execute(
            "SELECT status FROM tech_aliases WHERE alias = 'semgrep'"
        ).fetchone() == ("approved",)


def test_package_rows_reference_existing_techs(db_url: str) -> None:
    with psycopg.connect(db_url) as conn:
        assert (
            _one(
                conn,
                "SELECT COUNT(*) FROM tech_packages p LEFT JOIN tech_names t ON t.id = p.tech_id "
                "WHERE t.id IS NULL",
            )
            == 0
        )
        rows = dict(
            conn.execute(
                "SELECT t.canonical_name || '/' || p.ecosystem, p.package FROM tech_packages p "
                "JOIN tech_names t ON t.id = p.tech_id"
            ).fetchall()
        )
    assert rows["ethers.js/npm"] == "ethers"
    assert rows["Semgrep/pypi"] == "semgrep"
    assert rows["Godot/github"] == "godotengine/godot"
    assert rows["foundry-rs/github"] == "foundry-rs/foundry"
