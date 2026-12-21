"""Review admin: JSON API and the HTML page used to review model output.

Off unless ``ADMIN_TOKEN`` is set (every route is then a 404). Lives under ``/admin``,
not ``/api``, so it is outside the dashboard proxy's allow-list and HMAC signing.
See ``api/admin_auth.py`` for the auth design.
"""

from __future__ import annotations

import json
import re
import secrets
from collections.abc import Callable, Coroutine
from pathlib import Path
from typing import Any, Literal
from urllib.parse import parse_qs, urlparse

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from fastapi.routing import APIRoute
from jinja2 import Environment, FileSystemLoader, select_autoescape
from psycopg import AsyncConnection
from pydantic import BaseModel, Field, model_validator

from api import admin_auth
from api.admin_auth import Actor
from api.database import get_db

Conn = AsyncConnection[dict[str, Any]]

TEMPLATES_DIR = Path(__file__).resolve().parents[2] / "templates"
_env = Environment(
    loader=FileSystemLoader(TEMPLATES_DIR),
    autoescape=select_autoescape(["html"]),
    auto_reload=False,
)

MAX_BATCH = 200
SAMPLES_PER_CANDIDATE = 3


class AdminRoute(APIRoute):
    """Adds no-store and noindex headers to every admin response, errors included."""

    def get_route_handler(self) -> Callable[[Request], Coroutine[Any, Any, Response]]:
        original = super().get_route_handler()

        async def handler(request: Request) -> Response:
            try:
                response = await original(request)
            except HTTPException as exc:
                exc.headers = {**(exc.headers or {}), **admin_auth.NO_CACHE_HEADERS}
                raise
            for key, value in admin_auth.NO_CACHE_HEADERS.items():
                response.headers[key] = value
            return response

        return handler


router = APIRouter(
    prefix="/admin",
    tags=["admin"],
    route_class=AdminRoute,
    include_in_schema=False,
    dependencies=[Depends(admin_auth.require_enabled), Depends(admin_auth.enforce_admin_limit)],
)


# ---------------------------------------------------------------- helpers


def _pattern(alias: str) -> str:
    """Case-insensitive Postgres regex matching ``alias`` as a whole token."""
    escaped = re.sub(r"([^A-Za-z0-9 ])", r"\\\1", alias)
    return f"(^|[^[:alnum:]]){escaped}($|[^[:alnum:]])"


_MENTION_TEXT = "(m.name || ' ' || COALESCE(m.description, ''))"


def _safe_url(url: str | None) -> str | None:
    if not url:
        return None
    return url if urlparse(url).scheme in ("http", "https") else None


async def _mention_counts(conn: Conn, aliases: list[str]) -> dict[str, int]:
    if not aliases:
        return {}
    cur = await conn.execute(
        "SELECT a.alias, COUNT(m.id) AS n"
        " FROM unnest(%s::text[], %s::text[]) AS a(alias, pat)"
        f" LEFT JOIN mentions m ON {_MENTION_TEXT} ~* a.pat"
        " GROUP BY a.alias",
        (aliases, [_pattern(a) for a in aliases]),
    )
    return {r["alias"]: int(r["n"]) for r in await cur.fetchall()}


async def _samples(conn: Conn, alias: str) -> list[dict[str, str | None]]:
    cur = await conn.execute(
        f"SELECT m.name, m.url FROM mentions m WHERE {_MENTION_TEXT} ~* %s"
        " ORDER BY m.collected_at DESC NULLS LAST, m.id DESC LIMIT %s",
        (_pattern(alias), SAMPLES_PER_CANDIDATE),
    )
    return [{"title": r["name"], "url": _safe_url(r["url"])} for r in await cur.fetchall()]


async def _audit(
    conn: Conn, actor: Actor, action: str, target: str, detail: dict[str, Any]
) -> None:
    await conn.execute(
        "INSERT INTO review_audit (actor, action, target, detail) VALUES (%s, %s, %s, %s::jsonb)",
        (actor.name, action, target, json.dumps(detail)),
    )


