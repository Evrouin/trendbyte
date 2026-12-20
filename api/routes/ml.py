from __future__ import annotations

import asyncio
import os
from typing import Any

import psycopg
from fastapi import APIRouter

from api.cache import cached
from api.settings import get_settings
from src.ml.health import (
    DEFAULT_REQUIRED_SOURCES,
    collect_health,
    evaluate_health,
    health_warnings,
)

router = APIRouter(prefix="/ml", tags=["ml"])


def required_sources() -> tuple[str, ...]:
    raw = os.environ.get("REQUIRED_SOURCES", "")
    parsed = tuple(s.strip() for s in raw.split(",") if s.strip())
    return parsed or DEFAULT_REQUIRED_SOURCES


def _build() -> dict[str, Any]:
    conninfo = get_settings().database_url
    if "sslmode" not in conninfo and "localhost" not in conninfo and "127.0.0.1" not in conninfo:
        conninfo += "?sslmode=require" if "?" not in conninfo else "&sslmode=require"
    with psycopg.connect(conninfo) as conn:
        health = collect_health(conn)
    health["problems"] = evaluate_health(health, required_sources=required_sources())
    health["warnings"] = health_warnings(health)
    return health


@router.get("/health")
@cached
async def get_ml_health() -> dict[str, Any]:
    return await asyncio.to_thread(_build)
