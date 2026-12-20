"""Link mentions to catalog techs (many techs per mention) and classify their kind.

Matching uses approved aliases only:
- the mention name equals an alias: confidence 1.0
- an alias appears in the name/description with word boundaries: confidence 0.8, or 0.5
  for ambiguous techs (common English words such as Go or Rust), which must also be
  capitalised in the text. When `tech_names.ambiguous` is unset, the rule from
  migration 010 applies (short single capitalised word). One-letter aliases (C, R) are never matched inside text.

GitHub rows carry the repo's language as their name. They get kind 'repo_language'
and are linked by name only, because their description is about the repo.
"""

from __future__ import annotations

import argparse
import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import Any

import psycopg
from psycopg.rows import tuple_row

from src.infra.logger import Logger

logger = Logger.get(__name__)

EXTRACTOR_VERSION = "alias-text-v1"
REPO_SOURCES = ("github", "github_trending")
KIND_DISCUSSION = "discussion"
KIND_REPO_LANGUAGE = "repo_language"
NAME_CONFIDENCE = 1.0
TEXT_CONFIDENCE = 0.8
AMBIGUOUS_TEXT_CONFIDENCE = 0.5
_CHUNK = 1000


@dataclass(frozen=True)
class AliasIndex:
    """Approved aliases, ready for name lookups and text scanning."""

    by_alias: dict[str, int]
    ambiguous_techs: frozenset[int]
    language_techs: frozenset[int]
    pattern: re.Pattern[str] | None

    @classmethod
    def load(cls, conn: psycopg.Connection[Any]) -> AliasIndex:
        with conn.cursor(row_factory=tuple_row) as cur:
            cur.execute(
                "SELECT ta.alias, ta.tech_id, COALESCE(tn.ambiguous, "
                "tn.canonical_name ~ '^[A-Z][a-z]+$' AND LENGTH(tn.canonical_name) <= 8), "
                "COALESCE(c.name = 'languages', FALSE) "
                "FROM tech_aliases ta JOIN tech_names tn ON tn.id = ta.tech_id "
                "LEFT JOIN categories c ON c.id = tn.category_id "
                "WHERE ta.status = 'approved'"
            )
            rows = cur.fetchall()
        return cls.from_rows(rows)

    @classmethod
    def from_rows(cls, rows: Iterable[Sequence[Any]]) -> AliasIndex:
        by_alias: dict[str, int] = {}
        ambiguous: set[int] = set()
        languages: set[int] = set()
        for alias, tech_id, is_ambiguous, is_language in rows:
            by_alias[alias.lower()] = tech_id
            if is_ambiguous:
                ambiguous.add(tech_id)
            if is_language:
                languages.add(tech_id)
        scan = sorted((a for a in by_alias if len(a) > 1), key=len, reverse=True)
        pattern = None
        if scan:
            alts = "|".join(re.escape(a) for a in scan)
            pattern = re.compile(rf"(?<![A-Za-z0-9_])(?:{alts})(?![A-Za-z0-9_])", re.IGNORECASE)
        return cls(by_alias, frozenset(ambiguous), frozenset(languages), pattern)


def classify_kind(source: str, name: str, description: str | None, index: AliasIndex) -> str:
    """'repo_language' for GitHub rows whose name is a language label, else 'discussion'."""
    if source not in REPO_SOURCES:
        return KIND_DISCUSSION
    tech_id = index.by_alias.get(name.lower())
    if tech_id is not None and tech_id in index.language_techs:
        return KIND_REPO_LANGUAGE
    if name.lower() not in (description or "").lower():
        return KIND_REPO_LANGUAGE
    return KIND_DISCUSSION


def extract_techs(
    name: str, description: str | None, index: AliasIndex, *, scan_text: bool = True
) -> dict[int, float]:
    """Return {tech_id: confidence} for one mention."""
    found: dict[int, float] = {}
    tech_id = index.by_alias.get(name.lower())
    if tech_id is not None:
        found[tech_id] = NAME_CONFIDENCE
    if scan_text and index.pattern is not None:
        for match in index.pattern.finditer(f"{name}\n{description or ''}"):
            text = match.group(0)
            tid = index.by_alias[text.lower()]
            if tid in found:
                continue
            if tid in index.ambiguous_techs:
                if text[0].isupper():
                    found[tid] = AMBIGUOUS_TEXT_CONFIDENCE
            else:
                found[tid] = TEXT_CONFIDENCE
    return found


def link_mentions(
    conn: psycopg.Connection[Any],
    mention_ids: Sequence[int],
    index: AliasIndex | None = None,
) -> int:
    """Set kind and insert mention_tech links for the given mentions. Idempotent.

    Does not commit. Returns the number of new links.
    """
    if not mention_ids:
        return 0
    idx = index or AliasIndex.load(conn)
    new_links = 0
    with conn.cursor(row_factory=tuple_row) as cur:
        for i in range(0, len(mention_ids), _CHUNK):
            chunk = list(mention_ids[i : i + _CHUNK])
            cur.execute(
                "SELECT id, source, name, description FROM mentions WHERE id = ANY(%s)", (chunk,)
            )
            kinds: list[tuple[str, int]] = []
            links: list[tuple[int, int, float, str]] = []
            for mid, source, name, description in cur.fetchall():
                kind = classify_kind(source, name, description, idx)
                kinds.append((kind, mid))
                found = extract_techs(name, description, idx, scan_text=kind == KIND_DISCUSSION)
                links.extend((mid, tid, conf, EXTRACTOR_VERSION) for tid, conf in found.items())
            cur.executemany(
                "UPDATE mentions SET kind = %s WHERE id = %s AND kind <> %s",
                [(k, m, k) for k, m in kinds],
            )
            if links:
                mids, tids, confs, versions = (list(col) for col in zip(*links, strict=True))
                cur.execute(
                    "INSERT INTO mention_tech (mention_id, tech_id, confidence, extractor_version) "
                    "SELECT * FROM unnest(%s::int[], %s::int[], %s::real[], %s::text[]) "
                    "ON CONFLICT DO NOTHING",
                    (mids, tids, confs, versions),
                )
                new_links += max(cur.rowcount, 0)
    logger.info("Linked %d mentions (%d new links)", len(mention_ids), new_links)
    return new_links


def main() -> None:
    """Re-link every mention (adds text matches missed by the SQL backfill)."""
    from src.infra.config import Config

    parser = argparse.ArgumentParser(description="Link mentions to techs")
    parser.add_argument("--all", action="store_true", required=True, help="re-link all mentions")
    parser.parse_args()
    with psycopg.connect(Config.from_env().database_url) as conn:
        ids = [r[0] for r in conn.execute("SELECT id FROM mentions ORDER BY id").fetchall()]
        link_mentions(conn, ids)


if __name__ == "__main__":
    main()
