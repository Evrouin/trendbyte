"""Silver training data for the TECH NER model.

Labels come from a spaCy ``PhraseMatcher`` over APPROVED catalog aliases, never
from ``mentions.name`` (which an earlier NER produced, so using it is circular).
Every match in a text is labelled (longest match wins). Ambiguous aliases
("go", "swift") only count when another unambiguous tech name appears in the
same text. Texts without any match become negative examples.
"""

from __future__ import annotations

import random
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any

import psycopg
import spacy
from spacy.language import Language
from spacy.matcher import PhraseMatcher
from spacy.util import filter_spans

LABEL = "TECH"

Example = tuple[str, dict[str, Any]]


@dataclass(frozen=True)
class Catalog:
    """Approved aliases (lowercase) and the subset flagged ambiguous."""

    approved: frozenset[str]
    ambiguous: frozenset[str] = field(default_factory=frozenset)


def load_catalog(database_url: str) -> Catalog:
    with psycopg.connect(database_url) as conn:
        rows = conn.execute(
            "SELECT ta.alias, COALESCE(tn.ambiguous, FALSE) "
            "FROM tech_aliases ta JOIN tech_names tn ON ta.tech_id = tn.id "
            "WHERE ta.status = 'approved'"
        ).fetchall()
    approved = frozenset(str(r[0]).lower() for r in rows)
    ambiguous = frozenset(str(r[0]).lower() for r in rows if r[1])
    return Catalog(approved, ambiguous)


def catalog_from_resolver(resolver: Any) -> Catalog:
    """Build a Catalog from a TechResolver (approved aliases only)."""
    approved = frozenset(resolver.get_all_aliases())
    return Catalog(approved, frozenset(a for a in approved if resolver.is_ambiguous(a)))


class AliasMatcher:
    """Case-insensitive longest-match extractor over approved aliases.

    Also used as the baseline the trained model must beat.
    """

    def __init__(self, catalog: Catalog, nlp: Language | None = None) -> None:
        self._nlp = nlp or spacy.blank("en")
        self._catalog = catalog
        self._matcher = PhraseMatcher(self._nlp.vocab, attr="LOWER")
        aliases = sorted(a for a in catalog.approved if a.strip())
        self._matcher.add(LABEL, [self._nlp.make_doc(a) for a in aliases])

    def find(self, text: str) -> list[tuple[int, int]]:
        """Character spans (start, end) of tech names in ``text``."""
        if not text:
            return []
        doc = self._nlp.make_doc(text)
        spans = []
        for _, start, end in self._matcher(doc):
            span = doc[start:end]
            # Single letters ("c", "r") only count when written as capitals.
            if len(span.text) == 1 and not span.text.isupper():
                continue
            spans.append(span)
        spans = filter_spans(spans)  # longest first, no overlaps
        ambiguous = self._catalog.ambiguous
        has_sure = any(s.text.lower() not in ambiguous for s in spans)
        # Ambiguous names need another unambiguous tech name as context.
        kept = spans if has_sure else []
        return sorted((s.start_char, s.end_char) for s in kept)


def fetch_texts(database_url: str, limit: int = 50000) -> list[str]:
    """Distinct mention titles/descriptions (one text per row, no labels)."""
    with psycopg.connect(database_url) as conn:
        rows = conn.execute(
            "SELECT DISTINCT description FROM mentions "
            "WHERE description IS NOT NULL AND LENGTH(description) > 10 LIMIT %s",
            (limit,),
        ).fetchall()
    return [str(r[0]) for r in rows]


def build_examples(
    texts: Iterable[str],
    matcher: AliasMatcher,
    negative_ratio: float = 1.0,
    exclude: Iterable[str] = (),
    seed: int = 0,
) -> list[Example]:
    """Label ``texts`` with the matcher.

    ``negative_ratio`` caps negatives at ``ratio * n_positives``. Texts listed
    in ``exclude`` (the gold set) never enter training.
    """
    blocked = {t.strip().lower() for t in exclude}
    seen: set[str] = set()
    positives: list[Example] = []
    negatives: list[Example] = []
    for text in texts:
        key = text.strip().lower()
        if not key or key in blocked or key in seen:
            continue
        seen.add(key)
        spans = matcher.find(text)
        if spans:
            positives.append((text, {"entities": [(s, e, LABEL) for s, e in spans]}))
        else:
            negatives.append((text, {"entities": []}))
    rng = random.Random(seed)
    rng.shuffle(negatives)
    limit = max(1, int(len(positives) * negative_ratio)) if positives else len(negatives)
    return positives + negatives[:limit]


def build_silver(
    database_url: str,
    exclude: Iterable[str] = (),
    negative_ratio: float = 1.0,
    limit: int = 50000,
) -> list[Example]:
    catalog = load_catalog(database_url)
    matcher = AliasMatcher(catalog)
    return build_examples(
        fetch_texts(database_url, limit), matcher, negative_ratio=negative_ratio, exclude=exclude
    )
