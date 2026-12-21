"""Data freshness for the public status endpoint."""

from __future__ import annotations

from collections.abc import Iterable
from datetime import UTC, date, datetime, timedelta
from typing import Any

from psycopg import AsyncConnection

from src.score_version import CURRENT_SCORE_VERSION

STALE_AFTER = timedelta(hours=36)
SOURCE_WINDOW_DAYS = 30


def _iso(value: datetime | date | None) -> str | None:
    return value.isoformat() if value is not None else None


def is_stale(last_at: datetime | None, now: datetime) -> bool:
    return last_at is None or now - last_at > STALE_AFTER


def _day_stale(last_day: date | None, now: datetime) -> bool:
    """A stats day is complete at the end of that day, so measure age from then."""
    if last_day is None:
        return True
    end = datetime.combine(last_day + timedelta(days=1), datetime.min.time(), tzinfo=UTC)
    return now - end > STALE_AFTER


def overall_status(
    datasets: dict[str, Any], sources: list[dict[str, Any]], required: set[str]
) -> str:
    if datasets["trends"]["stale"] or datasets["mentions"]["stale"]:
        return "stale"
    if any(s["stale"] for s in sources if s["name"] in required):
        return "degraded"
    return "ok"


async def build_status(
    conn: AsyncConnection[dict[str, Any]],
    required_sources: Iterable[str],
    now: datetime | None = None,
) -> dict[str, Any]:
    now = now or datetime.now(UTC)
    required = set(required_sources)
    cur = await conn.execute(
        "SELECT (SELECT MAX(collected_at) FROM mentions) AS mentions_at, "
        "(SELECT MAX(calculated_at) FROM trends WHERE score_version = %s) AS trends_at, "
        "(SELECT MAX(predicted_at) FROM predictions) AS predictions_at, "
        "(SELECT MAX(day) FROM tech_daily_stats) AS stats_day",
        (CURRENT_SCORE_VERSION,),
    )
    row = await cur.fetchone() or {}
    cur = await conn.execute(
        "SELECT source, MAX(collected_at) AS last_at, "
        "COUNT(*) FILTER (WHERE collected_at > %s) AS mentions_24h "
        "FROM mentions WHERE collected_at > %s GROUP BY source",
        (now - timedelta(hours=24), now - timedelta(days=SOURCE_WINDOW_DAYS)),
    )
    seen = {r["source"]: r for r in await cur.fetchall()}
    cur = await conn.execute(
        "SELECT name, version, created_at FROM model_registry WHERE is_active ORDER BY name"
    )
    models = [
        {"name": m["name"], "version": m["version"], "created_at": _iso(m["created_at"])}
        for m in await cur.fetchall()
    ]

    trends_at = row.get("trends_at")
    datasets = {
        "mentions": {
            "last_at": _iso(row.get("mentions_at")),
            "stale": is_stale(row.get("mentions_at"), now),
        },
        "trends": {
            "last_day": _iso(trends_at.date() if trends_at else None),
            "stale": is_stale(trends_at, now),
        },
        "predictions": {
            "last_at": _iso(row.get("predictions_at")),
            "stale": is_stale(row.get("predictions_at"), now),
        },
        "daily_stats": {
            "last_day": _iso(row.get("stats_day")),
            "stale": _day_stale(row.get("stats_day"), now),
        },
    }
    sources = [
        {
            "name": name,
            "last_at": _iso(seen[name]["last_at"]) if name in seen else None,
            "mentions_24h": seen[name]["mentions_24h"] if name in seen else 0,
            "stale": is_stale(seen[name]["last_at"] if name in seen else None, now),
        }
        for name in sorted(set(seen) | required)
    ]
    return {
        "generated_at": now.isoformat(),
        "overall": overall_status(datasets, sources, required),
        "datasets": datasets,
        "sources": sources,
        "models": models,
    }
