"""Import the StackShare dataset into the catalog as unreviewed candidates.

The curated catalog is seeded by migration 013_seed_curated_catalog.sql.
"""

from __future__ import annotations

import csv
import io

import psycopg
import requests

STACKSHARE_URL = "https://raw.githubusercontent.com/captn3m0/stackshare-dataset/master/tools.csv"
RELEVANT_CATEGORIES = {
    "languages-and-frameworks",
    "libraries",
    "data-stores",
    "build-test-deploy",
    "application-hosting",
    "monitoring",
}


def _upsert_tech(conn: psycopg.Connection, canonical_name: str) -> int:
    row = conn.execute(
        "INSERT INTO tech_names (canonical_name) VALUES (%s) "
        "ON CONFLICT (canonical_name) DO UPDATE SET canonical_name = EXCLUDED.canonical_name "
        "RETURNING id",
        (canonical_name,),
    ).fetchone()
    if row is None:
        raise RuntimeError(f"Upsert returned no id for {canonical_name!r}")
    return int(row[0])


def _add_alias(conn: psycopg.Connection, tech_id: int, alias: str, source: str) -> None:
    conn.execute(
        "INSERT INTO tech_aliases (tech_id, alias, source, status) "
        "VALUES (%s, %s, %s, 'candidate') ON CONFLICT (alias) DO NOTHING",
        (tech_id, alias.lower(), source),
    )


def _seed_stackshare(conn: psycopg.Connection) -> None:
    print("Downloading StackShare dataset...")
    resp = requests.get(STACKSHARE_URL, timeout=60)
    resp.raise_for_status()
    reader = csv.DictReader(io.StringIO(resp.text))

    tools = []
    for row in reader:
        cat = row.get("category_slug", "")
        if cat in RELEVANT_CATEGORIES:
            try:
                popularity = int(row.get("stacks_count", "0") or "0")
            except ValueError:
                popularity = 0
            tools.append((row.get("name", ""), popularity))

    tools.sort(key=lambda x: x[1], reverse=True)
    tools = tools[:3000]

    existing_canonical = {
        row[0].lower() for row in conn.execute("SELECT canonical_name FROM tech_names").fetchall()
    }

    added = 0
    for name, _ in tools:
        if not name:
            continue
        if name.lower() in existing_canonical:
            found = conn.execute(
                "SELECT id FROM tech_names WHERE LOWER(canonical_name) = %s",
                (name.lower(),),
            ).fetchone()
            if found:
                _add_alias(conn, int(found[0]), name.lower(), "stackshare")
        else:
            tech_id = _upsert_tech(conn, name)
            _add_alias(conn, tech_id, name.lower(), "stackshare")
            existing_canonical.add(name.lower())
            added += 1

    print(f"StackShare: added {added} new techs, processed {len(tools)} tools total")


def seed(database_url: str) -> None:
    with psycopg.connect(database_url) as conn:
        _seed_stackshare(conn)


if __name__ == "__main__":
    from dotenv import load_dotenv

    load_dotenv(".env.prod")

    import os

    database_url = os.environ["DATABASE_URL"]
    seed(database_url)
