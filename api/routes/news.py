from __future__ import annotations

import re
from datetime import date
from typing import Any

from fastapi import APIRouter, Depends, Query
from fastapi.exceptions import RequestValidationError
from psycopg import AsyncConnection

from api.cache import cached
from api.database import get_db
from src.repository import Mentions

router = APIRouter(tags=["news"])

_ISO_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")


def _iso_date(name: str, value: str | None) -> str | None:
    """Accept only a real YYYY-MM-DD calendar date.

    Returns a string so the response cache key (plain values only) still includes it.
    """
    if not value:
        return None
    try:
        if not _ISO_DATE.fullmatch(value):
            raise ValueError
        return date.fromisoformat(value).isoformat()
    except ValueError:
        raise RequestValidationError(
            [
                {
                    "type": "value_error",
                    "loc": ("query", name),
                    "msg": "Date must be a real date in YYYY-MM-DD format",
                    "input": value,
                }
            ]
        ) from None


async def from_date_param(
    from_date: str | None = Query(None, description="Start date (YYYY-MM-DD)"),
) -> str | None:
    return _iso_date("from_date", from_date)


async def to_date_param(
    to_date: str | None = Query(None, description="End date (YYYY-MM-DD)"),
) -> str | None:
    return _iso_date("to_date", to_date)


async def get_mentions(conn: AsyncConnection[dict[str, Any]] = Depends(get_db)) -> Mentions:
    return Mentions(conn)


@router.get("/news")
@cached
async def get_latest_news(
    source: str | None = Query(None, max_length=200, description="Filter by source"),
    limit: int = Query(20, ge=1, le=200, description="Max results"),
    from_date: str | None = Depends(from_date_param),
    to_date: str | None = Depends(to_date_param),
    q: str | None = Query(None, max_length=100, description="Search the tech name and title"),
    repo: Mentions = Depends(get_mentions),
) -> dict[str, Any]:
    rows = await repo.get_recent(
        source=source, limit=limit, from_date=from_date, to_date=to_date, q=q
    )
    return {"news": rows, "count": len(rows)}
