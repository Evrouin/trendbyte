from __future__ import annotations

from typing import Any

from psycopg import AsyncConnection

from src.catalog_sql import approved_name
from src.score_version import CURRENT_SCORE_VERSION


class Trends:
    def __init__(self, conn: AsyncConnection[dict[str, Any]]) -> None:
        self._conn = conn

    async def get_top(self, days: int = 7, limit: int = 10) -> list[dict[str, Any]]:
        rows = await (
            await self._conn.execute(
                "SELECT t.name, SUM(t.mentions) as mentions, AVG(t.score) as score, "
                "AVG(t.growth_pct) as growth_pct, array_agg(DISTINCT unnest_sources) as sources "
                "FROM trends t "
                "JOIN tech_aliases ta ON ta.alias = LOWER(t.name) AND ta.status = 'approved', "
                "unnest(t.sources) as unnest_sources "
                "WHERE t.calculated_at > NOW() - make_interval(days => %s) "
                "AND t.score_version = %s "
                "GROUP BY t.name ORDER BY score DESC LIMIT %s",
                (days, CURRENT_SCORE_VERSION, limit),
            )
        ).fetchall()
        return [dict(r) for r in rows]

    async def get_by_name(self, name: str) -> dict[str, Any] | None:
        row = await (
            await self._conn.execute(
                "SELECT name, mentions, score, growth_pct, sources, top_url, calculated_at, "
                "score_version, details "
                "FROM trends WHERE LOWER(name) = LOWER(%s) AND score_version = %s "
                "AND " + approved_name("name") + " "
                "ORDER BY calculated_at DESC LIMIT 1",
                (name, CURRENT_SCORE_VERSION),
            )
        ).fetchone()
        if not row:
            row = await (
                await self._conn.execute(
                    "SELECT name, mentions, score, growth_pct, sources, top_url, calculated_at, "
                    "score_version, details "
                    "FROM trends WHERE LOWER(REPLACE(REPLACE(REPLACE(REPLACE(name, '#', 'sharp'), '++', 'plusplus'), '.', '-'), ' ', '-')) = LOWER(%s) "
                    "AND score_version = %s AND " + approved_name("name") + " "
                    "ORDER BY calculated_at DESC LIMIT 1",
                    (name, CURRENT_SCORE_VERSION),
                )
            ).fetchone()
        return dict(row) if row else None

    async def get_history(self, name: str, granularity: str = "weekly") -> list[dict[str, Any]]:
        if granularity == "daily":
            trunc = "day"
        elif granularity == "monthly":
            trunc = "month"
        else:
            trunc = "week"
        rows = await (
            await self._conn.execute(
                f"SELECT date_trunc('{trunc}', calculated_at) as calculated_at, "
                "AVG(score) as score, SUM(mentions) as mentions "
                "FROM trends WHERE LOWER(name) = LOWER(%s) AND score_version = %s "
                "AND " + approved_name("name") + " "
                "GROUP BY 1 ORDER BY 1",
                (name, CURRENT_SCORE_VERSION),
            )
        ).fetchall()
        return [dict(r) for r in rows]

    async def get_names(self) -> list[str]:
        rows = await (
            await self._conn.execute(
                "SELECT DISTINCT t.name FROM trends t "
                "JOIN tech_aliases ta ON ta.alias = LOWER(t.name) AND ta.status = 'approved' "
                "WHERE t.score_version = %s ORDER BY t.name",
                (CURRENT_SCORE_VERSION,),
            )
        ).fetchall()
        return [r["name"] for r in rows]

    async def save(self, trends: list[dict[str, Any]]) -> None:
        for t in trends:
            await self._conn.execute(
                "INSERT INTO trends (name, mentions, growth_pct, score, sources, top_url, score_version) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s)",
                (
                    t["name"],
                    t["mentions"],
                    t["growth_pct"],
                    t["score"],
                    t["sources"],
                    t["top_url"],
                    CURRENT_SCORE_VERSION,
                ),
            )
