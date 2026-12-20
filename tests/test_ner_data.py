"""Silver data generation from approved aliases."""

from __future__ import annotations

import psycopg

from src.ml.ner_data import AliasMatcher, Catalog, build_examples, build_silver, load_catalog

CATALOG = Catalog(
    approved=frozenset({"rust", "python", "c++", "node.js", "go", "swift", "vs code", "c"}),
    ambiguous=frozenset({"go", "swift"}),
)


def _spans(text: str) -> list[str]:
    return [text[s:e] for s, e in AliasMatcher(CATALOG).find(text)]


def test_all_matches_case_insensitive() -> None:
    assert _spans("RUST and python, plus C++ and node.js") == ["RUST", "python", "C++", "node.js"]


def test_longest_match_wins() -> None:
    assert _spans("Switched to VS Code") == ["VS Code"]


def test_ambiguous_needs_context() -> None:
    assert _spans("Swift response from the House") == []
    assert _spans("Go to market") == []
    assert _spans("Rust or Go?") == ["Rust", "Go"]


def test_single_letter_needs_capital() -> None:
    assert _spans("a c b") == []
    assert _spans("Learning C and Rust") == ["C", "Rust"]


def test_build_examples_has_negatives_and_excludes_gold() -> None:
    matcher = AliasMatcher(CATALOG)
    texts = ["Rust is fast", "Python tips", "The weather today", "Another plain title", "Held out"]
    out = build_examples(texts, matcher, negative_ratio=1.0, exclude=["held out"])
    assert ("Rust is fast", {"entities": [(0, 4, "TECH")]}) in out
    assert sum(1 for _, a in out if not a["entities"]) == 2
    assert all(t != "Held out" for t, _ in out)


def test_build_silver_ignores_mention_names(db_url: str) -> None:
    with psycopg.connect(db_url) as conn:
        conn.cursor().executemany(
            "INSERT INTO mentions (source, name, url, description) VALUES (%s,%s,%s,%s)",
            [
                ("hackernews", "weather", "u1", "Rust beats Python in this benchmark"),
                ("hackernews", "Rust", "u2", "Nothing relevant in this plain title"),
            ],
        )
    examples = dict(build_silver(db_url))
    assert examples["Rust beats Python in this benchmark"]["entities"] == [
        (0, 4, "TECH"),
        (11, 17, "TECH"),
    ]
    assert examples["Nothing relevant in this plain title"]["entities"] == []


def test_load_catalog_only_approved(db_url: str) -> None:
    catalog = load_catalog(db_url)
    assert "rust" in catalog.approved
    with psycopg.connect(db_url) as conn:
        tid = conn.execute("SELECT id FROM tech_names LIMIT 1").fetchone()[0]  # type: ignore[index]
        conn.execute(
            "INSERT INTO tech_aliases (tech_id, alias, status) VALUES (%s, 'zzcand', 'candidate')",
            (tid,),
        )
    assert "zzcand" not in load_catalog(db_url).approved
