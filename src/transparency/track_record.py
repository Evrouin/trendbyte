"""Public track record: how resolved predictions turned out, per model version."""

from __future__ import annotations

import math
from datetime import UTC, datetime, timedelta
from typing import Any

from psycopg import AsyncConnection

from src.catalog_sql import approved_name

# The API stays free of numpy/sklearn, so these mirror src.ml.trend_model (a test keeps them equal).
HORIZON = 7
MODEL_NAME = "trend"
RECENT_LIMIT = 30

HIT_DEFINITION = (
    f"A prediction made on day t is a hit when the technology's mentions in the {HORIZON} days "
    f"after t (t+1 to t+{HORIZON}) are at least twice its mentions in the {HORIZON} days up to "
    f"and including t, and there are at least 3 mentions in the later window. Mentions are the "
    f"daily per-technology counts the pipeline stores. A prediction is resolved once those "
    f"{HORIZON} days have passed and the counts exist; until then it is pending. Only approved "
    f"technology names are counted."
)


def _ratio(num: float, den: float | None) -> float | None:
    if den is None or den <= 0:
        return None
    return round(num / den, 4)


def _prevalence(metrics: dict[str, Any] | None) -> float | None:
    value = ((metrics or {}).get("A") or {}).get("prevalence")
    if isinstance(value, int | float) and math.isfinite(value) and value > 0:
        return float(value)
    return None


async def _trend_base_rate(conn: AsyncConnection[dict[str, Any]]) -> float | None:
    cur = await conn.execute(
        "SELECT metrics FROM model_registry WHERE name = %s AND is_active", (MODEL_NAME,)
    )
    row = await cur.fetchone()
    return _prevalence(row["metrics"] if row else None)


async def build_track_record(
    conn: AsyncConnection[dict[str, Any]], days: int, now: datetime | None = None
) -> dict[str, Any]:
    now = now or datetime.now(UTC)
    since = now - timedelta(days=days)
    base = f"p.status = 'active' AND p.predicted_at >= %s AND {approved_name('p.name')}"

    cur = await conn.execute(
        "SELECT COALESCE(p.model_version, 'rule:rising_stars') AS model_version, "
        "COUNT(*) AS resolved, COUNT(*) FILTER (WHERE p.label = 1) AS hits "
        f"FROM predictions p WHERE {base} AND p.label IS NOT NULL "
        "GROUP BY 1 ORDER BY 1",
        (since,),
    )
    totals = await cur.fetchall()
    cur = await conn.execute(
        "SELECT COALESCE(p.model_version, 'rule:rising_stars') AS model_version, "
        "(date_trunc('week', p.predicted_at AT TIME ZONE 'UTC'))::date AS week, "
        "COUNT(*) AS resolved, COUNT(*) FILTER (WHERE p.label = 1) AS hits "
        f"FROM predictions p WHERE {base} AND p.label IS NOT NULL "
        "GROUP BY 1, 2 ORDER BY 1, 2",
        (since,),
    )
    weekly: dict[str, list[dict[str, Any]]] = {}
    for w in await cur.fetchall():
        weekly.setdefault(w["model_version"], []).append(
            {
                "week": w["week"].isoformat(),
                "resolved": w["resolved"],
                "hits": w["hits"],
                "precision": _ratio(w["hits"], w["resolved"]),
            }
        )
    cur = await conn.execute(
        f"SELECT COUNT(*) AS n FROM predictions p WHERE {base} AND p.label IS NULL", (since,)
    )
    pending = (await cur.fetchone() or {"n": 0})["n"]
    cur = await conn.execute(
        "SELECT p.name, COALESCE(p.model_version, 'rule:rising_stars') AS model_version, "
        "p.confidence, p.predicted_at, p.outcome, p.label "
        f"FROM predictions p WHERE {base} AND p.label IS NOT NULL "
        "ORDER BY p.predicted_at DESC, p.id DESC LIMIT %s",
        (since, RECENT_LIMIT),
    )
    recent = [
        {
            "name": r["name"],
            "model_version": r["model_version"],
            "confidence": r["confidence"],
            "predicted_at": r["predicted_at"].isoformat(),
            "outcome": r["outcome"],
            "hit": r["label"] == 1,
        }
        for r in await cur.fetchall()
    ]

    trend_base = (
        await _trend_base_rate(conn)
        if any(t["model_version"].startswith("trend:") for t in totals)
        else None
    )
    models = []
    for t in totals:
        base_rate = trend_base if t["model_version"].startswith("trend:") else None
        precision = _ratio(t["hits"], t["resolved"])
        models.append(
            {
                "model_version": t["model_version"],
                "resolved": t["resolved"],
                "hits": t["hits"],
                "precision": precision,
                "base_rate": None if base_rate is None else round(base_rate, 4),
                "lift": _ratio(precision, base_rate) if precision is not None else None,
                "weekly": weekly.get(t["model_version"], []),
            }
        )
    return {
        "generated_at": now.isoformat(),
        "days": days,
        "models": models,
        "recent": recent,
        "pending": pending,
        "definition": HIT_DEFINITION,
    }
