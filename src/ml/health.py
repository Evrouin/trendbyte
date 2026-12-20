"""Pipeline and model health: collect facts from the database, then judge them."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from typing import Any

import psycopg
from psycopg.rows import dict_row

from src.catalog_sql import approved_name
from src.infra.migrate import migration_files
from src.score_version import CURRENT_SCORE_VERSION

DEFAULT_REQUIRED_SOURCES: tuple[str, ...] = (
    "hackernews",
    "reddit",
    "devto",
    "lobsters",
    "stackoverflow",
    "mastodon",
    "github",
    "github_trending",
)
SOURCE_DAYS = 14
REGISTRY_HISTORY = 5


def _iso(value: Any) -> str | None:
    return value.isoformat() if value is not None else None


def _migration_number(name: str) -> int:
    return int(name.split("_", 1)[0])


def _registry(cur: psycopg.Cursor[dict[str, Any]]) -> tuple[list[dict], dict[str, list[dict]]]:
    rows = cur.execute(
        "SELECT name, version, created_at, metrics, is_active FROM model_registry "
        "ORDER BY name, version DESC"
    ).fetchall()
    active: list[dict] = []
    history: dict[str, list[dict]] = {}
    for r in rows:
        entry = {
            "name": r["name"],
            "version": r["version"],
            "created_at": _iso(r["created_at"]),
            "metrics": r["metrics"] or {},
            "is_active": r["is_active"],
        }
        if r["is_active"]:
            active.append(entry)
        bucket = history.setdefault(r["name"], [])
        if len(bucket) < REGISTRY_HISTORY:
            bucket.append(entry)
    return active, history


def _source_counts(
    cur: psycopg.Cursor[dict[str, Any]], today: date
) -> tuple[list[str], dict[str, list[int]], dict[str, int | None]]:
    start = today - timedelta(days=SOURCE_DAYS - 1)
    days = [(start + timedelta(days=i)).isoformat() for i in range(SOURCE_DAYS)]
    counts: dict[str, list[int]] = {}
    for r in cur.execute(
        "SELECT source, (collected_at AT TIME ZONE 'UTC')::date AS day, COUNT(*) AS n "
        "FROM mentions WHERE (collected_at AT TIME ZONE 'UTC')::date >= %s "
        "GROUP BY 1, 2",
        (start,),
    ).fetchall():
        series = counts.setdefault(r["source"], [0] * SOURCE_DAYS)
        idx = (r["day"] - start).days
        if 0 <= idx < SOURCE_DAYS:
            series[idx] = r["n"]
    silence: dict[str, int | None] = {}
    for r in cur.execute(
        "SELECT source, MAX((collected_at AT TIME ZONE 'UTC')::date) AS last_day "
        "FROM mentions GROUP BY source"
    ).fetchall():
        silence[r["source"]] = (today - r["last_day"]).days
        counts.setdefault(r["source"], [0] * SOURCE_DAYS)
    return days, counts, silence


def _has_column(cur: psycopg.Cursor[dict[str, Any]], table: str, column: str) -> bool:
    row = cur.execute(
        "SELECT 1 FROM information_schema.columns "
        "WHERE table_schema = current_schema() AND table_name = %s AND column_name = %s",
        (table, column),
    ).fetchone()
    return row is not None


def collect_health(conn: psycopg.Connection[Any]) -> dict[str, Any]:
    """Gather health facts. Works with any connection; rows are read as dicts."""
    today = datetime.now(UTC).date()
    with conn.cursor(row_factory=dict_row) as cur:
        active, history = _registry(cur)
        days, counts, silence = _source_counts(cur, today)

        total = cur.execute("SELECT COUNT(*) AS n FROM tech_aliases WHERE status = 'candidate'")
        candidates = (total.fetchone() or {"n": 0})["n"]
        scored: int | None = None
        if _has_column(cur, "tech_aliases", "model_score"):
            row = cur.execute(
                "SELECT COUNT(*) AS n FROM tech_aliases "
                "WHERE status = 'candidate' AND model_score IS NOT NULL"
            ).fetchone()
            scored = (row or {"n": 0})["n"]

        junk = cur.execute(
            f"SELECT COUNT(*) AS total, "
            f"COUNT(*) FILTER (WHERE NOT {approved_name('name')}) AS junk "
            f"FROM trends WHERE calculated_at >= NOW() - INTERVAL '7 days' "
            f"AND score_version = %s",
            (CURRENT_SCORE_VERSION,),
        ).fetchone() or {"total": 0, "junk": 0}
        junk_share = junk["junk"] / junk["total"] if junk["total"] else 0.0

        precision = [
            {
                "model_version": r["model_version"],
                "labeled": r["labeled"],
                "positives": r["positives"],
                "precision": round(r["positives"] / r["labeled"], 4) if r["labeled"] else None,
            }
            for r in cur.execute(
                "SELECT model_version, COUNT(*) AS labeled, "
                "COUNT(*) FILTER (WHERE label = 1) AS positives "
                "FROM predictions WHERE label IS NOT NULL "
                "AND labeled_at >= NOW() - INTERVAL '30 days' "
                "GROUP BY model_version ORDER BY model_version"
            ).fetchall()
        ]

        applied = cur.execute("SELECT MAX(version) AS v FROM schema_migrations").fetchone()
        latest_applied = (applied or {}).get("v") or 0
        latest_file = max((_migration_number(p.name) for p in migration_files()), default=0)

        stats_day = cur.execute("SELECT MAX(day) AS d FROM tech_daily_stats").fetchone()
        last_day = (stats_day or {}).get("d")

    return {
        "generated_at": datetime.now(UTC).isoformat(),
        "active_models": active,
        "model_history": history,
        "source_days": days,
        "source_counts": counts,
        "source_silence_days": silence,
        "candidate_aliases": {"total": candidates, "with_model_score": scored},
        "junk": {
            "share": round(junk_share, 4),
            "junk_rows": junk["junk"],
            "total_rows": junk["total"],
        },
        "live_precision": precision,
        "migrations": {"applied": latest_applied, "latest_file": latest_file},
        "daily_stats": {
            "last_day": _iso(last_day),
            "age_days": (today - last_day).days if last_day else None,
        },
    }


def evaluate_health(
    health: dict[str, Any],
    max_source_silence_days: int = 2,
    max_junk_share: float = 0.1,
    required_sources: tuple[str, ...] | list[str] = DEFAULT_REQUIRED_SOURCES,
    max_stats_age_days: int = 2,
) -> list[str]:
    """Return blocking problems found in a health dict."""
    problems: list[str] = []
    silence = health.get("source_silence_days", {})
    counts = health.get("source_counts", {})
    for source in required_sources:
        age = silence.get(source)
        if age is None:
            problems.append(f"source {source}: no mentions ever recorded")
            continue
        if age > max_source_silence_days:
            problems.append(f"source {source}: silent for {age} days")
            continue
        recent = sum((counts.get(source) or [])[-2:])
        if recent == 0:
            problems.append(f"source {source}: 0 mentions in the last 2 days")

    share = health.get("junk", {}).get("share", 0.0)
    if share > max_junk_share:
        problems.append(f"junk share {share:.1%} exceeds {max_junk_share:.1%}")

    mig = health.get("migrations", {})
    if mig.get("applied", 0) < mig.get("latest_file", 0):
        problems.append(
            f"pending migrations: applied {mig['applied']}, latest {mig['latest_file']}"
        )

    age = health.get("daily_stats", {}).get("age_days")
    if age is None:
        problems.append("tech_daily_stats is empty")
    elif age > max_stats_age_days:
        problems.append(f"tech_daily_stats is {age} days old")
    return problems


def health_warnings(health: dict[str, Any]) -> list[str]:
    """Non-blocking observations."""
    warnings: list[str] = []
    if not any(m["name"] == "trend" for m in health.get("active_models", [])):
        warnings.append("no active trend model")
    return warnings
