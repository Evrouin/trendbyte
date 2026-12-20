"""Review CLI: argument parsing and database effect."""

from __future__ import annotations

import psycopg
import pytest

from src.ml import review


def test_parser_list_defaults_and_options() -> None:
    args = review.build_parser().parse_args(["list"])
    assert (args.command, args.min_score, args.limit) == ("list", None, 50)
    args = review.build_parser().parse_args(["list", "--min-score", "0.8", "--limit", "5"])
    assert (args.min_score, args.limit) == (0.8, 5)


def test_parser_approve_reject_take_aliases() -> None:
    args = review.build_parser().parse_args(["approve", "a", "b"])
    assert (args.command, args.aliases) == ("approve", ["a", "b"])
    assert review.build_parser().parse_args(["reject", "x"]).aliases == ["x"]
    with pytest.raises(SystemExit):
        review.build_parser().parse_args(["approve"])
    with pytest.raises(SystemExit):
        review.build_parser().parse_args([])


@pytest.fixture
def seeded(db_url: str, monkeypatch: pytest.MonkeyPatch) -> str:
    monkeypatch.setenv("DATABASE_URL", db_url)
    with psycopg.connect(db_url) as conn:
        for alias, status, score in [
            ("alpha1", "candidate", 0.9),
            ("beta1", "candidate", 0.2),
            ("gamma1", "candidate", None),
            ("delta1", "rejected", 0.99),
        ]:
            row = conn.execute(
                "INSERT INTO tech_names (canonical_name) VALUES (%s) RETURNING id", (alias,)
            ).fetchone()
            assert row is not None
            conn.execute(
                "INSERT INTO tech_aliases (tech_id, alias, source, status, model_score)"
                " VALUES (%s, %s, 'discovered', %s, %s)",
                (row[0], alias, status, score),
            )
    return db_url


def test_list_orders_by_score_and_filters(seeded: str, capsys: pytest.CaptureFixture[str]) -> None:
    assert review.main(["list"]) == 0
    lines = capsys.readouterr().out.strip().splitlines()
    assert [ln.split()[1] for ln in lines] == ["alpha1", "beta1", "gamma1"]
    assert review.main(["list", "--min-score", "0.5"]) == 0
    assert capsys.readouterr().out.strip().splitlines()[0].split()[1] == "alpha1"
    review.main(["list", "--limit", "1"])
    assert len(capsys.readouterr().out.strip().splitlines()) == 1


def test_approve_and_reject_change_only_candidates(seeded: str) -> None:
    assert review.main(["approve", "ALPHA1"]) == 0
    assert review.main(["reject", "beta1"]) == 0
    assert review.main(["approve", "delta1", "missing"]) == 1  # rejected stays rejected
    with psycopg.connect(seeded) as conn:
        rows = {
            r[0]: r[1:]
            for r in conn.execute(
                "SELECT alias, status, reviewed_at IS NOT NULL, source, review_note"
                " FROM tech_aliases WHERE alias LIKE '%1'"
            )
        }
    assert rows["alpha1"] == ("approved", True, "discovered", "manual")
    assert rows["beta1"][0] == "rejected" and rows["beta1"][1] is True
    assert rows["gamma1"][0] == "candidate"
    assert rows["delta1"][0] == "rejected" and rows["delta1"][1] is False


def test_requires_database_url(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("DATABASE_URL", raising=False)
    assert review.main(["list"]) == 2
