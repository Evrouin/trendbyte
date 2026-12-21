from __future__ import annotations

from typing import Any

from psycopg import AsyncConnection

from src.catalog_sql import approved_name


class Predictions:
    def __init__(self, conn: AsyncConnection[dict[str, Any]]) -> None:
        self._conn = conn

    async def get_all(self, limit: int = 10, source: str = "rule") -> list[dict[str, Any]]:
        """Active predictions for approved names. `source` is 'rule' or 'model'."""
        if source == "model":
            origin = "p.model_version LIKE 'trend:%%'"
        else:
            origin = "(p.model_version IS NULL OR p.model_version LIKE 'rule:%%')"
        rows = await (
            await self._conn.execute(
                "SELECT p.name, p.confidence, p.signals, p.url, p.predicted_at, "
                "p.model_version, p.features "
                "FROM predictions p "
                "WHERE p.status = 'active' AND " + origin + " AND " + approved_name("p.name") + " "
                "ORDER BY p.predicted_at DESC, p.confidence DESC LIMIT %s",
                (limit,),
            )
        ).fetchall()
        return [dict(r) for r in rows]

    async def active_base_rate(self, name: str = "trend") -> float | None:
        """Prevalence of the active model's label A, or None when unavailable."""
        row = await (
            await self._conn.execute(
                "SELECT metrics #>> '{metrics_A,prevalence}' AS prevalence "
                "FROM model_registry WHERE name = %s AND is_active",
                (name,),
            )
        ).fetchone()
        try:
            value = float(row["prevalence"]) if row and row["prevalence"] is not None else None
        except ValueError:
            return None
        return value if value is not None and 0 < value <= 1 else None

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
