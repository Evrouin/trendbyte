"""Database-driven tech name resolver with in-memory cache.

Only aliases with status 'approved' count as valid tech names. Candidate and
rejected aliases are kept so callers can tell "unreviewed" from "unknown".
A database failure raises; there is no static fallback.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping

import psycopg

APPROVED = "approved"
CANDIDATE = "candidate"
REJECTED = "rejected"


class TechResolver:
    def __init__(self, database_url: str) -> None:
        self._database_url = database_url
        self._canonical: dict[str, str] = {}
        self._status: dict[str, str] = {}
        self._ambiguous: set[str] = set()
        self._load_cache()

    @classmethod
    def from_mapping(
        cls,
        approved: Mapping[str, str],
        candidate: Mapping[str, str] | None = None,
        rejected: Mapping[str, str] | None = None,
        ambiguous: Iterable[str] = (),
    ) -> TechResolver:
        """Build a resolver without a database (alias -> canonical name maps)."""
        self = cls.__new__(cls)
        self._database_url = ""
        self._canonical = {}
        self._status = {}
        for mapping, status in (
            (candidate or {}, CANDIDATE),
            (rejected or {}, REJECTED),
            (approved, APPROVED),
        ):
            for alias, canonical in mapping.items():
                self._canonical[alias.lower()] = canonical
                self._status[alias.lower()] = status
        self._ambiguous = {a.lower() for a in ambiguous}
        return self

    def _load_cache(self) -> None:
        with psycopg.connect(self._database_url) as conn:
            rows = conn.execute(
                "SELECT ta.alias, tn.canonical_name, ta.status, COALESCE(tn.ambiguous, FALSE) "
                "FROM tech_aliases ta JOIN tech_names tn ON ta.tech_id = tn.id"
            ).fetchall()
        self._canonical = {row[0].lower(): row[1] for row in rows}
        self._status = {row[0].lower(): row[2] for row in rows}
        self._ambiguous = {row[0].lower() for row in rows if row[3]}

    @staticmethod
    def _key(name: str) -> str:
        return name.lower().strip()

    def status(self, name: str) -> str | None:
        """Review status of an alias, or None if it is not in the catalog."""
        return self._status.get(self._key(name))

    def is_valid(self, name: str) -> bool:
        return self.status(name) == APPROVED

    def resolve(self, name: str) -> str | None:
        key = self._key(name)
        if self._status.get(key) != APPROVED:
            return None
        return self._canonical[key]

    def is_ambiguous(self, name: str) -> bool:
        return self._key(name) in self._ambiguous

    def get_all_aliases(self) -> set[str]:
        return {a for a, s in self._status.items() if s == APPROVED}

    def get_aliases_by_status(self, status: str) -> set[str]:
        return {a for a, s in self._status.items() if s == status}

    def add_alias(self, canonical_name: str, alias: str, source: str = "learned") -> None:
        """Add an alias as a candidate; it is not valid until reviewed."""
        with psycopg.connect(self._database_url) as conn:
            row = conn.execute(
                "SELECT id FROM tech_names WHERE canonical_name = %s", (canonical_name,)
            ).fetchone()
            if row is None:
                return
            conn.execute(
                "INSERT INTO tech_aliases (tech_id, alias, source, status) "
                "VALUES (%s, %s, %s, 'candidate') ON CONFLICT (alias) DO NOTHING",
                (row[0], alias.lower(), source),
            )
        key = alias.lower()
        if key not in self._status:
            self._canonical[key] = canonical_name
            self._status[key] = CANDIDATE

    def refresh(self) -> None:
        self._load_cache()


_resolver: TechResolver | None = None


def set_resolver(resolver: TechResolver | None) -> None:
    """Install (or clear, with None) the process-wide resolver. Used by tests."""
    global _resolver
    _resolver = resolver


def get_resolver() -> TechResolver:
    global _resolver
    if _resolver is None:
        from src.infra.config import Config

        config = Config.from_env()
        _resolver = TechResolver(config.database_url)
    return _resolver
