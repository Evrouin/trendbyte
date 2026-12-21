from __future__ import annotations

import logging
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from slowapi.errors import RateLimitExceeded
from starlette.exceptions import HTTPException as StarletteHTTPException

from api.database import close_pool, init_pool
from api.errors import global_exception_handler, http_exception_handler
from api.middleware import CacheMiddleware, RequestSizeLimitMiddleware, SecurityHeadersMiddleware
from api.origin import OriginLockMiddleware
from api.ratelimit import RateLimitMiddleware, limiter, rate_limit_handler, settings_summary
from api.routes import (
    admin,
    categories,
    content,
    health,
    ml,
    news,
    predictions,
    reports,
    stats,
    transparency,
    trends,
)
from api.security import HMACMiddleware
from src.infra.db_pool import close_sync_pools

logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator[None, None]:
    logger.info(settings_summary())
    try:
        await init_pool()
    except Exception:
        logger.exception("Database pool init failed; requests will fail until the DB is reachable")
    yield
    await close_pool()
    close_sync_pools()


def create_app() -> FastAPI:
    app = FastAPI(
        title="TrendByte API",
        description="Tech trend intelligence — tracks emerging technologies across developer communities.",
        version="0.1.0",
        lifespan=lifespan,
    )

    app.state.limiter = limiter
    app.add_exception_handler(RateLimitExceeded, rate_limit_handler)
    app.add_exception_handler(Exception, global_exception_handler)  # type: ignore[arg-type]
    app.add_exception_handler(StarletteHTTPException, http_exception_handler)  # type: ignore[arg-type]

    app.add_middleware(RateLimitMiddleware)
    app.add_middleware(HMACMiddleware)
    app.add_middleware(OriginLockMiddleware)
    app.add_middleware(RequestSizeLimitMiddleware)
    app.add_middleware(SecurityHeadersMiddleware)
    app.add_middleware(CacheMiddleware)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_methods=["GET"],
        allow_headers=["*"],
    )

    app.include_router(trends.router, prefix="/api")
    app.include_router(predictions.router, prefix="/api")
    app.include_router(categories.router, prefix="/api")
    app.include_router(reports.router, prefix="/api")
    app.include_router(stats.router, prefix="/api")
    app.include_router(news.router, prefix="/api")
    app.include_router(content.router, prefix="/api")
    app.include_router(ml.router, prefix="/api")
    app.include_router(transparency.router, prefix="/api")
    app.include_router(health.router)
    app.include_router(admin.router)

    @app.get("/")
    async def root() -> dict[str, str]:
        return {"name": "TrendByte API", "version": "0.1.0", "docs": "/docs"}

    return app
