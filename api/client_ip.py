"""Resolve the end-user IP used as the rate-limit key.

Sources, in order:

1. A trusted proxy (the dashboard's server-side proxy) signs its request with the
   HMAC secret and passes the end-user IP in ``X-Client-IP``. Only a valid signature
   makes that header trustworthy, because only the proxy holds the secret.
2. ``CLIENT_IP_HEADER`` (default ``CF-Connecting-IP``): the API is served through
   Cloudflare, which sets this header to the visitor's IP on every request. Behind
   Cloudflare the right-most ``X-Forwarded-For`` entry is a Cloudflare edge address
   shared by many visitors, so it must not be the key. Caveat: a caller that reaches
   the Render origin directly (bypassing Cloudflare) can set this header, so when
   ``ORIGIN_SECRET`` is set the header is used only on requests carrying that secret.
   Set ``CLIENT_IP_HEADER=`` (empty) to disable.
3. ``X-Forwarded-For`` counted from the RIGHT. Each proxy appends the address it
   received the connection from, so the right-most ``TRUSTED_PROXY_HOPS`` entries were
   written by infrastructure we control (Render's proxy: 1 hop). A client can put
   anything it likes at the LEFT of the header (``X-Forwarded-For: 1.2.3.4`` is
   forwarded as ``1.2.3.4, <real ip>``), so the left-most entry is attacker
   controlled and would let one caller mint a fresh rate-limit budget per request.

Falls back to the socket peer address, then ``"unknown"``.
"""

from __future__ import annotations

import ipaddress
import os

from starlette.requests import Request

from api import security
from api.origin import origin_verified

DEFAULT_TRUSTED_PROXY_HOPS = 1
DEFAULT_CLIENT_IP_HEADER = "CF-Connecting-IP"


def _valid_ip(value: str | None) -> str | None:
    if not value:
        return None
    try:
        return str(ipaddress.ip_address(value.strip()))
    except ValueError:
        return None


def _trusted_hops() -> int:
    try:
        return max(0, int(os.environ.get("TRUSTED_PROXY_HOPS", DEFAULT_TRUSTED_PROXY_HOPS)))
    except ValueError:
        return DEFAULT_TRUSTED_PROXY_HOPS


def _signed(request: Request) -> bool:
    return security.verify_any(
        request.headers.get("X-Timestamp", ""),
        request.headers.get("X-Signature", ""),
        request.method,
        request.url.path,
    )


def _client_ip_header() -> str:
    return os.environ.get("CLIENT_IP_HEADER", DEFAULT_CLIENT_IP_HEADER).strip()


def client_ip(request: Request) -> str:
    if _signed(request):
        forwarded = _valid_ip(request.headers.get("X-Client-IP"))
        if forwarded:
            return forwarded

    header_name = _client_ip_header()
    # Only trust the CDN header when the request provably came through the CDN.
    if header_name and origin_verified(request):
        from_edge = _valid_ip(request.headers.get(header_name))
        if from_edge:
            return from_edge

    hops = _trusted_hops()
    header = request.headers.get("X-Forwarded-For")
    if hops and header:
        entries = [e.strip() for e in header.split(",")]
        if len(entries) >= hops:
            ip = _valid_ip(entries[-hops])
            if ip:
                return ip

    return _valid_ip(request.client.host if request.client else None) or "unknown"
