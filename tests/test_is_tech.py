"""Is-tech classifier: features, training, thresholds, DB effects."""

from __future__ import annotations

import psycopg
import pytest

from src.ml import is_tech
from src.ml.is_tech import AliasStats, alias_features, decide, score_candidates, train_is_tech
from src.ml.registry import ModelRegistry

JUNK = ["house", "week", "history", "weather", "summer", "world", "city", "kind", "zero", "super"]
REAL_CAND = ["kubectl", "pytest", "webpack5", "tensorrt", "fastify", "rustup"]
JUNK_CAND = ["thursday", "morning", "garden"]


def _seed(url: str) -> None:
    with psycopg.connect(url) as conn:

        def add(alias: str, status: str, source: str = "discovered") -> None:
            row = conn.execute(
                "INSERT INTO tech_names (canonical_name) VALUES (%s) RETURNING id", (alias,)
            ).fetchone()
            assert row is not None
            conn.execute(
                "INSERT INTO tech_aliases (tech_id, alias, source, status) VALUES (%s,%s,%s,%s)",
                (row[0], alias, source, status),
            )

        for a in JUNK:
            add(a, "rejected")
        for a in REAL_CAND + JUNK_CAND + ["shell"]:
            add(a, "candidate")
        mentions = [
            ("hackernews", a, f"u{a}", f"Show HN: I built with {a.capitalize()} and Rust today")
            for a in REAL_CAND
        ] + [("reddit", a, f"r{a}", f"what a nice {a} for the weekend") for a in JUNK_CAND]
        conn.cursor().executemany(
            "INSERT INTO mentions (source, name, url, description) VALUES (%s,%s,%s,%s)", mentions
        )


def test_decide_thresholds() -> None:
    assert decide(0.97, False, 0.95, 0.05) == "approved"
    assert decide(0.97, True, 0.95, 0.05) is None  # dictionary words go to review
    assert decide(0.03, False, 0.95, 0.05) == "rejected"
    assert decide(0.03, True, 0.95, 0.05) == "rejected"
    assert decide(0.5, False, 0.95, 0.05) is None
    assert decide(0.95, False, 0.95, 0.05) == "approved"
    assert decide(0.05, False, 0.95, 0.05) == "rejected"


def test_alias_features_order_and_values() -> None:
    names = is_tech.NUMERIC_FEATURES
    stats = AliasStats(n_mentions=4, sources={"a", "b"}, n_capitalized=3, n_cooc=2, in_github=True)
    f = dict(zip(names, alias_features("node.js", stats), strict=True))
    assert f["length"] == 7 and f["has_punct"] == 1.0 and f["is_dictionary_word"] == 0.0
    assert f["n_sources"] == 2 and f["cap_ratio"] == 0.75 and f["cooc_share"] == 0.5
    assert f["in_github"] == 1.0
    assert alias_features("house", AliasStats())[names.index("is_dictionary_word")] == 1.0


def test_wordlist_loaded() -> None:
    words = is_tech.common_words()
    assert len(words) > 1500 and "house" in words and "kubernetes" not in words


def test_train_registers_and_scores(db_url: str) -> None:
    _seed(db_url)
    result = train_is_tech(db_url)
    assert result["status"] == "promoted"
    assert {"precision", "recall", "f1", "roc_auc"} <= set(result["metrics"])
    assert ModelRegistry(db_url).get_active("is_tech") is not None  # type: ignore[union-attr]
    assert result["scored"]["approved"] == 0  # scores only, no status changes
    with psycopg.connect(db_url) as conn:
        rows = conn.execute(
            "SELECT status, model_score, score_version, scored_at FROM tech_aliases"
            " WHERE alias = 'kubectl'"
        ).fetchall()
    assert rows[0][0] == "candidate" and 0.0 <= rows[0][1] <= 1.0
    assert rows[0][2].startswith("is_tech-v") and rows[0][3] is not None


def test_train_skips_without_negatives(db_url: str) -> None:
    assert train_is_tech(db_url)["status"] == "skipped"


def test_score_candidates_applies_thresholds_safely(db_url: str) -> None:
    _seed(db_url)
    train_is_tech(db_url)
    with psycopg.connect(db_url) as conn:
        before = dict(conn.execute("SELECT alias, status FROM tech_aliases").fetchall())
    counts = score_candidates(db_url, auto_approve=0.5, auto_reject=0.4)
    with psycopg.connect(db_url) as conn:
        after = dict(conn.execute("SELECT alias, status FROM tech_aliases").fetchall())
        notes = conn.execute(
            "SELECT alias, source, review_note, reviewed_at FROM tech_aliases"
            " WHERE review_note IS NOT NULL"
        ).fetchall()
    assert counts["scored"] == len(REAL_CAND) + len(JUNK_CAND) + 1
    assert counts["approved"] + counts["rejected"] + counts["queued"] == counts["scored"]
    assert counts["approved"] + counts["rejected"] == len(notes) > 0
    for alias, old in before.items():
        if old != "candidate":
            assert after[alias] == old  # rejected never becomes approved
    assert after["shell"] != "approved"  # dictionary words are never auto-approved
    assert all(n[1] == "discovered" and n[2].startswith("auto:is_tech-v") and n[3] for n in notes)


def test_score_candidates_never_touches_rejected(db_url: str) -> None:
    _seed(db_url)
    train_is_tech(db_url)
    score_candidates(db_url, auto_approve=0.0001, auto_reject=0.00001)
    with psycopg.connect(db_url) as conn:
        statuses = {
            r[0]
            for r in conn.execute("SELECT status FROM tech_aliases WHERE alias = ANY(%s)", (JUNK,))
        }
    assert statuses == {"rejected"}


def test_score_candidates_requires_model_and_sane_thresholds(db_url: str) -> None:
    with pytest.raises(ValueError):
        score_candidates(db_url, auto_approve=0.1, auto_reject=0.9)
    with pytest.raises(RuntimeError):
        score_candidates(db_url)


def test_migration_adds_columns(db_url: str) -> None:
    with psycopg.connect(db_url) as conn:
        cols = {
            r[0]
            for r in conn.execute(
                "SELECT column_name FROM information_schema.columns WHERE table_name='tech_aliases'"
            )
        }
    assert {"model_score", "scored_at", "score_version"} <= cols
