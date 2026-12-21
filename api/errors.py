from __future__ import annotations

import logging

from fastapi import Request
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

logger = logging.getLogger(__name__)


async def global_exception_handler(request: Request, exc: Exception) -> JSONResponse:
    logger.error("Unhandled exception: %s", exc, exc_info=True)
    return JSONResponse({"error": "Internal server error"}, status_code=500)


async def http_exception_handler(request: Request, exc: StarletteHTTPException) -> JSONResponse:
    """Keep the API's error shape ({"error": ...}) for 4xx/5xx raised by routes."""
    return JSONResponse({"error": exc.detail}, status_code=exc.status_code, headers=exc.headers)
