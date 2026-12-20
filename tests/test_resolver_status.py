"""Alias review status: only approved aliases are valid tech names."""

import pytest

from src.categorization.display_names import to_display_name
from src.categorization.normalizer import normalize
from src.categorization.resolver import TechResolver, get_resolver, set_resolver
from src.categorization.stopwords import is_valid_tech_name


@pytest.fixture
def mixed() -> TechResolver:
    resolver = TechResolver.from_mapping(
        approved={"python": "Python"},
        candidate={"newlib": "NewLib"},
        rejected={"privacy": "privacy"},
        ambiguous=["python"],
    )
    set_resolver(resolver)
    return resolver


def test_approved_is_valid(mixed: TechResolver) -> None:
    assert mixed.is_valid("Python")
    assert mixed.resolve(" PYTHON ") == "Python"
    assert is_valid_tech_name("python")


def test_candidate_not_valid(mixed: TechResolver) -> None:
    assert not mixed.is_valid("newlib")
    assert mixed.resolve("newlib") is None
    assert mixed.status("newlib") == "candidate"
    assert not is_valid_tech_name("newlib")
    assert to_display_name("newlib") == "newlib"
    assert normalize("NewLib") == "newlib"


def test_rejected_not_valid(mixed: TechResolver) -> None:
    assert mixed.status("privacy") == "rejected"
    assert not is_valid_tech_name("privacy")
    assert mixed.resolve("privacy") is None


def test_unknown_has_no_status(mixed: TechResolver) -> None:
    assert mixed.status("zzz") is None


def test_all_aliases_only_approved(mixed: TechResolver) -> None:
    assert mixed.get_all_aliases() == {"python"}
    assert mixed.get_aliases_by_status("candidate") == {"newlib"}
    assert mixed.get_aliases_by_status("rejected") == {"privacy"}
    assert mixed.is_ambiguous("Python")


def test_curated_fixture_resolves(tech_resolver: TechResolver) -> None:
    assert to_display_name("golang") == "Go"
    assert tech_resolver.is_valid("k8s")


def test_db_failure_raises() -> None:
    with pytest.raises(Exception):  # noqa: B017
        TechResolver("postgresql://nobody:x@127.0.0.1:1/none?connect_timeout=1")


def test_get_resolver_raises_when_db_unreachable(monkeypatch: pytest.MonkeyPatch) -> None:
    set_resolver(None)
    monkeypatch.setenv("DATABASE_URL", "postgresql://nobody:x@127.0.0.1:1/none?connect_timeout=1")
    with pytest.raises(Exception):  # noqa: B017
        get_resolver()


def test_resolver_loads_status_from_db(db_url: str) -> None:
    import psycopg

    with psycopg.connect(db_url) as conn:
        conn.execute("INSERT INTO tech_names (canonical_name) VALUES ('Zork')")
        tid = conn.execute("SELECT id FROM tech_names WHERE canonical_name='Zork'").fetchone()[0]  # type: ignore[index]
        conn.execute(
            "INSERT INTO tech_aliases (tech_id, alias, source, status) "
            "VALUES (%s, 'zork', 'discovered', 'candidate'), (%s, 'zork2', 'manual', 'approved')",
            (tid, tid),
        )
    resolver = TechResolver(db_url)
    assert resolver.status("zork") == "candidate"
    assert resolver.resolve("zork") is None
    assert resolver.resolve("zork2") == "Zork"
    assert resolver.resolve("python") == "Python"  # seeded by migration 013
    resolver.add_alias("Zork", "zork3")
    assert resolver.status("zork3") == "candidate"
