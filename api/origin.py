"""Origin lock: only accept requests that came through Cloudflare.

When ``ORIGIN_SECRET`` is set, Cloudflare adds ``X-Origin-Secret`` (Transform Rule
"Modify request header: set static") to every request it forwards. Requests without
the matching value, such as direct hits on the onrender.com URL, get a 403.
``/health`` is exempt because Render's health check calls the origin directly.
"""

from __future__ import annotations

import hmac
import os

from fastapi import Request
from fastapi.responses import JSONResponse
from starlette.middleware.base import BaseHTTPMiddleware, RequestResponseEndpoint
from starlette.responses import Response

ORIGIN_HEADER = "X-Origin-Secret"
EXEMPT_PATHS = frozenset({"/health"})


def origin_secret() -> str:
    return os.environ.get("ORIGIN_SECRET", "")


def origin_locked() -> bool:
    return bool(origin_secret())


def origin_verified(request: Request) -> bool:
    """True when the origin lock is off or this request carried the valid secret."""
    if not origin_locked():
        return True
    return bool(getattr(request.state, "origin_verified", False))


class OriginLockMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next: RequestResponseEndpoint) -> Response:
        secret = origin_secret()
        if not secret:
            return await call_next(request)

        supplied = request.headers.get(ORIGIN_HEADER, "")
        valid = hmac.compare_digest(supplied.encode(), secret.encode())
        request.state.origin_verified = valid
        # Never let the secret reach routes, loggers or error reporting.
        header = ORIGIN_HEADER.lower().encode()
        request.scope["headers"] = [(k, v) for k, v in request.scope["headers"] if k != header]

        if not valid and request.url.path not in EXEMPT_PATHS:
            return JSONResponse({"error": "Forbidden"}, status_code=403)
        return await call_next(request)