def _uncertainty(score: float | None) -> float | None:
    return None if score is None else round(1 - abs(2 * score - 1), 6)


# ---------------------------------------------------------------- JSON API

api = APIRouter(
    prefix="/api", route_class=AdminRoute, dependencies=[Depends(admin_auth.authenticate_api)]
)


@api.get("/candidates")
async def list_candidates(
    order: Literal["uncertain", "score", "mentions"] = "uncertain",
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    conn: Conn = Depends(get_db),
) -> dict[str, Any]:
    base = (
        "SELECT a.alias, a.source, a.model_score, t.canonical_name"
        " FROM tech_aliases a JOIN tech_names t ON t.id = a.tech_id"
        " WHERE a.status = 'candidate'"
    )
    counts: dict[str, int]
    if order == "mentions":
        # Mention counts are computed, not stored, so ranking by them scans every candidate.
        rows = await (await conn.execute(base)).fetchall()
        counts = await _mention_counts(conn, [r["alias"] for r in rows])
        rows.sort(key=lambda r: (-counts[r["alias"]], r["alias"]))
        rows = rows[offset : offset + limit]
    else:
        ordering = (
            "ABS(2 * a.model_score - 1) ASC NULLS LAST, a.alias"
            if order == "uncertain"
            else "a.model_score DESC NULLS LAST, a.alias"
        )
        rows = await (
            await conn.execute(f"{base} ORDER BY {ordering} LIMIT %s OFFSET %s", (limit, offset))
        ).fetchall()
        counts = await _mention_counts(conn, [r["alias"] for r in rows])
    items = []
    for r in rows:
        score = None if r["model_score"] is None else float(r["model_score"])
        items.append(
            {
                "alias": r["alias"],
                "canonical_name": r["canonical_name"],
                "source": r["source"],
                "model_score": score,
                "uncertainty": _uncertainty(score),
                "mentions": counts.get(r["alias"], 0),
                "samples": await _samples(conn, r["alias"]),
            }
        )
    return {"order": order, "limit": limit, "offset": offset, "items": items}


class CandidateDecision(BaseModel):
    approve: list[str] = Field(default_factory=list, max_length=MAX_BATCH)
    reject: list[str] = Field(default_factory=list, max_length=MAX_BATCH)
    note: str | None = Field(default=None, max_length=500)

    @model_validator(mode="after")
    def _disjoint(self) -> CandidateDecision:
        both = {a.strip().lower() for a in self.approve} & {a.strip().lower() for a in self.reject}
        if both:
            raise ValueError(f"alias in both approve and reject: {sorted(both)}")
        return self


@api.post("/candidates/decide")
async def decide_candidates(
    body: CandidateDecision,
    actor: Actor = Depends(admin_auth.authenticate_api),
    conn: Conn = Depends(get_db),
) -> dict[str, list[str]]:
    result: dict[str, list[str]] = {"approved": [], "rejected": [], "skipped": []}
    for aliases, status, key in (
        (body.approve, "approved", "approved"),
        (body.reject, "rejected", "rejected"),
    ):
        for alias in aliases:
            # Same rule as src.ml.review.decide_aliases: only rows still 'candidate' change.
            row = await (
                await conn.execute(
                    "UPDATE tech_aliases SET status = %s, reviewed_at = NOW(), review_note = %s"
                    " WHERE lower(alias) = lower(%s) AND status = 'candidate' RETURNING alias",
                    (status, body.note or "manual", alias.strip()),
                )
            ).fetchone()
            if row is None:
                result["skipped"].append(alias)
                continue
            result[key].append(row["alias"])
            await _audit(
                conn, actor, f"alias.{status}", row["alias"], {"note": body.note, "via": "admin"}
            )
    return result


