"""Public track record: how resolved predictions turned out, per model version."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

from psycopg import AsyncConnection

from src.catalog_sql import approved_name
from src.ml.label_info import label_prevalence

# The API stays free of numpy/sklearn, so these mirror src.ml.trend_model (a test keeps them equal).
HORIZON = 7
MODEL_NAME = "trend"
RECENT_LIMIT = 30

LABEL_VERSION = 2  # label B; rows labeled before it (label_version NULL) are not counted

HIT_DEFINITION = (
    f"A prediction made on day t is a hit when the technology enters the top 10 of the emergence "
    f"trends on at least one of the {HORIZON} days after t (t+1 to t+{HORIZON}) and was not in "
    f"that top 10 on any of the {HORIZON} days up to and including t. Technologies are matched "
    f"to trends through approved names. A prediction is resolved once those {HORIZON} days have "
    f"passed and at least 4 days in each window have trend data; until then it is pending. "
    f"Only approved technology names are counted, and only outcomes judged by this definition "
    f"(older outcomes judged by a mentions-doubling rule are excluded, see legacy_excluded)."
)


def _ratio(num: float, den: float | None) -> float | None:
    if den is None or den <= 0:
        return None
    return round(num / den, 4)


async def _trend_base_rate(conn: AsyncConnection[dict[str, Any]]) -> float | None:
    cur = await conn.execute(
        "SELECT metrics FROM model_registry WHERE name = %s AND is_active", (MODEL_NAME,)
    )
    row = await cur.fetchone()
    metrics = row["metrics"] if row else None
    # Outcomes are judged by label B, so a base rate of another label would mislead.
    if not isinstance(metrics, dict) or metrics.get("label") != "B":
        return None
    return label_prevalence(metrics)


async def build_track_record(
    conn: AsyncConnection[dict[str, Any]], days: int, now: datetime | None = None
) -> dict[str, Any]:
    now = now or datetime.now(UTC)
    since = now - timedelta(days=days)
    resolved = f"p.label IS NOT NULL AND p.label_version = {LABEL_VERSION}"
    base = f"p.status = 'active' AND p.predicted_at >= %s AND {approved_name('p.name')}"

    cur = await conn.execute(
        "SELECT COALESCE(p.model_version, 'rule:rising_stars') AS model_version, "
        "COUNT(*) AS resolved, COUNT(*) FILTER (WHERE p.label = 1) AS hits "
        f"FROM predictions p WHERE {base} AND {resolved} "
        "GROUP BY 1 ORDER BY 1",
        (since,),
    )
    totals = await cur.fetchall()
    cur = await conn.execute(
        "SELECT COALESCE(p.model_version, 'rule:rising_stars') AS model_version, "
        "(date_trunc('week', p.predicted_at AT TIME ZONE 'UTC'))::date AS week, "
        "COUNT(*) AS resolved, COUNT(*) FILTER (WHERE p.label = 1) AS hits "
        f"FROM predictions p WHERE {base} AND {resolved} "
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
        f"SELECT COUNT(*) AS n FROM predictions p WHERE {base} AND p.label IS NOT NULL "
        "AND p.label_version IS NULL",
        (since,),
    )
    legacy = (await cur.fetchone() or {"n": 0})["n"]
    cur = await conn.execute(
        "SELECT p.name, COALESCE(p.model_version, 'rule:rising_stars') AS model_version, "
        "p.confidence, p.predicted_at, p.outcome, p.label "
        f"FROM predictions p WHERE {base} AND {resolved} "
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
        "legacy_excluded": legacy,
        "definition": HIT_DEFINITION,
    }
