"""NER v2 training, evaluation and promotion gate."""

from __future__ import annotations

import random
from typing import Any

import psycopg
import spacy

from src.categorization.resolver import TechResolver
from src.ml.ner_data import AliasMatcher, catalog_from_resolver
from src.ml.ner_model import (
    evaluate_matcher,
    evaluate_model,
    load_gold,
    register_ner,
    score_spans,
    train_ner,
    train_pipeline,
)
from src.ml.registry import ModelRegistry
from tests.conftest import curated_mapping

TEMPLATES = [
    "Why {a} beats {b} for most teams",
    "Show HN: my weekend project in {a}",
    "Ask HN: is {a} worth learning next to {b}?",
    "A deep dive into {a} internals",
    "How to deploy {a} with {b}",
]
NO_TECH = ["The weather is nice today", "City council votes on new budget", "A walk in the park"]


def _silver(n: int = 80) -> list[tuple[str, dict[str, Any]]]:
    rng = random.Random(1)
    names = ["Rust", "Python", "Docker", "Redis", "Django", "Kafka"]
    out: list[tuple[str, dict[str, Any]]] = []
    for _ in range(n):
        a, b = rng.sample(names, 2)
        t = rng.choice(TEMPLATES)
        text = t.format(a=a, b=b)
        ents = []
        for name in (a, b):
            i = text.find(name)
            if i >= 0:
                ents.append((i, i + len(name), "TECH"))
        out.append((text, {"entities": sorted(ents)}))
        out.append((rng.choice(NO_TECH), {"entities": []}))
    return out


def test_score_spans_exact_match_prf() -> None:
    nlp = spacy.blank("en")
    gold = [("Rust and Go", [(0, 4), (9, 11)]), ("Nothing", [])]
    scores = score_spans(nlp, gold, [[(0, 4), (5, 8)], []])
    assert scores == {"precision": 0.5, "recall": 0.5, "f1": 0.5}


def test_matcher_baseline_on_gold_is_reasonable() -> None:
    resolver = TechResolver.from_mapping(curated_mapping(), ambiguous=["go", "swift", "rust"])
    scores = evaluate_matcher(AliasMatcher(catalog_from_resolver(resolver)), load_gold())
    assert scores["precision"] > 0.85
    assert 0.5 < scores["f1"] < 1.0


def test_train_pipeline_learns_and_serializes() -> None:
    nlp = train_pipeline(_silver(), n_iter=8)
    assert nlp.pipe_names == ["ner"]
    doc = nlp("Why Rust beats Python for most teams")
    assert {e.text for e in doc.ents} == {"Rust", "Python"}
    scores = evaluate_model(nlp, load_gold())
    assert set(scores) == {"precision", "recall", "f1"}


def test_register_promotes_only_when_gate_passes(db_url: str) -> None:
    nlp = train_pipeline(_silver(20), n_iter=1)
    baseline = {"precision": 0.9, "recall": 0.5, "f1": 0.6}
    registry = ModelRegistry(db_url)

    good = {"precision": 0.9, "recall": 0.8, "f1": 0.85, "n_train": 40}
    res = register_ner(db_url, nlp, good, baseline)
    assert res["promoted"] and registry.active_version("ner") == res["version"]
    assert registry.get("ner", res["version"]).artifact_format == "spacy-tar"  # type: ignore[union-attr]

    # Not better than the active model.
    res2 = register_ner(db_url, nlp, {**good, "f1": 0.80}, baseline)
    assert not res2["promoted"] and registry.active_version("ner") == res["version"]

    # Better F1 but precision under 0.85.
    res3 = register_ner(db_url, nlp, {**good, "precision": 0.7, "f1": 0.95}, baseline)
    assert not res3["promoted"] and registry.active_version("ner") == res["version"]


def test_register_requires_beating_baseline(db_url: str) -> None:
    nlp = train_pipeline(_silver(20), n_iter=1)
    baseline = {"precision": 0.9, "recall": 0.9, "f1": 0.9}
    res = register_ner(db_url, nlp, {"precision": 0.95, "recall": 0.8, "f1": 0.88}, baseline)
    assert not res["promoted"]
    assert ModelRegistry(db_url).active_version("ner") is None


def test_train_ner_skips_without_data(db_url: str) -> None:
    assert train_ner(db_url)["status"] == "skipped"


def test_train_ner_end_to_end(db_url: str) -> None:
    rows = [
        ("hackernews", "x", f"u{i}", t.format(a="Rust", b="Python") + f" {i}")
        for i, t in enumerate(TEMPLATES * 12)
    ] + [("reddit", "y", f"n{i}", f"{NO_TECH[i % 3]} number {i}") for i in range(60)]
    with psycopg.connect(db_url) as conn:
        conn.cursor().executemany(
            "INSERT INTO mentions (source, name, url, description) VALUES (%s,%s,%s,%s)", rows
        )
    result = train_ner(db_url, n_iter=3)
    assert result["status"] in ("promoted", "registered")
    assert set(result["metrics"]) >= {"precision", "recall", "f1", "n_train"}
    assert result["metrics"]["n_train"] >= 60
    assert ModelRegistry(db_url).list_versions("ner")
