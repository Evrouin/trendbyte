from __future__ import annotations

import asyncio
import time
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Path, Query
from psycopg import AsyncConnection

from api.cache import cached
from api.database import get_db
from api.ratelimit import enforce_heavy_limit
from src.catalog_sql import approved_name
from src.repository import Trends
from src.score_version import CURRENT_SCORE_VERSION
from src.transparency.coverage import category_coverage

router = APIRouter(tags=["trends"])

CORRELATIONS_TTL = 3600
_correlations: tuple[float, list[dict[str, Any]]] | None = None
_correlations_lock = asyncio.Lock()


async def correlations_cached() -> list[dict[str, Any]]:
    """All correlated pairs, recomputed at most once per hour off the event loop."""
    global _correlations
    async with _correlations_lock:
        if _correlations is None or time.time() - _correlations[0] > CORRELATIONS_TTL:
            from src.analysis.correlation import find_correlations

            _correlations = (time.time(), await asyncio.to_thread(find_correlations))
        return _correlations[1]


async def get_trends_repo(conn: AsyncConnection[dict[str, Any]] = Depends(get_db)) -> Trends:
    return Trends(conn)


@router.get("/correlations", dependencies=[Depends(enforce_heavy_limit)])
@cached
async def get_correlations() -> dict[str, Any]:
    pairs = (await correlations_cached())[:20]
    return {"correlations": pairs, "count": len(pairs)}


@router.get("/trends/names")
async def get_trend_names(
    repo: Trends = Depends(get_trends_repo),
) -> dict[str, Any]:
    names = await repo.get_names()
    return {"names": names}


@router.get("/trends")
@cached
async def get_trends(
    category: str | None = Query(None, max_length=200, description="Filter by category"),
    days: int = Query(7, ge=1, le=365, description="Timeframe in days"),
    limit: int = Query(10, ge=1, le=100, description="Max results"),
    conn: AsyncConnection[dict[str, Any]] = Depends(get_db),
) -> dict[str, Any]:
    query = (
        "SELECT name, SUM(mentions) as mentions, AVG(score) as score, "
        "AVG(growth_pct) as growth_pct, array_agg(DISTINCT unnest_sources) as sources "
        "FROM trends, unnest(sources) as unnest_sources "
        "WHERE calculated_at > NOW() - make_interval(days => %s) "
        "AND score_version = %s AND " + approved_name("name") + " "
    )
    params: list[Any] = [days, CURRENT_SCORE_VERSION]

    if category:
        query += (
            "AND LOWER(name) IN ("
            "SELECT ck.keyword FROM category_keywords ck "
            "JOIN categories c ON c.id = ck.category_id "
            "WHERE c.name = %s AND ck.status = 'approved') "
        )
        params.append(category)

    query += "GROUP BY name ORDER BY score DESC LIMIT %s"
    params.append(limit)

    rows = await (await conn.execute(query, params)).fetchall()

    trends = []
    for r in rows:
        cat = await (
            await conn.execute(
                "SELECT c.name FROM categories c "
                "JOIN category_keywords ck ON c.id = ck.category_id "
                "WHERE ck.keyword = LOWER(%s) AND ck.status = 'approved' LIMIT 1",
                (r["name"],),
            )
        ).fetchone()
        trend = dict(r)
        trend["category"] = cat["name"] if cat else None
        trends.append(trend)

    return {"trends": trends, "count": len(trends)}


@router.get("/trends/by-category")
@cached
async def get_trends_by_category(
    days: int = Query(7, ge=1, le=365, description="Timeframe in days"),
    limit: int = Query(5, ge=1, le=100, description="Max results per category"),
    conn: AsyncConnection[dict[str, Any]] = Depends(get_db),
) -> dict[str, Any]:
    cats = await (await conn.execute("SELECT id, name FROM categories ORDER BY name")).fetchall()
    coverage = await category_coverage(conn)
    result = []

    for cat in cats:
        rows = await (
            await conn.execute(
                "SELECT t.name, SUM(t.mentions) as mentions, AVG(t.score) as score "
                "FROM trends t "
                "WHERE LOWER(t.name) IN ("
                "  SELECT ck.keyword FROM category_keywords ck "
                "  WHERE ck.category_id = %s AND ck.status = 'approved'"
                ") AND " + approved_name("t.name") + " "
                "AND t.score_version = %s "
                "AND t.calculated_at > NOW() - make_interval(days => %s) "
                "GROUP BY t.name ORDER BY score DESC LIMIT %s",
                (cat["id"], CURRENT_SCORE_VERSION, days, limit),
            )
        ).fetchall()

        if not rows:
            rows = await (
                await conn.execute(
                    "SELECT t.name, SUM(t.mentions) as mentions, AVG(t.score) as score "
                    "FROM trends t "
                    "WHERE LOWER(t.name) IN ("
                    "  SELECT ck.keyword FROM category_keywords ck "
                    "  WHERE ck.category_id = %s AND ck.status = 'approved'"
                    ") AND " + approved_name("t.name") + " "
                    "AND t.score_version = %s "
                    "GROUP BY t.name ORDER BY score DESC LIMIT 1",
                    (cat["id"], CURRENT_SCORE_VERSION),
                )
            ).fetchall()

        result.append(
            {
                "category": cat["name"],
                "trends": [dict(r) for r in rows],
                "coverage": coverage[cat["name"]],
            }
        )

    return {"categories": result}


