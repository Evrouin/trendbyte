from __future__ import annotations

from typing import Any

from psycopg import AsyncConnection


def _escape_like(value: str) -> str:
    """Escape LIKE wildcards so user text is matched literally."""
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


class Mentions:
    def __init__(self, conn: AsyncConnection[dict[str, Any]]) -> None:
        self._conn = conn

    async def get_recent(
        self,
        source: str | None = None,
        limit: int = 20,
        from_date: str | None = None,
        to_date: str | None = None,
        q: str | None = None,
    ) -> list[dict[str, Any]]:
        query = (
            "SELECT m.source, m.name, m.url, m.description, m.stars, m.collected_at "
            "FROM mentions m "
            "JOIN tech_aliases ta ON ta.alias = LOWER(m.name) AND ta.status = 'approved' "
            "WHERE m.url != '' AND m.description != '' "
        )
        params: list[Any] = []

        if source:
            query += "AND m.source = %s "
            params.append(source)
        if from_date:
            query += "AND m.collected_at >= %s "
            params.append(from_date)
        if to_date:
            query += "AND m.collected_at <= %s::date + 1 "
            params.append(to_date)

        if q and q.strip():
            # case-insensitive substring match on the tech name or the post title
            pattern = "%" + _escape_like(q.strip()) + "%"
            query += "AND (m.name ILIKE %s OR m.description ILIKE %s) "
            params.extend([pattern, pattern])

        query += "ORDER BY m.collected_at DESC LIMIT %s"
        params.append(limit)

        rows = await (await self._conn.execute(query, params)).fetchall()
        return [dict(r) for r in rows]

    async def save(self, mentions: list[dict[str, Any]]) -> None:
        for m in mentions:
            await self._conn.execute(
                "INSERT INTO mentions (source, name, url, description, stars, forks, score) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s)",
                (
                    m["source"],
                    m["name"],
                    m["url"],
                    m["description"],
                    m["stars"],
                    m["forks"],
                    m["score"],
                ),
            )

    async def get_sources(self) -> list[str]:
        rows = await (await self._conn.execute("SELECT DISTINCT source FROM mentions")).fetchall()
        return [r["source"] for r in rows]
