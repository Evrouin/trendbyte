"""Per-category data coverage, so thin categories are labelled instead of looking broken."""

from __future__ import annotations

from typing import Any

from psycopg import AsyncConnection

from src.features.daily_stats import feed_established
from src.score_version import CURRENT_SCORE_VERSION

# A category needs at least this many technologies with a linked mention in the last 30 days
# before its trends are treated as representative.
MIN_ACTIVE_TECHS_30D = 5
# A category needs at least this many distinct linked mentions in the last 30 days.
MIN_MENTIONS_30D = 50

# Only mentions from warmed-up feeds count, the same data the trend scores use; otherwise a
# freshly backfilled feed would mark a category sufficient before any trend can come from it.
_SQL = (
    """
WITH techs AS (
    SELECT t.id, t.category_id FROM tech_names t
    WHERE t.category_status = 'approved'
      AND EXISTS (SELECT 1 FROM tech_aliases a WHERE a.tech_id = t.id AND a.status = 'approved')
),
linked AS (
    SELECT t.category_id, t.id AS tech_id, mt.mention_id
    FROM techs t
    JOIN mention_tech mt ON mt.tech_id = t.id
    JOIN mentions m ON m.id = mt.mention_id
    LEFT JOIN feeds f ON f.feed = m.feed
    WHERE m.kind = 'discussion' AND m.collected_at > NOW() - INTERVAL '30 days'
      AND """
    + feed_established("((m.collected_at AT TIME ZONE 'UTC')::date)")
    + """
),
mention_stats AS (
    SELECT category_id, COUNT(DISTINCT tech_id) AS active, COUNT(DISTINCT mention_id) AS mentions
    FROM linked GROUP BY category_id
),
trend_stats AS (
    SELECT t.category_id, COUNT(*) AS rows
    FROM techs t
    JOIN trends tr ON EXISTS (
        SELECT 1 FROM tech_aliases a
        WHERE a.tech_id = t.id AND a.status = 'approved' AND a.alias = LOWER(tr.name))
    WHERE tr.score_version = %s AND tr.calculated_at > NOW() - INTERVAL '90 days'
    GROUP BY t.category_id
),
tech_stats AS (
    SELECT category_id, COUNT(*) AS techs FROM techs GROUP BY category_id
)
SELECT c.name,
       COALESCE(ts.techs, 0) AS techs,
       COALESCE(ms.active, 0) AS active_techs_30d,
       COALESCE(ms.mentions, 0) AS mentions_30d,
       COALESCE(trs.rows, 0) AS trend_rows_90d
FROM categories c
LEFT JOIN tech_stats ts ON ts.category_id = c.id
LEFT JOIN mention_stats ms ON ms.category_id = c.id
LEFT JOIN trend_stats trs ON trs.category_id = c.id
ORDER BY c.name
"""
)


def _reason(active: int, mentions: int) -> str | None:
    parts = []
    if active < MIN_ACTIVE_TECHS_30D:
        unit = "technology" if active == 1 else "technologies"
        parts.append(
            f"Only {active} {unit} had activity in the last 30 days "
            f"(minimum {MIN_ACTIVE_TECHS_30D})."
        )
    if mentions < MIN_MENTIONS_30D:
        unit = "mention" if mentions == 1 else "mentions"
        parts.append(f"Only {mentions} {unit} in the last 30 days (minimum {MIN_MENTIONS_30D}).")
    return " ".join(parts) or None


async def category_coverage(conn: AsyncConnection[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    cur = await conn.execute(_SQL, (CURRENT_SCORE_VERSION,))
    out: dict[str, dict[str, Any]] = {}
    for r in await cur.fetchall():
        reason = _reason(r["active_techs_30d"], r["mentions_30d"])
        out[r["name"]] = {
            "techs": r["techs"],
            "active_techs_30d": r["active_techs_30d"],
            "mentions_30d": r["mentions_30d"],
            "trend_rows_90d": r["trend_rows_90d"],
            "sufficient": reason is None,
            "reason": reason,
        }
    return out
