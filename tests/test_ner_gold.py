"""Schema validation for the NER gold set."""

from __future__ import annotations

import json
from pathlib import Path

GOLD_PATH = Path(__file__).parent / "fixtures" / "ner_gold.jsonl"
SOURCES = {"hackernews", "reddit", "devto", "lobsters", "stackoverflow", "mastodon"}


def load_gold() -> list[dict]:
    return [json.loads(line) for line in GOLD_PATH.read_text().splitlines() if line.strip()]


def test_gold_has_enough_rows_and_sources() -> None:
    rows = load_gold()
    assert len(rows) >= 150
    assert {r["source"] for r in rows} == SOURCES


def test_gold_has_negatives_and_multi_entity_rows() -> None:
    rows = load_gold()
    assert sum(1 for r in rows if not r["entities"]) >= 10
    assert sum(1 for r in rows if len(r["entities"]) >= 2) >= 20


def test_gold_spans_are_valid() -> None:
    texts = set()
    for row in load_gold():
        assert set(row) == {"text", "entities", "source"}
        text = row["text"]
        assert text and text not in texts
        texts.add(text)
        last_end = -1
        for start, end, label in sorted(row["entities"]):
            assert label == "TECH"
            assert 0 <= start < end <= len(text), text
            assert start >= last_end, f"overlap in {text!r}"
            span = text[start:end]
            assert span == span.strip() and span, text
            last_end = end


def test_gold_hard_negatives_are_unlabelled() -> None:
    by_text = {r["text"]: r for r in load_gold()}
    for text in (
        "The House passes a bill on data privacy",
        "Rust belt cities see a surge in remote tech jobs",
        "Apple pie recipe from a retired kernel developer",
    ):
        assert by_text[text]["entities"] == []
