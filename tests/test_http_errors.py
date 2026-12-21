"""Route HTTP errors keep the API's {"error": ...} body and their real status code."""

from __future__ import annotations

from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from starlette.exceptions import HTTPException as StarletteHTTPException

from api.errors import http_exception_handler


def _client() -> TestClient:
    app = FastAPI()
    app.add_exception_handler(StarletteHTTPException, http_exception_handler)  # type: ignore[arg-type]

    @app.get("/missing")
    async def missing() -> None:
        raise HTTPException(status_code=404, detail="Trend not found")

    return TestClient(app)


def test_not_found_is_404_with_error_body() -> None:
    r = _client().get("/missing")
    assert r.status_code == 404
    assert r.json() == {"error": "Trend not found"}


def test_unknown_route_uses_same_shape() -> None:
    r = _client().get("/nope")
    assert r.status_code == 404
    assert "error" in r.json()


def test_app_registers_http_handler() -> None:
    import importlib

    app_module = importlib.import_module("api.app")
    app = app_module.create_app()
    assert app.exception_handlers[StarletteHTTPException] is http_exception_handler
