from __future__ import annotations

import os
from typing import Any

from fastapi import APIRouter, Depends, Query
from psycopg import AsyncConnection

from api.cache import cached
from api.database import get_db
from src.ml.explain import confidence_label, reasons_from_features, reasons_from_signals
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


def _model_reasons(p: dict[str, Any]) -> list[str]:
    """Reasons stored when the prediction was written; the feature template when none."""
    stored = p.get("reasons")
    if isinstance(stored, list) and stored:
        return [str(r) for r in stored]
    return reasons_from_features(p.get("features"))


def _explain(p: dict[str, Any], rank: int, base_rate: float | None) -> dict[str, Any]:
    """Old fields unchanged, plus explanation fields. Raw `features` are not exposed."""
    version = p.get("model_version")
    is_model = isinstance(version, str) and version.startswith("trend:")
    row = {k: v for k, v in p.items() if k not in ("features", "model_version", "reasons")}
    row.update(
        source="model" if is_model else "rule",
        model_version=version,
        reasons=_model_reasons(p) if is_model else reasons_from_signals(p.get("signals")),
        confidence_label=confidence_label(p["confidence"], base_rate, is_model=is_model),
        rank=rank,
    )
    return row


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
    base_rate = await repo.active_base_rate() if source == "model" else None
    out = [_explain(p, i, base_rate) for i, p in enumerate(filtered, start=1)]
    as_of = max((p["predicted_at"] for p in filtered), default=None)
    return {"predictions": out, "count": len(out), "base_rate": base_rate, "as_of": as_of}
