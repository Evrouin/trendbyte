from __future__ import annotations

from typing import Any

from psycopg import AsyncConnection

from src.catalog_sql import approved_name
from src.ml.label_info import label_prevalence

MODEL_NAME = "trend"


class Predictions:
    def __init__(self, conn: AsyncConnection[dict[str, Any]]) -> None:
        self._conn = conn

    async def get_all(self, limit: int = 10, source: str = "rule") -> list[dict[str, Any]]:
        """Active predictions for approved names. `source` is 'rule' or 'model'.

        Model mode returns one batch: the latest prediction day of the active model
        version (nothing when no model is active). Rule mode returns the newest rule rows.
        """
        params: tuple[Any, ...]
        if source == "model":
            origin = (
                "p.model_version = (SELECT 'trend:v' || version FROM model_registry "
                "WHERE name = %s AND is_active) "
                "AND (p.predicted_at AT TIME ZONE 'UTC')::date = ("
                "SELECT MAX((q.predicted_at AT TIME ZONE 'UTC')::date) FROM predictions q "
                "WHERE q.status = 'active' AND q.model_version = p.model_version)"
            )
            params = (MODEL_NAME, limit)
        else:
            origin = "(p.model_version IS NULL OR p.model_version LIKE 'rule:%%')"
            params = (limit,)
        rows = await (
            await self._conn.execute(
                "SELECT p.name, p.confidence, p.signals, p.url, p.predicted_at, "
                "p.model_version, p.features, p.reasons "
                "FROM predictions p "
                "WHERE p.status = 'active' AND " + origin + " AND " + approved_name("p.name") + " "
                "ORDER BY p.predicted_at DESC, p.confidence DESC LIMIT %s",
                params,
            )
        ).fetchall()
        return [dict(r) for r in rows]

    async def active_base_rate(self, name: str = MODEL_NAME) -> float | None:
        """Prevalence of the active model's own label (B for new models), or None."""
        row = await (
            await self._conn.execute(
                "SELECT metrics FROM model_registry WHERE name = %s AND is_active", (name,)
            )
        ).fetchone()
        return label_prevalence(row["metrics"] if row else None)

    async def save(self, predictions: list[dict[str, Any]]) -> None:
        for p in predictions:
            await self._conn.execute(
                "INSERT INTO predictions (name, confidence, signals, url) "
                "SELECT %s, %s, %s, %s "
                "WHERE NOT EXISTS ("
                "  SELECT 1 FROM predictions WHERE name = %s "
                "  AND predicted_at > NOW() - INTERVAL '1 day'"
                ")",
                (p["name"], p["confidence"], p["signals"], p["url"], p["name"]),
            )

    async def get_labeled(self, min_count: int = 1) -> list[dict[str, Any]]:
        rows = await (
            await self._conn.execute(
                "SELECT name, COUNT(*) as count, AVG(confidence) as avg_confidence "
                "FROM predictions WHERE status = 'active' AND " + approved_name("name") + " "
                "GROUP BY name HAVING COUNT(*) >= %s "
                "ORDER BY avg_confidence DESC",
                (min_count,),
            )
        ).fetchall()
        return [dict(r) for r in rows]
