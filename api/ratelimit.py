"""Per-client rate limiting (slowapi, in-memory).

Counters live in this process only. With N instances each client effectively gets
N times the limit; use a shared storage backend if that ever matters.
Limits are read from the environment on each request so they can be changed in tests.
"""

from __future__ import annotations

import logging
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

from api import security
from api.client_ip import _client_ip_header, _trusted_hops, client_ip
from api.origin import origin_locked

logger = logging.getLogger(__name__)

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


def _add_limit_headers(request: Request, response: Response) -> None:
    """Set X-RateLimit-Limit/Remaining from the limit slowapi just checked.

    slowapi's own `headers_enabled` needs `Limiter.init_app()`, which this app does not
    use (without it every request fails with a KeyError), and it also adds Retry-After
    and Reset headers that are not wanted on successful responses.
    """
    view_limit = getattr(request.state, "view_rate_limit", None)
    try:
        item, args = view_limit  # type: ignore[misc]
        _, remaining = request.app.state.limiter.limiter.get_window_stats(item, *args)
    except Exception:
        return
    response.headers["X-RateLimit-Limit"] = str(item.amount)
    response.headers["X-RateLimit-Remaining"] = str(remaining)


def settings_summary() -> str:
    """One line with the effective settings. Booleans only for anything secret."""
    return (
        f"rate limiting: enabled={enabled()} default={default_limit()} heavy={heavy_limit()} "
        f"client_ip_header={_client_ip_header() or '<none>'} trusted_hops={_trusted_hops()} "
        f"hmac={bool(security.HMAC_SECRET)} hmac_previous={bool(security.HMAC_SECRET_PREVIOUS)} "
        f"origin_lock={origin_locked()}"
    )


WINDOW_SECONDS = 300
MAX_TRACKED_KEYS = 10_000


class KeyStats:
    """Per-window hit counts per rate-limit key. Only aggregates are ever logged."""

    def __init__(self) -> None:
        self._hits: dict[str, int] = {}
        self._started = time.monotonic()

    def record(self, key: str) -> None:
        if key in self._hits or len(self._hits) < MAX_TRACKED_KEYS:
            self._hits[key] = self._hits.get(key, 0) + 1
        self._flush_if_due()

    def _flush_if_due(self) -> None:
        if time.monotonic() - self._started < WINDOW_SECONDS:
            return
        logger.info(
            "rate limit keys last %ss: distinct=%s max_hits_per_key=%s",
            WINDOW_SECONDS,
            len(self._hits),
            max(self._hits.values(), default=0),
        )
        self._hits = {}
        self._started = time.monotonic()


key_stats = KeyStats()


class RateLimitMiddleware(SlowAPIMiddleware):
    """SlowAPIMiddleware that skips health checks and API docs."""

    async def dispatch(self, request: Request, call_next: RequestResponseEndpoint) -> Response:
        if not enabled() or request.url.path in EXEMPT_PATHS:
            return await call_next(request)
        key_stats.record(client_ip(request))
        response = await super().dispatch(request, call_next)
        if response.status_code != 429:
            _add_limit_headers(request, response)
        return response
