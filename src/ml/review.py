"""Review queue for candidate catalog aliases.

    python -m src.ml.review list [--min-score X] [--limit N]
    python -m src.ml.review approve <alias>...
    python -m src.ml.review reject <alias>...

Only aliases whose status is still ``candidate`` are changed. Run against the
database in ``DATABASE_URL``; long-running processes pick up the change when
their resolver cache refreshes.
"""

from __future__ import annotations

import argparse
import os
import sys
from collections.abc import Sequence

import psycopg

DECISIONS = {"approve": "approved", "reject": "rejected"}


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m src.ml.review")
    sub = parser.add_subparsers(dest="command", required=True)
    p_list = sub.add_parser("list", help="show candidates, highest model score first")
    p_list.add_argument("--min-score", type=float, default=None)
    p_list.add_argument("--limit", type=int, default=50)
    for name in DECISIONS:
        p = sub.add_parser(name, help=f"{name} candidate aliases")
        p.add_argument("aliases", nargs="+")
    return parser


def list_candidates(
    conn: psycopg.Connection[tuple[object, ...]], min_score: float | None, limit: int
) -> list[tuple[str, float | None, str]]:
    rows = conn.execute(
        "SELECT alias, model_score, source FROM tech_aliases"
        " WHERE status = 'candidate' AND (%s::real IS NULL OR model_score >= %s::real)"
        " ORDER BY model_score DESC NULLS LAST, alias LIMIT %s",
        (min_score, min_score, limit),
    ).fetchall()
    return [(str(a), None if s is None else float(s), str(src)) for a, s, src in rows]  # type: ignore[arg-type]


def decide_aliases(
    conn: psycopg.Connection[tuple[object, ...]], aliases: Sequence[str], status: str
) -> tuple[list[str], list[str]]:
    """Set ``status`` on candidate aliases; returns (changed, skipped)."""
    changed: list[str] = []
    skipped: list[str] = []
    for alias in aliases:
        row = conn.execute(
            "UPDATE tech_aliases SET status = %s, reviewed_at = NOW(), review_note = 'manual'"
            " WHERE lower(alias) = lower(%s) AND status = 'candidate' RETURNING alias",
            (status, alias.strip()),
        ).fetchone()
        (changed if row else skipped).append(alias)
    return changed, skipped


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    url = os.environ.get("DATABASE_URL")
    if not url:
        print("DATABASE_URL is not set", file=sys.stderr)
        return 2
    with psycopg.connect(url) as conn:
        if args.command == "list":
            for alias, score, source in list_candidates(conn, args.min_score, args.limit):
                shown = "  n/a" if score is None else f"{score:.3f}"
                print(f"{shown}  {alias}  ({source})")
            return 0
        changed, skipped = decide_aliases(conn, args.aliases, DECISIONS[args.command])
    for alias in changed:
        print(f"{DECISIONS[args.command]}: {alias}")
    for alias in skipped:
        print(f"skipped (not a candidate): {alias}", file=sys.stderr)
    return 1 if skipped else 0


if __name__ == "__main__":
    sys.exit(main())