@router.get("/trends/{name}/lifecycle")
@cached
async def get_trend_lifecycle(name: str = Path(..., max_length=200)) -> dict[str, Any]:
    from src.analysis.lifecycle import predict_lifecycle

    return await asyncio.to_thread(predict_lifecycle, name)


def explain_breakdown(details: dict[str, Any] | None) -> str | None:
    """One plain-language sentence from stored score components; uses only what is present."""
    if not details:
        return None
    parts: list[str] = []
    recent = details.get("recent_mentions")
    expected = details.get("expected_weekly")
    if recent is not None:
        unit = "mention" if recent == 1 else "mentions"
        text = f"{recent} {unit} this week"
        if expected is not None:
            text += (
                " vs fewer than 1 expected"
                if expected < 0.5
                else f" vs about {round(expected)} expected"
            )
        parts.append(text)
    sources = details.get("sources")
    if sources:
        parts.append(f"discussed on {len(sources)} source{'s' if len(sources) != 1 else ''}")
    return "; ".join(parts) + "." if parts else None


@router.get("/trends/{name}", dependencies=[Depends(enforce_heavy_limit)])
@cached
async def get_trend_detail(
    name: str = Path(..., max_length=200),
    granularity: str = Query("weekly", description="daily, weekly, or monthly"),
    repo: Trends = Depends(get_trends_repo),
    conn: AsyncConnection[dict[str, Any]] = Depends(get_db),
) -> dict[str, Any]:
    if granularity not in ("daily", "weekly", "monthly"):
        granularity = "weekly"

    current = await repo.get_by_name(name)
    tech = await repo.resolve_tech(current["name"] if current else name)
    if not current and tech:
        current = await repo.get_by_name(tech["name"])
    if not current and not tech:
        raise HTTPException(status_code=404, detail="Trend not found")

    in_trends = current is not None
    if current:
        resolved_name = current["name"]
        history = await repo.get_history(resolved_name, granularity)
    else:
        assert tech is not None
        resolved_name = tech["name"]
        current = await repo.get_recent_activity(tech["id"], resolved_name)
        history = await repo.get_activity_history(tech["id"], granularity)

    posts = await (
        await conn.execute(
            "SELECT * FROM (SELECT DISTINCT ON (url) source, url, description, stars, collected_at "
            "FROM mentions WHERE LOWER(name) = LOWER(%s) AND url != '' "
            "ORDER BY url, stars DESC) sub ORDER BY stars DESC "
            "LIMIT 10",
            (resolved_name,),
        )
    ).fetchall()

    related = await (
        await conn.execute(
            "SELECT t2.name, AVG(t2.score) as score "
            "FROM trends t1 "
            "JOIN trends t2 ON t2.calculated_at = t1.calculated_at AND t2.name != t1.name "
            "JOIN tech_aliases ta ON ta.alias = LOWER(t2.name) AND ta.status = 'approved' "
            "WHERE LOWER(t1.name) = LOWER(%s) AND t1.score_version = %s "
            "AND t2.score_version = %s "
            "GROUP BY t2.name ORDER BY score DESC LIMIT 5",
            (resolved_name, CURRENT_SCORE_VERSION, CURRENT_SCORE_VERSION),
        )
    ).fetchall()

    lifecycle: dict[str, Any] = {}
    try:
        from src.analysis.lifecycle import predict_lifecycle

        lifecycle = await asyncio.to_thread(predict_lifecycle, resolved_name)
    except Exception:
        pass

    from src.categorization.display_names import to_display_name

    related_list = [{"name": to_display_name(r["name"]), "score": r["score"]} for r in related]
    try:
        correlated = await correlations_cached()
        name_lower = (tech["name"] if tech else resolved_name).lower()
        seen = {r["name"].lower() for r in related_list}
        for pair in correlated:
            other = (
                pair["tech_b"]
                if pair["tech_a"] == name_lower
                else (pair["tech_a"] if pair["tech_b"] == name_lower else None)
            )
            if other and other.lower() not in seen:
                related_list.append({"name": to_display_name(other), "score": pair["correlation"]})
                seen.add(other.lower())
    except Exception:
        pass

    breakdown = current.get("details")
    trend = {k: v for k, v in current.items() if k != "details"}

    return {
        "in_trends": in_trends,
        "trend": trend,
        "breakdown": breakdown,
        "explanation": explain_breakdown(breakdown),
        "history": history,
        "posts": [dict(r) for r in posts],
        "related": related_list,
        "lifecycle": lifecycle,
    }