@api.get("/categories/suggestions")
async def list_suggestions(
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    conn: Conn = Depends(get_db),
) -> dict[str, Any]:
    rows = await (
        await conn.execute(
            "SELECT cs.tech_id, t.canonical_name, sc.name AS suggested_category,"
            " cs.confidence, cc.name AS current_category, t.category_status,"
            " COALESCE((SELECT array_agg(a.alias ORDER BY a.alias) FROM tech_aliases a"
            "           WHERE a.tech_id = t.id AND a.status = 'approved'), '{}') AS aliases"
            " FROM category_suggestions cs"
            " JOIN tech_names t ON t.id = cs.tech_id"
            " LEFT JOIN categories sc ON sc.id = cs.category_id"
            " LEFT JOIN categories cc ON cc.id = t.category_id"
            " ORDER BY cs.confidence DESC NULLS LAST, t.canonical_name LIMIT %s OFFSET %s",
            (limit, offset),
        )
    ).fetchall()
    cats = await (await conn.execute("SELECT name FROM categories ORDER BY name")).fetchall()
    items = [
        {**r, "confidence": None if r["confidence"] is None else float(r["confidence"])}
        for r in rows
    ]
    return {
        "limit": limit,
        "offset": offset,
        "items": items,
        "categories": [c["name"] for c in cats],
    }


class CategorySet(BaseModel):
    tech_id: int
    category: str = Field(max_length=100)


class CategoryDecision(BaseModel):
    accept: list[int] = Field(default_factory=list, max_length=MAX_BATCH)
    reject: list[int] = Field(default_factory=list, max_length=MAX_BATCH)
    set: list[CategorySet] = Field(default_factory=list, max_length=MAX_BATCH)

    @model_validator(mode="after")
    def _disjoint(self) -> CategoryDecision:
        groups = [set(self.accept), set(self.reject), {s.tech_id for s in self.set}]
        seen: set[int] = set()
        for group in groups:
            if seen & group:
                raise ValueError("a tech_id may appear in only one of accept, reject, set")
            seen |= group
        return self


async def _apply_category(conn: Conn, tech_id: int, category_id: int) -> str | None:
    """Approve ``category_id`` for the tech; returns its name, or None when it does not exist."""
    row = await (
        await conn.execute(
            "UPDATE tech_names SET category_id = %s, category_status = 'approved',"
            " category_reviewed_at = NOW() WHERE id = %s RETURNING canonical_name",
            (category_id, tech_id),
        )
    ).fetchone()
    if row is None:
        return None
    # Keywords for the approved aliases move with the category, so they cannot keep
    # voting for an earlier one.
    await conn.execute(
        "UPDATE category_keywords SET status = 'legacy' WHERE status = 'approved'"
        " AND category_id <> %s AND keyword IN"
        " (SELECT lower(alias) FROM tech_aliases WHERE tech_id = %s AND status = 'approved')",
        (category_id, tech_id),
    )
    await conn.execute(
        "INSERT INTO category_keywords (category_id, keyword, status)"
        " SELECT %s, lower(alias), 'approved' FROM tech_aliases"
        " WHERE tech_id = %s AND status = 'approved'"
        " ON CONFLICT (category_id, keyword) DO UPDATE SET status = 'approved'",
        (category_id, tech_id),
    )
    await conn.execute("DELETE FROM category_suggestions WHERE tech_id = %s", (tech_id,))
    return str(row["canonical_name"])


@api.post("/categories/decide")
async def decide_categories(
    body: CategoryDecision,
    actor: Actor = Depends(admin_auth.authenticate_api),
    conn: Conn = Depends(get_db),
) -> dict[str, list[Any]]:
    result: dict[str, list[Any]] = {"accepted": [], "rejected": [], "set": [], "skipped": []}
    for tech_id in body.accept:
        sug = await (
            await conn.execute(
                "SELECT cs.category_id, c.name FROM category_suggestions cs"
                " JOIN categories c ON c.id = cs.category_id WHERE cs.tech_id = %s",
                (tech_id,),
            )
        ).fetchone()
        name = await _apply_category(conn, tech_id, sug["category_id"]) if sug else None
        if name is None or sug is None:
            result["skipped"].append(tech_id)
            continue
        result["accepted"].append(tech_id)
        await _audit(
            conn, actor, "category.accept", name, {"tech_id": tech_id, "category": sug["name"]}
        )
    for tech_id in body.reject:
        row = await (
            await conn.execute(
                "DELETE FROM category_suggestions cs USING tech_names t"
                " WHERE cs.tech_id = %s AND t.id = cs.tech_id"
                " RETURNING t.canonical_name, cs.category_id,"
                " (SELECT name FROM categories WHERE id = cs.category_id) AS category",
                (tech_id,),
            )
        ).fetchone()
        if row is None:
            result["skipped"].append(tech_id)
            continue
        result["rejected"].append(tech_id)
        await _audit(
            conn,
            actor,
            "category.reject",
            row["canonical_name"],
            {"tech_id": tech_id, "category": row["category"]},
        )
    for item in body.set:
        cat = await (
            await conn.execute("SELECT id FROM categories WHERE name = %s", (item.category,))
        ).fetchone()
        name = await _apply_category(conn, item.tech_id, cat["id"]) if cat else None
        if name is None:
            result["skipped"].append(item.tech_id)
            continue
        result["set"].append(item.tech_id)
        await _audit(
            conn, actor, "category.set", name, {"tech_id": item.tech_id, "category": item.category}
        )
    return result


