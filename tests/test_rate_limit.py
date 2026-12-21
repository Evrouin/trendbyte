"""Rate limiting is enforced per client IP, with the API error shape."""

from __future__ import annotations

import hashlib
import hmac
import importlib
import time
from collections.abc import Iterator
from typing import Any

import pytest
from fastapi.testclient import TestClient

from api import cache, security
from api.ratelimit import limiter, reset_heavy_limit

app_module = importlib.import_module("api.app")
trends_module = importlib.import_module("api.routes.trends")


@pytest.fixture(autouse=True)
def _env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setattr(security, "HMAC_SECRET", "")
    monkeypatch.setattr(security, "HMAC_SECRET_PREVIOUS", "")
    monkeypatch.delenv("TRUSTED_PROXY_HOPS", raising=False)
    monkeypatch.setenv("CLIENT_IP_HEADER", "")
    monkeypatch.setenv("RATE_LIMIT_ENABLED", "true")
    monkeypatch.setenv("RATE_LIMIT", "3/minute")
    monkeypatch.setenv("RATE_LIMIT_HEAVY", "2/minute")
    limiter.reset()
    reset_heavy_limit()
    cache._cache.clear()
    yield
    limiter.reset()
    reset_heavy_limit()
    cache._cache.clear()


@pytest.fixture
def client() -> Iterator[TestClient]:
    with TestClient(app_module.create_app(), raise_server_exceptions=False) as c:
        yield c


def _xff(ip: str) -> dict[str, str]:
    return {"X-Forwarded-For": ip}


def test_fourth_request_is_429_with_error_shape_and_retry_after(client: TestClient) -> None:
    for _ in range(3):
        assert client.get("/api/trends/names", headers=_xff("203.0.113.1")).status_code != 429
    resp = client.get("/api/trends/names", headers=_xff("203.0.113.1"))
    assert resp.status_code == 429
    assert resp.json() == {"error": "Rate limit exceeded"}
    assert 1 <= int(resp.headers["Retry-After"]) <= 60


def test_clients_have_separate_budgets(client: TestClient) -> None:
    for _ in range(3):
        client.get("/api/trends/names", headers=_xff("203.0.113.1"))
    assert client.get("/api/trends/names", headers=_xff("203.0.113.1")).status_code == 429
    assert client.get("/api/trends/names", headers=_xff("203.0.113.2")).status_code != 429


def test_spoofed_left_xff_entries_share_one_budget(client: TestClient) -> None:
    for i in range(3):
        resp = client.get("/api/trends/names", headers=_xff(f"9.9.9.{i}, 203.0.113.1"))
        assert resp.status_code != 429
    resp = client.get("/api/trends/names", headers=_xff("9.9.9.99, 203.0.113.1"))
    assert resp.status_code == 429


