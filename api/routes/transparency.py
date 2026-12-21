from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Query
from psycopg import AsyncConnection

from api.cache import cached
from api.database import get_db
from api.routes.ml import required_sources
from api.routes.predictions import predictions_source
from src.transparency.methodology import build_methodology
from src.transparency.status import build_status
from src.transparency.track_record import build_track_record

router = APIRouter(tags=["transparency"])


@router.get("/status")
@cached
async def get_status(
    conn: AsyncConnection[dict[str, Any]] = Depends(get_db),
    required: tuple[str, ...] = Depends(required_sources),
) -> dict[str, Any]:
    """How fresh each dataset and source is. Stale means older than 36 hours."""
    return await build_status(conn, required)


@router.get("/track-record")
@cached
async def get_track_record(
    days: int = Query(90, ge=1, le=365, description="Look back this many days"),
    conn: AsyncConnection[dict[str, Any]] = Depends(get_db),
) -> dict[str, Any]:
    """How resolved predictions turned out, per model version (approved names only)."""
    return await build_track_record(conn, days)


@router.get("/methodology")
@cached
async def get_methodology(
    conn: AsyncConnection[dict[str, Any]] = Depends(get_db),
    source: str = Depends(predictions_source),
) -> dict[str, Any]:
    """How scores, labels and predictions are produced, with live model metrics."""
    return await build_methodology(conn, source)
