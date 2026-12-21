from __future__ import annotations

from typing import Any

from psycopg import AsyncConnection

from src.catalog_sql import approved_name
from src.score_version import CURRENT_SCORE_VERSION


def _slug_sql(column: str, dots: bool = True) -> str:
    """SQL form of the URL slug rule used by the dashboard (trusted column literal).

    The dashboard keeps dots ('asp.net-core'); `dots=True` also maps them to '-' for older links.
    """
    inner = f"REPLACE(REPLACE({column}, '#', 'sharp'), '++', 'plusplus')"
    if dots:
        inner = f"REPLACE({inner}, '.', '-')"
    return f"LOWER(REPLACE({inner}, ' ', '-'))"


def _trunc(granularity: str) -> str:
    return {"daily": "day", "monthly": "month"}.get(granularity, "week")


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
                    "FROM trends WHERE (" + _slug_sql("name") + " = LOWER(%s) "
                    "OR " + _slug_sql("name", dots=False) + " = LOWER(%s)) "
                    "AND score_version = %s AND " + approved_name("name") + " "
                    "ORDER BY calculated_at DESC LIMIT 1",
                    (name, name, CURRENT_SCORE_VERSION),
                )
            ).fetchone()
        return dict(row) if row else None

    async def get_history(self, name: str, granularity: str = "weekly") -> list[dict[str, Any]]:
        trunc = _trunc(granularity)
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

    async def resolve_tech(self, name: str) -> dict[str, Any] | None:
        """The approved tech (`id`, `name` = canonical) a path name refers to, or None.

        Matches an approved alias exactly (case-insensitive), then by URL slug.
        """
        row = await (
            await self._conn.execute(
                "SELECT tn.id, tn.canonical_name AS name FROM tech_aliases ta "
                "JOIN tech_names tn ON tn.id = ta.tech_id "
                "WHERE ta.status = 'approved' "
                "AND (ta.alias = LOWER(%s) OR "
                + _slug_sql("ta.alias", dots=False)
                + " = LOWER(%s) "
                "OR " + _slug_sql("ta.alias") + " = LOWER(%s)) "
                "ORDER BY (ta.alias = LOWER(%s)) DESC, ta.id LIMIT 1",
                (name, name, name, name),
            )
        ).fetchone()
        return dict(row) if row else None

    async def get_recent_activity(self, tech_id: int, canonical_name: str) -> dict[str, Any]:
        """Trend-shaped summary of the last 7 days for a tech that has no trend row.

        Score and growth are not computed here, so they are None.
        """
        stats = await (
            await self._conn.execute(
                "SELECT COALESCE(SUM(discussion_mentions), 0) AS mentions "
                "FROM tech_daily_stats WHERE tech_id = %s "
                "AND day > (NOW() AT TIME ZONE 'UTC')::date - 7",
                (tech_id,),
            )
        ).fetchone()
        rows = await (
            await self._conn.execute(
                "SELECT m.source, m.url, m.stars FROM mention_tech mt "
                "JOIN mentions m ON m.id = mt.mention_id "
                "WHERE mt.tech_id = %s AND m.kind = 'discussion' "
                "AND m.collected_at > NOW() - INTERVAL '7 days' "
                "ORDER BY m.stars DESC NULLS LAST, m.collected_at DESC",
                (tech_id,),
            )
        ).fetchall()
        return {
            "name": canonical_name,
            "mentions": int(stats["mentions"]) if stats else 0,
            "score": None,
            "growth_pct": None,
            "sources": sorted({r["source"] for r in rows}),
            "top_url": next((r["url"] for r in rows if r["url"]), ""),
            "calculated_at": None,
            "score_version": CURRENT_SCORE_VERSION,
        }

    async def get_activity_history(
        self, tech_id: int, granularity: str = "weekly"
    ) -> list[dict[str, Any]]:
        """Discussion mentions per period from tech_daily_stats; score is always None."""
        rows = await (
            await self._conn.execute(
                f"SELECT date_trunc('{_trunc(granularity)}', day) AS calculated_at, "
                "SUM(discussion_mentions) AS mentions "
                "FROM tech_daily_stats WHERE tech_id = %s GROUP BY 1 ORDER BY 1",
                (tech_id,),
            )
        ).fetchall()
        return [
            {"calculated_at": r["calculated_at"], "mentions": r["mentions"], "score": None}
            for r in rows
        ]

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
