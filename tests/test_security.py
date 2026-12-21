"""Tests for HMAC request signing middleware."""

from __future__ import annotations

import hashlib
import hmac
import time
from unittest.mock import patch

from fastapi.testclient import TestClient


def _make_signature(secret: str, method: str, path: str, timestamp: int) -> str:
    message = f"{timestamp}{method}{path}"
    return hmac.new(secret.encode(), message.encode(), hashlib.sha256).hexdigest()


@patch("api.security.HMAC_SECRET", "test-secret")
def test_valid_signature():
    from api import app

    client = TestClient(app, raise_server_exceptions=False)
    ts = int(time.time())
    sig = _make_signature("test-secret", "GET", "/api/trends", ts)
    resp = client.get("/api/trends", headers={"X-Timestamp": str(ts), "X-Signature": sig})
    assert resp.status_code != 401


@patch("api.security.HMAC_SECRET", "test-secret")
def test_invalid_signature():
    from api import app

    client = TestClient(app, raise_server_exceptions=False)
    ts = int(time.time())
    resp = client.get("/api/trends", headers={"X-Timestamp": str(ts), "X-Signature": "invalid"})
    assert resp.status_code == 401


@patch("api.security.HMAC_SECRET", "test-secret")
def test_expired_timestamp():
    from api import app

    client = TestClient(app, raise_server_exceptions=False)
    ts = int(time.time()) - 600  # 10 minutes ago
    sig = _make_signature("test-secret", "GET", "/api/trends", ts)
    resp = client.get("/api/trends", headers={"X-Timestamp": str(ts), "X-Signature": sig})
    assert resp.status_code == 401


def test_middleware_accepts_previous_secret_during_rotation(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    import hashlib
    import hmac
    import time

    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from api import security

    monkeypatch.setattr(security, "HMAC_SECRET", "new")
    monkeypatch.setattr(security, "HMAC_SECRET_PREVIOUS", "old")
    app = FastAPI()
    app.add_middleware(security.HMACMiddleware)

    @app.get("/api/x")
    async def x() -> dict[str, bool]:
        return {"ok": True}

    def signed(secret: str) -> dict[str, str]:
        ts = str(int(time.time()))
        sig = hmac.new(secret.encode(), f"{ts}GET/api/x".encode(), hashlib.sha256).hexdigest()
        return {"X-Timestamp": ts, "X-Signature": sig}

    c = TestClient(app)
    assert c.get("/api/x", headers=signed("new")).status_code == 200
    assert c.get("/api/x", headers=signed("old")).status_code == 200
    assert c.get("/api/x", headers=signed("other")).status_code == 401
    monkeypatch.setattr(security, "HMAC_SECRET_PREVIOUS", "")
    assert c.get("/api/x", headers=signed("old")).status_code == 401
