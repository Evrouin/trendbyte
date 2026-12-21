"""HMAC request signing verification."""

from __future__ import annotations

import hashlib
import hmac
import time
from os import environ

from fastapi import Request
from fastapi.responses import JSONResponse
from starlette.middleware.base import BaseHTTPMiddleware, RequestResponseEndpoint
from starlette.responses import Response

HMAC_SECRET = environ.get("HMAC_SECRET", "")
# Set during a secret rotation so requests signed with the old secret keep working
# until every client has switched; remove it afterwards.
HMAC_SECRET_PREVIOUS = environ.get("HMAC_SECRET_PREVIOUS", "")
MAX_AGE_SECONDS = 300  # 5 minutes

SKIP_PATHS = ("/", "/docs", "/openapi.json", "/redoc", "/health")
# The review admin is used from a browser and has its own token/session auth.
SKIP_PREFIXES = ("/admin",)


def is_skipped(path: str) -> bool:
    return path in SKIP_PATHS or any(path == p or path.startswith(p + "/") for p in SKIP_PREFIXES)


def verify_signature(timestamp: str, signature: str, method: str, path: str, secret: str) -> bool:
    """True when the timestamp is fresh and the signature matches `timestamp+method+path`."""
    if not secret or not timestamp or not signature:
        return False
    try:
        ts = int(timestamp)
    except ValueError:
        return False
    if abs(time.time() - ts) > MAX_AGE_SECONDS:
        return False
    message = f"{timestamp}{method}{path}"
    expected = hmac.new(secret.encode(), message.encode(), hashlib.sha256).hexdigest()
    return hmac.compare_digest(signature, expected)


def verify_any(timestamp: str, signature: str, method: str, path: str) -> bool:
    """True when the request is signed with the current or (during rotation) previous secret."""
    return any(
        verify_signature(timestamp, signature, method, path, secret)
        for secret in (HMAC_SECRET, HMAC_SECRET_PREVIOUS)
        if secret
    )


class HMACMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next: RequestResponseEndpoint) -> Response:
        if not HMAC_SECRET or is_skipped(request.url.path):
            return await call_next(request)

        timestamp = request.headers.get("X-Timestamp", "")
        signature = request.headers.get("X-Signature", "")

        if not timestamp or not signature:
            return JSONResponse({"error": "Missing signature headers"}, status_code=401)

        try:
            ts = int(timestamp)
        except ValueError:
            return JSONResponse({"error": "Invalid timestamp"}, status_code=401)

        if abs(time.time() - ts) > MAX_AGE_SECONDS:
            return JSONResponse({"error": "Request expired"}, status_code=401)

        if not verify_any(timestamp, signature, request.method, request.url.path):
            return JSONResponse({"error": "Invalid signature"}, status_code=401)

        return await call_next(request)
