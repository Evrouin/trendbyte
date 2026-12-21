"""Per-client rate limiting (slowapi, in-memory).

Counters live in this process only. With N instances each client effectively gets
N times the limit; use a shared storage backend if that ever matters.
Limits are read from the environment on each request so they can be changed in tests.
"""

from __future__ import annotations

import math
import os
import time

from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse
from limits import parse
from limits.storage import MemoryStorage
from limits.strategies import FixedWindowRateLimiter
from slowapi import Limiter
from slowapi.middleware import SlowAPIMiddleware
from starlette.middleware.base import RequestResponseEndpoint
from starlette.responses import Response

from api.client_ip import client_ip

DEFAULT_LIMIT = "120/minute"
DEFAULT_HEAVY_LIMIT = "30/minute"
EXEMPT_PATHS = frozenset({"/", "/health", "/docs", "/openapi.json", "/redoc"})


def enabled() -> bool:
    """Off unless RATE_LIMIT_ENABLED is true: verify client IPs in prod before enforcing."""
    return os.environ.get("RATE_LIMIT_ENABLED", "").strip().lower() in ("1", "true", "yes")


def default_limit() -> str:
    return os.environ.get("RATE_LIMIT") or DEFAULT_LIMIT


def heavy_limit() -> str:
    return os.environ.get("RATE_LIMIT_HEAVY") or DEFAULT_HEAVY_LIMIT


# Heavy endpoints are checked by a route dependency instead of `@limiter.limit`: slowapi's
# decorator needs a `request` parameter on the endpoint, which would change the endpoints'
# signatures. Requests to heavy endpoints also count toward the default limit.
_heavy_storage = MemoryStorage()
_heavy_strategy = FixedWindowRateLimiter(_heavy_storage)


def reset_heavy_limit() -> None:
    _heavy_storage.reset()


def enforce_heavy_limit(request: Request) -> None:
    if not enabled():
        return
    item = parse(heavy_limit())
    key = client_ip(request)
    if not _heavy_strategy.hit(item, "heavy", key):
        reset_at, _ = _heavy_strategy.get_window_stats(item, "heavy", key)
        retry = max(1, math.ceil(float(reset_at) - time.time()))
        raise HTTPException(
            status_code=429,
            detail="Rate limit exceeded",
            headers={"Retry-After": str(retry)},
        )


limiter = Limiter(key_func=client_ip, default_limits=[default_limit])


def _retry_after(request: Request) -> int:
    """Seconds until the exceeded window resets (60 when it cannot be determined)."""
    view_limit = getattr(request.state, "view_rate_limit", None)
    try:
        item, args = view_limit  # type: ignore[misc]
        reset_at, _ = request.app.state.limiter.limiter.get_window_stats(item, *args)
        return max(1, math.ceil(float(reset_at) - time.time()))
    except Exception:
        return 60


def rate_limit_handler(request: Request, exc: Exception) -> Response:
    # Sync on purpose: SlowAPIMiddleware ignores async handlers and uses its own.
    return JSONResponse(
        {"error": "Rate limit exceeded"},
        status_code=429,
        headers={"Retry-After": str(_retry_after(request))},
    )


class RateLimitMiddleware(SlowAPIMiddleware):
    """SlowAPIMiddleware that skips health checks and API docs."""

    async def dispatch(self, request: Request, call_next: RequestResponseEndpoint) -> Response:
        if not enabled() or request.url.path in EXEMPT_PATHS:
            return await call_next(request)
        return await super().dispatch(request, call_next)
