"""Authentication for the review admin.

``ADMIN_TOKEN`` switches the feature on. Without it every ``/admin`` route is a 404.
Two credentials are accepted:

* ``Authorization: Bearer <token>`` for scripts (no CSRF token needed, a browser never
  attaches it by itself).
* A session cookie set by the login form. The cookie holds an HMAC-signed
  ``expiry.nonce`` pair, never the token. The signing key is derived from the token,
  so rotating the token ends every session. The CSRF token is an HMAC of the session
  nonce, so it is per session and needs no server-side state.
"""

from __future__ import annotations

import hashlib
import hmac
import math
import os
import secrets
import time
from dataclasses import dataclass

from fastapi import HTTPException, Request
from limits import parse
from limits.storage import MemoryStorage
from limits.strategies import FixedWindowRateLimiter

from api.client_ip import client_ip

COOKIE_NAME = "tb_admin_session"
SESSION_SECONDS = 12 * 60 * 60
DEFAULT_ADMIN_LIMIT = "30/minute"
CSRF_HEADER = "X-CSRF-Token"
NO_CACHE_HEADERS = {
    "Cache-Control": "no-store",
    "X-Robots-Tag": "noindex, nofollow",
}


def admin_token() -> str:
    return os.environ.get("ADMIN_TOKEN", "").strip()


def admin_limit() -> str:
    return os.environ.get("RATE_LIMIT_ADMIN") or DEFAULT_ADMIN_LIMIT


def now() -> float:
    return time.time()


def _session_key(token: str) -> bytes:
    return hmac.new(token.encode(), b"trendbyte-admin-session-v1", hashlib.sha256).digest()


def _sign(token: str, payload: str) -> str:
    return hmac.new(_session_key(token), payload.encode(), hashlib.sha256).hexdigest()


def token_matches(candidate: str, token: str) -> bool:
    """Constant-time token comparison (hashing first hides the length too)."""
    a = hashlib.sha256(candidate.encode()).digest()
    b = hashlib.sha256(token.encode()).digest()
    return hmac.compare_digest(a, b)


def safe_equal(a: str, b: str) -> bool:
    return hmac.compare_digest(a.encode(), b.encode())


def make_session(token: str, issued_at: float | None = None) -> str:
    expires = int((now() if issued_at is None else issued_at) + SESSION_SECONDS)
    payload = f"{expires}.{secrets.token_hex(16)}"
    return f"{payload}.{_sign(token, payload)}"


def read_session(cookie: str | None, token: str) -> str | None:
    """The session nonce when the cookie is genuine and unexpired, else None."""
    if not cookie:
        return None
    parts = cookie.split(".")
    if len(parts) != 3:
        return None
    expires, nonce, signature = parts
    if not safe_equal(signature, _sign(token, f"{expires}.{nonce}")):
        return None
    try:
        if int(expires) < now():
            return None
    except ValueError:
        return None
    return nonce


def csrf_token(token: str, nonce: str) -> str:
    return _sign(token, f"csrf|{nonce}")


@dataclass(frozen=True)
class Actor:
    name: str  # "admin:bearer" or "admin:session"
    nonce: str | None = None  # session nonce; None for bearer


def require_enabled() -> None:
    """Feature switch: a missing ADMIN_TOKEN makes /admin look like it does not exist."""
    if not admin_token():
        raise HTTPException(status_code=404, detail="Not Found")


_storage = MemoryStorage()
_strategy = FixedWindowRateLimiter(_storage)


def reset_admin_limit() -> None:
    _storage.reset()


def enforce_admin_limit(request: Request) -> None:
    """Strict per-client limit on every admin route (including failed logins).

    Always on, independent of RATE_LIMIT_ENABLED: it is the brute-force guard for the
    admin token, so it must not depend on the public API's rate-limit rollout.
    """
    item = parse(admin_limit())
    key = client_ip(request)
    if not _strategy.hit(item, "admin", key):
        reset_at, _ = _strategy.get_window_stats(item, "admin", key)
        retry = max(1, math.ceil(float(reset_at) - now()))
        raise HTTPException(
            status_code=429, detail="Rate limit exceeded", headers={"Retry-After": str(retry)}
        )


def session_actor(request: Request) -> Actor | None:
    token = admin_token()
    nonce = read_session(request.cookies.get(COOKIE_NAME), token) if token else None
    return Actor("admin:session", nonce) if nonce else None


def bearer_actor(request: Request) -> Actor | None:
    token = admin_token()
    header = request.headers.get("Authorization", "")
    scheme, _, value = header.partition(" ")
    if token and scheme.lower() == "bearer" and value and token_matches(value.strip(), token):
        return Actor("admin:bearer")
    return None


def _unauthorized() -> HTTPException:
    return HTTPException(
        status_code=401, detail="Unauthorized", headers={"WWW-Authenticate": "Bearer"}
    )


def authenticate_api(request: Request) -> Actor:
    """Bearer token, or a session cookie plus a matching CSRF header on unsafe methods."""
    actor = bearer_actor(request)
    if actor:
        return actor
    actor = session_actor(request)
    if actor is None:
        raise _unauthorized()
    if request.method not in ("GET", "HEAD", "OPTIONS"):
        expected = csrf_token(admin_token(), actor.nonce or "")
        supplied = request.headers.get(CSRF_HEADER, "")
        if not supplied or not safe_equal(supplied, expected):
            raise HTTPException(status_code=403, detail="CSRF token missing or invalid")
    return actor