def test_signed_request_uses_x_client_ip(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(security, "HMAC_SECRET", "k")
    path = "/api/trends/names"

    def signed(ip: str) -> dict[str, str]:
        ts = str(int(time.time()))
        sig = hmac.new(b"k", f"{ts}GET{path}".encode(), hashlib.sha256).hexdigest()
        # same proxy connection (XFF identical), different end users
        return {
            "X-Timestamp": ts,
            "X-Signature": sig,
            "X-Client-IP": ip,
            "X-Forwarded-For": "10.9.9.9",
        }

    for _ in range(3):
        assert client.get(path, headers=signed("198.51.100.7")).status_code != 429
    assert client.get(path, headers=signed("198.51.100.7")).status_code == 429
    assert client.get(path, headers=signed("198.51.100.8")).status_code != 429


@pytest.mark.parametrize("path", ["/health", "/", "/docs", "/openapi.json", "/redoc"])
def test_exempt_paths_are_never_limited(client: TestClient, path: str) -> None:
    for _ in range(10):
        assert client.get(path, headers=_xff("203.0.113.1")).status_code != 429


def test_heavy_limit_applies_to_correlations_even_when_cached(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = 0

    async def fake() -> list[dict[str, Any]]:
        nonlocal calls
        calls += 1
        return []

    monkeypatch.setattr(trends_module, "correlations_cached", fake)
    statuses = [
        client.get("/api/correlations", headers=_xff("203.0.113.1")).status_code for _ in range(3)
    ]
    assert statuses == [200, 200, 429]
    assert calls == 1  # second request was served from @cached, limit still counted


def test_heavy_429_has_error_shape_and_retry_after(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def fake() -> list[dict[str, Any]]:
        return []

    monkeypatch.setattr(trends_module, "correlations_cached", fake)
    for _ in range(2):
        client.get("/api/correlations", headers=_xff("203.0.113.1"))
    resp = client.get("/api/correlations", headers=_xff("203.0.113.1"))
    assert resp.status_code == 429
    assert resp.json() == {"error": "Rate limit exceeded"}
    assert 1 <= int(resp.headers["Retry-After"]) <= 60


def test_heavy_limit_applies_to_trend_detail(client: TestClient) -> None:
    statuses = [
        client.get("/api/trends/python", headers=_xff("203.0.113.1")).status_code for _ in range(3)
    ]
    assert statuses[2] == 429
    assert 429 not in statuses[:2]


def test_disabled_by_default_never_limits(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("RATE_LIMIT_ENABLED")
    for _ in range(6):
        assert client.get("/api/trends/names", headers=_xff("203.0.113.9")).status_code != 429
    for _ in range(4):
        assert client.get("/api/correlations", headers=_xff("203.0.113.9")).status_code != 429


def test_cloudflare_visitor_ip_is_the_key(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CLIENT_IP_HEADER", "CF-Connecting-IP")
    edge = {"X-Forwarded-For": "198.51.100.7"}  # same Cloudflare edge for both visitors
    for _ in range(3):
        client.get("/api/trends/names", headers={**edge, "CF-Connecting-IP": "203.0.113.1"})
    a = client.get("/api/trends/names", headers={**edge, "CF-Connecting-IP": "203.0.113.1"})
    b = client.get("/api/trends/names", headers={**edge, "CF-Connecting-IP": "203.0.113.2"})
    assert a.status_code == 429
    assert b.status_code != 429


def test_limited_routes_report_limit_and_remaining(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def fake() -> list[dict[str, Any]]:
        return []

    monkeypatch.setattr(trends_module, "correlations_cached", fake)
    first = client.get("/api/correlations", headers=_xff("203.0.113.1"))
    assert first.status_code == 200
    assert first.headers["X-RateLimit-Limit"] == "3"
    assert first.headers["X-RateLimit-Remaining"] == "2"
    assert "Retry-After" not in first.headers
    second = client.get("/api/correlations", headers=_xff("203.0.113.1"))
    assert second.headers["X-RateLimit-Remaining"] == "1"


def test_exempt_and_disabled_have_no_rate_limit_headers(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert "X-RateLimit-Limit" not in client.get("/health").headers
    monkeypatch.setenv("RATE_LIMIT_ENABLED", "false")
    assert "X-RateLimit-Limit" not in client.get("/api/trends/names").headers


def test_429_keeps_retry_after(client: TestClient) -> None:
    for _ in range(3):
        client.get("/api/trends/names", headers=_xff("203.0.113.1"))
    resp = client.get("/api/trends/names", headers=_xff("203.0.113.1"))
    assert resp.status_code == 429
    assert 1 <= int(resp.headers["Retry-After"]) <= 60


def test_startup_logs_effective_settings_without_secrets(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(security, "HMAC_SECRET", "hmac-value-xyz")
    monkeypatch.setenv("ORIGIN_SECRET", "origin-value-xyz")
    with caplog.at_level("INFO", logger="api.app"), TestClient(app_module.create_app()):
        pass
    line = next(r.getMessage() for r in caplog.records if "rate limiting:" in r.getMessage())
    assert "enabled=True default=3/minute heavy=2/minute" in line
    assert "hmac=True hmac_previous=False origin_lock=True" in line
    assert "xyz" not in line


def test_key_stats_log_aggregates_only(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    from api import ratelimit

    stats = ratelimit.KeyStats()
    for key in ("203.0.113.1", "203.0.113.1", "203.0.113.2"):
        stats.record(key)
    monkeypatch.setattr(ratelimit, "WINDOW_SECONDS", 0)
    with caplog.at_level("INFO", logger="api.ratelimit"):
        stats.record("203.0.113.2")
    msg = caplog.records[-1].getMessage()
    assert "distinct=2 max_hits_per_key=2" in msg
    assert "203.0.113" not in msg
