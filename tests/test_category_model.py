"""Reviewed category labels (021), suggestions (022), category model and serving."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import psycopg
import pytest

from src.analysis import classifier
from src.categorization.categorizer import Categorizer
from src.infra.migrate import MIGRATIONS_DIR
from src.ml.category_model import MODEL_NAME, suggest_categories, train_category
from src.ml.registry import ModelRegistry

PROBES = {
    "Unity": "gaming",
    "Solidity": "crypto",
    "OWASP": "security",
    "PostgreSQL": "databases",
    "React": "web",
    "PyTorch": "ai",
    "Kubernetes": "devops",
}
CATEGORIES = {
    "ai",
    "web",
    "devops",
    "languages",
    "databases",
    "security",
    "mobile",
    "gaming",
    "crypto",
    "tools",
}


def _tech_category(conn: psycopg.Connection, name: str) -> str | None:
    row = conn.execute(
        "SELECT c.name FROM tech_names t LEFT JOIN categories c ON c.id = t.category_id "
        "WHERE LOWER(t.canonical_name) = LOWER(%s)",
        (name,),
    ).fetchone()
    return row[0] if row else None


def test_reviewed_categories_seeded(db_url: str) -> None:
    with psycopg.connect(db_url) as conn:
        for name, category in PROBES.items():
            assert _tech_category(conn, name) == category, name
        counts = dict(
            conn.execute(
                "SELECT c.name, COUNT(*) FROM tech_names t JOIN categories c ON c.id=t.category_id "
                "WHERE t.category_status='approved' GROUP BY c.name"
            ).fetchall()
        )
        assert set(counts) == CATEGORIES
        assert counts["languages"] / sum(counts.values()) < 0.25
        unreviewed = conn.execute(
            "SELECT COUNT(*) FROM tech_names WHERE category_status IS NULL AND category_id IS NOT NULL"
        ).fetchone()
        assert unreviewed == (0,)


def test_approved_keywords_drive_categorizer(db_url: str) -> None:
    with psycopg.connect(db_url, row_factory=psycopg.rows.dict_row) as conn:  # type: ignore[arg-type]
        conn.execute(
            "INSERT INTO category_keywords (category_id, keyword) "
            "SELECT id, 'limerick' FROM categories WHERE name='languages'"
        )
        conn.execute(
            "INSERT INTO category_keywords (category_id, keyword) "
            "SELECT id, 'unity' FROM categories WHERE name='languages' ON CONFLICT DO NOTHING"
        )
        conn.commit()
        cat = Categorizer(conn)
        assert cat.categorize("unity") == ["gaming"]
        assert cat.categorize("owasp") == ["security"]
        assert cat.categorize("golang") == ["languages"]
        assert cat.categorize("limerick") == ["other"]  # legacy keyword is ignored


def test_migration_021_022_apply_twice(db_url: str) -> None:
    with psycopg.connect(db_url) as conn:
        before = conn.execute(
            "SELECT (SELECT COUNT(*) FROM tech_names), (SELECT COUNT(*) FROM tech_aliases),"
            " (SELECT COUNT(*) FROM category_keywords),"
            " (SELECT COUNT(*) FROM category_keywords WHERE status='approved')"
        ).fetchone()
        for prefix in ("021", "022"):
            conn.execute(next(MIGRATIONS_DIR.glob(f"{prefix}_*.sql")).read_text())
            conn.commit()
        after = conn.execute(
            "SELECT (SELECT COUNT(*) FROM tech_names), (SELECT COUNT(*) FROM tech_aliases),"
            " (SELECT COUNT(*) FROM category_keywords),"
            " (SELECT COUNT(*) FROM category_keywords WHERE status='approved')"
        ).fetchone()
        assert before == after
        assert before is not None and before[3] > 150


def test_legacy_keywords_kept_on_existing_data(empty_db_url: str, tmp_path: Path) -> None:
    from src.infra.migrate import run_migrations

    for f in MIGRATIONS_DIR.glob("*.sql"):
        if int(f.name.split("_")[0]) <= 20:
            (tmp_path / f.name).write_text(f.read_text())
    run_migrations(empty_db_url, tmp_path)
    with psycopg.connect(empty_db_url) as conn:
        conn.execute(
            "INSERT INTO category_keywords (category_id, keyword) "
            "SELECT id, 'canada' FROM categories WHERE name='languages'"
        )
        conn.commit()
        legacy = conn.execute("SELECT COUNT(*) FROM category_keywords").fetchone()
    run_migrations(empty_db_url)
    with psycopg.connect(empty_db_url) as conn:
        row = conn.execute("SELECT status FROM category_keywords WHERE keyword='canada'").fetchone()
        assert row == ("legacy",)
        total = conn.execute("SELECT COUNT(*) FROM category_keywords").fetchone()
        assert legacy is not None and total is not None and total[0] > legacy[0]


@pytest.fixture
def served_db(db_url: str, monkeypatch: pytest.MonkeyPatch) -> Iterator[str]:
    monkeypatch.setenv("DATABASE_URL", db_url)
    classifier.clear_cache()
    yield db_url
    classifier.clear_cache()


def test_train_and_probe(served_db: str) -> None:
    result = train_category(served_db)
    assert result["promoted"] is True
    assert result["macro_f1"] > result["baseline_macro_f1"]
    assert result["confusion_matrix"]["labels"]
    assert set(result["per_class"]) <= CATEGORIES
    assert ModelRegistry(served_db).active_version(MODEL_NAME) == result["version"]

    for name, category in PROBES.items():
        assert classifier.predict(name.lower()) == category, name
        assert classifier.predict(name) != "languages" or category == "languages"
    probs = classifier.predict_proba("unity")
    assert max(probs, key=probs.get) == "gaming"  # type: ignore[arg-type]


def test_predict_without_model_is_other(served_db: str) -> None:
    assert classifier.predict("unity") == "other"
    assert classifier.predict_proba("unity") == {"other": 1.0}


def test_train_needs_labels(empty_db_url: str) -> None:
    from src.infra.migrate import run_migrations

    run_migrations(empty_db_url)
    with psycopg.connect(empty_db_url) as conn:
        conn.execute("UPDATE tech_names SET category_status = NULL")
        conn.commit()
    with pytest.raises(RuntimeError):
        train_category(empty_db_url)


def test_suggestions_never_write_labels(served_db: str) -> None:
    with psycopg.connect(served_db) as conn:
        # An approved tech with no reviewed category, named like a game engine.
        conn.execute("INSERT INTO tech_names (canonical_name) VALUES ('Unity3D')")
        conn.execute(
            "INSERT INTO tech_aliases (tech_id, alias, source, status) "
            "SELECT id, 'unity3d', 'manual', 'approved' FROM tech_names "
            "WHERE canonical_name='Unity3D'"
        )
        conn.commit()
    train_category(served_db)

    def snapshot() -> tuple[object, object]:
        with psycopg.connect(served_db) as c:
            return (
                c.execute(
                    "SELECT id, keyword, category_id, status FROM category_keywords ORDER BY id"
                ).fetchall(),
                c.execute(
                    "SELECT id, category_id, category_status FROM tech_names ORDER BY id"
                ).fetchall(),
            )

    before = snapshot()
    n = suggest_categories(served_db, min_confidence=0.0)
    assert n >= 1
    assert snapshot() == before
    with psycopg.connect(served_db) as conn:
        row = conn.execute(
            "SELECT c.name, s.confidence, s.model_version FROM category_suggestions s "
            "JOIN tech_names t ON t.id = s.tech_id JOIN categories c ON c.id = s.category_id "
            "WHERE t.canonical_name = 'Unity3D'"
        ).fetchone()
        assert row is not None and row[0] == "gaming" and row[2] >= 1
        # Re-running upserts, not duplicates.
        suggest_categories(served_db, min_confidence=0.0)
        count = conn.execute("SELECT COUNT(*) FROM category_suggestions").fetchone()
        assert count == (n,)


def test_suggest_without_model_returns_zero(db_url: str) -> None:
    assert suggest_categories(db_url) == 0


def test_cv_beats_baseline_and_uses_descriptions(served_db: str) -> None:
    with psycopg.connect(served_db) as conn:
        for tech, text in [
            ("react", "ui library components frontend"),
            ("unity", "game engine for 3d games"),
            ("postgresql", "relational database sql server"),
        ]:
            for i in range(3):
                conn.execute(
                    "INSERT INTO mentions (source, name, url, description) "
                    "VALUES ('hn', %s, %s, %s)",
                    (tech, f"https://x/{i}", f"{text} {i}"),
                )
        conn.commit()
    result = train_category(served_db)
    assert result["uses_descriptions"] is True
    assert result["n_folds"] == 5
    # Name-only n-grams generalise weakly across ~200 techs; this is a floor, not a target.
    assert result["macro_f1"] >= 0.15
    assert result["macro_f1"] > 3 * result["baseline_macro_f1"]
    assert classifier.predict("a 3d game engine for building games") == "gaming"
