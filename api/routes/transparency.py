from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends
from psycopg import AsyncConnection

from api.cache import cached
from api.database import get_db
from api.routes.ml import required_sources
from src.transparency.status import build_status

router = APIRouter(tags=["transparency"])


@router.get("/status")
@cached
async def get_status(
    conn: AsyncConnection[dict[str, Any]] = Depends(get_db),
    required: tuple[str, ...] = Depends(required_sources),
) -> dict[str, Any]:
    """How fresh each dataset and source is. Stale means older than 36 hours."""
    return await build_status(conn, required)
