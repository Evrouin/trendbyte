from __future__ import annotations

import os
from typing import Any

from fastapi import APIRouter, Depends, Query
from psycopg import AsyncConnection

from api.cache import cached
from api.database import get_db
from src.repository import Predictions

router = APIRouter(tags=["predictions"])


async def get_predictions_repo(
    conn: AsyncConnection[dict[str, Any]] = Depends(get_db),
) -> Predictions:
    return Predictions(conn)


def predictions_source() -> str:
    """'model' when PREDICTIONS_SOURCE=model, else 'rule'. Read on every request."""
    return (
        "model"
        if os.environ.get("PREDICTIONS_SOURCE", "rule").strip().lower() == "model"
        else "rule"
    )


@router.get("/predictions")
@cached
async def get_predictions(
    min_confidence: float | None = Query(
        None, description="Minimum confidence (default 0.4 for rules, 0 for model probabilities)"
    ),
    limit: int = Query(10, ge=1, le=100, description="Max results"),
    repo: Predictions = Depends(get_predictions_repo),
    source: str = Depends(predictions_source),
) -> dict[str, Any]:
    all_preds = await repo.get_all(limit=limit, source=source)
    threshold = (
        min_confidence if min_confidence is not None else (0.0 if source == "model" else 0.4)
    )
    filtered = [p for p in all_preds if p["confidence"] >= threshold]
    return {"predictions": filtered, "count": len(filtered)}