@api.get("/audit")
async def list_audit(
    limit: int = Query(100, ge=1, le=500), conn: Conn = Depends(get_db)
) -> dict[str, Any]:
    rows = await (
        await conn.execute(
            "SELECT id, at, actor, action, target, detail FROM review_audit"
            " ORDER BY at DESC, id DESC LIMIT %s",
            (limit,),
        )
    ).fetchall()
    return {"limit": limit, "items": [{**r, "at": r["at"].isoformat()} for r in rows]}


router.include_router(api)


# ---------------------------------------------------------------- HTML


def _page(template: str, status_code: int = 200, **context: Any) -> HTMLResponse:
    nonce = secrets.token_urlsafe(16)
    html = _env.get_template(template).render(nonce=nonce, **context)
    response = HTMLResponse(html, status_code=status_code)
    response.headers["Content-Security-Policy"] = (
        "default-src 'none'; "
        f"script-src 'nonce-{nonce}'; style-src 'nonce-{nonce}'; "
        "connect-src 'self'; form-action 'self'; base-uri 'none'; frame-ancestors 'none'"
    )
    return response


async def _form(request: Request) -> dict[str, str]:
    raw = (await request.body()).decode("utf-8", errors="replace")
    return {k: v[0] for k, v in parse_qs(raw, keep_blank_values=True).items()}


@router.get("", response_class=HTMLResponse)
async def admin_page(request: Request) -> HTMLResponse:
    actor = admin_auth.session_actor(request)
    if actor is None:
        return _page("admin_login.html", error=None)
    csrf = admin_auth.csrf_token(admin_auth.admin_token(), actor.nonce or "")
    return _page("admin.html", csrf=csrf)


@router.post("/login", response_model=None)
async def login(request: Request) -> Response:
    # No CSRF token here: there is no session yet, and the cookie is SameSite=Strict.
    supplied = (await _form(request)).get("token", "")
    token = admin_auth.admin_token()
    if not supplied or not admin_auth.token_matches(supplied, token):
        return _page("admin_login.html", status_code=401, error="Invalid token")
    response = RedirectResponse("/admin", status_code=303)
    response.set_cookie(
        admin_auth.COOKIE_NAME,
        admin_auth.make_session(token),
        max_age=admin_auth.SESSION_SECONDS,
        httponly=True,
        secure=True,
        samesite="strict",
        path="/admin",
    )
    return response


@router.post("/logout", response_model=None)
async def logout(request: Request) -> Response:
    actor = admin_auth.session_actor(request)
    if actor is None:
        raise HTTPException(status_code=401, detail="Unauthorized")
    expected = admin_auth.csrf_token(admin_auth.admin_token(), actor.nonce or "")
    if not admin_auth.safe_equal((await _form(request)).get("csrf_token", ""), expected):
        raise HTTPException(status_code=403, detail="CSRF token missing or invalid")
    response = RedirectResponse("/admin", status_code=303)
    response.delete_cookie(admin_auth.COOKIE_NAME, path="/admin", secure=True, httponly=True)
    return response
