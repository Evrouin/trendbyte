from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends
from psycopg import AsyncConnection

from api.cache import cached
from api.database import get_db
from src.catalog_sql import approved_name
from src.repository import Mentions
from src.score_version import CURRENT_SCORE_VERSION

router = APIRouter(tags=["stats"])


async def get_mentions_repo(conn: AsyncConnection[dict[str, Any]] = Depends(get_db)) -> Mentions:
    return Mentions(conn)


@router.get("/stats")
@cached
async def get_stats(
    conn: AsyncConnection[dict[str, Any]] = Depends(get_db),
    mentions_repo: Mentions = Depends(get_mentions_repo),
) -> dict[str, Any]:
    # total_mentions is the raw collected volume and is intentionally not name-filtered.
    # total_trends and total_predictions only count reviewed (approved) tech names.
    mentions = await (await conn.execute("SELECT COUNT(*) as total FROM mentions")).fetchone()
    trends = await (
        await conn.execute(
            "SELECT COUNT(DISTINCT name) as total FROM trends WHERE score_version = %s AND "
            + approved_name("name"),
            (CURRENT_SCORE_VERSION,),
        )
    ).fetchone()
    predictions = await (
        await conn.execute(
            "SELECT COUNT(*) as total FROM predictions "
            "WHERE status = 'active' AND " + approved_name("name")
        )
    ).fetchone()
    sources = await mentions_repo.get_sources()
    latest_run = await (
        await conn.execute("SELECT MAX(collected_at) as last_run FROM mentions")
    ).fetchone()

    return {
        "total_mentions": mentions["total"] if mentions else 0,
        "total_trends": trends["total"] if trends else 0,
        "total_predictions": predictions["total"] if predictions else 0,
        "active_sources": sources,
        "last_run": latest_run["last_run"] if latest_run else None,
    }
