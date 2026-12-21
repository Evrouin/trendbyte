"""Origin lock: requests must carry X-Origin-Secret when ORIGIN_SECRET is set."""

from __future__ import annotations

import importlib
from collections.abc import Iterator

import pytest
from fastapi import Request
from fastapi.testclient import TestClient

from api import cache, security
from api.ratelimit import limiter, reset_heavy_limit

app_module = importlib.import_module("api.app")


@pytest.fixture(autouse=True)
def _env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setattr(security, "HMAC_SECRET", "")
    monkeypatch.setattr(security, "HMAC_SECRET_PREVIOUS", "")
    monkeypatch.delenv("ORIGIN_SECRET", raising=False)
    monkeypatch.delenv("RATE_LIMIT_ENABLED", raising=False)
    limiter.reset()
    reset_heavy_limit()
    cache._cache.clear()
    yield
    limiter.reset()
    cache._cache.clear()


@pytest.fixture
def client() -> Iterator[TestClient]:
    app = app_module.create_app()

    @app.get("/_probe")
    async def probe(request: Request) -> dict[str, bool]:
        return {"has_secret_header": "x-origin-secret" in request.headers}

    with TestClient(app, raise_server_exceptions=False) as c:
        yield c


def test_unset_means_no_check(client: TestClient) -> None:
    assert client.get("/_probe").status_code == 200


def test_missing_header_is_403(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ORIGIN_SECRET", "o-secret")
    resp = client.get("/_probe")
    assert resp.status_code == 403
    assert resp.json() == {"error": "Forbidden"}


def test_wrong_header_is_403(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ORIGIN_SECRET", "o-secret")
    assert client.get("/_probe", headers={"X-Origin-Secret": "nope"}).status_code == 403


def test_correct_header_passes_and_is_stripped(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ORIGIN_SECRET", "o-secret")
    resp = client.get("/_probe", headers={"X-Origin-Secret": "o-secret"})
    assert resp.status_code == 200
    assert resp.json() == {"has_secret_header": False}


def test_health_is_exempt(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ORIGIN_SECRET", "o-secret")
    assert client.get("/health").status_code != 403


def test_runs_before_rate_limit_and_hmac(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ORIGIN_SECRET", "o-secret")
    monkeypatch.setattr(security, "HMAC_SECRET", "h")
    # Unsigned and without the origin secret: the origin lock answers, not HMAC (401).
    assert client.get("/api/trends").status_code == 403
