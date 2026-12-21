"""Review admin: auth, candidate and category review, audit, rate limit."""

from __future__ import annotations

import importlib
import re
from collections.abc import Iterator
from typing import Any

import psycopg
import pytest
from fastapi.testclient import TestClient

from api import admin_auth, security
from api.ratelimit import limiter
from api.settings import get_settings

app_module = importlib.import_module("api.app")

TOKEN = "s3cret-admin-token"
BEARER = {"Authorization": f"Bearer {TOKEN}"}


@pytest.fixture(autouse=True)
def _env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setattr(security, "HMAC_SECRET", "")
    monkeypatch.setattr(security, "HMAC_SECRET_PREVIOUS", "")
    monkeypatch.setenv("ADMIN_TOKEN", TOKEN)
    monkeypatch.delenv("RATE_LIMIT_ENABLED", raising=False)
    limiter.reset()
    admin_auth.reset_admin_limit()
    yield
    limiter.reset()
    admin_auth.reset_admin_limit()


def _client(base: str = "https://testserver") -> TestClient:
    return TestClient(app_module.create_app(), base_url=base, raise_server_exceptions=False)


@pytest.fixture
def client() -> Iterator[TestClient]:
    """App without a database: enough for auth tests that fail before any query."""
    with _client() as c:
        yield c


@pytest.fixture
def dbclient(db_url: str, monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    monkeypatch.setenv("DATABASE_URL", db_url)
    get_settings.cache_clear()
    with _client() as c:
        yield c
    get_settings.cache_clear()


def _login(c: TestClient) -> str:
    resp = c.post("/admin/login", data={"token": TOKEN}, follow_redirects=False)
    assert resp.status_code == 303
    page = c.get("/admin")
    match = re.search(r'"([0-9a-f]{64})"', page.text)
    assert match
    return match.group(1)


# ------------------------------------------------------------------ auth


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("GET", "/admin"),
        ("GET", "/admin/api/candidates"),
        ("POST", "/admin/api/candidates/decide"),
        ("GET", "/admin/api/audit"),
        ("POST", "/admin/login"),
    ],
)
def test_feature_off_without_token(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, method: str, path: str
) -> None:
    monkeypatch.delenv("ADMIN_TOKEN")
    resp = client.request(method, path, headers=BEARER)
    assert resp.status_code == 404
    assert resp.json() == {"error": "Not Found"}


def test_blank_token_counts_as_unset(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ADMIN_TOKEN", "   ")
    assert client.get("/admin").status_code == 404


def test_admin_paths_are_not_under_api(client: TestClient) -> None:
    paths = {getattr(r, "path", "") for r in client.app.routes}  # type: ignore[attr-defined]
    admin_paths = {p for p in paths if "admin" in p}
    assert admin_paths
    assert all(p.startswith("/admin") for p in admin_paths)
    assert not any(p.startswith("/api/") and "admin" in p for p in paths)


def test_api_requires_credentials(client: TestClient) -> None:
    resp = client.get("/admin/api/candidates")
    assert resp.status_code == 401
    assert resp.headers["WWW-Authenticate"] == "Bearer"
    assert resp.json() == {"error": "Unauthorized"}


@pytest.mark.parametrize("header", ["Bearer wrong", "Bearer ", "Basic abc"])
def test_wrong_bearer_is_401(client: TestClient, header: str) -> None:
    resp = client.get("/admin/api/audit", headers={"Authorization": header})
    assert resp.status_code == 401


def test_login_page_for_anonymous_and_wrong_token(client: TestClient) -> None:
    page = client.get("/admin")
    assert page.status_code == 200
    assert 'name="token"' in page.text
    bad = client.post("/admin/login", data={"token": "nope"})
    assert bad.status_code == 401
    assert "tb_admin_session" not in bad.headers.get("set-cookie", "")


def test_login_sets_hardened_cookie_without_raw_token(client: TestClient) -> None:
    resp = client.post("/admin/login", data={"token": TOKEN}, follow_redirects=False)
    cookie = resp.headers["set-cookie"]
    assert "HttpOnly" in cookie
    assert "Secure" in cookie
    assert "SameSite=strict" in cookie or "samesite=strict" in cookie.lower()
    assert "Max-Age=43200" in cookie
    assert TOKEN not in cookie


def test_admin_page_headers_and_nonce(client: TestClient) -> None:
    _login(client)
    resp = client.get("/admin")
    assert resp.headers["X-Robots-Tag"].startswith("noindex")
    assert resp.headers["Cache-Control"] == "no-store"
    csp = resp.headers["Content-Security-Policy"]
    nonce = re.search(r"script-src 'nonce-([^']+)'", csp)
    assert nonce
    assert f'<script nonce="{nonce.group(1)}">' in resp.text
    assert "unsafe-inline" not in csp
    assert 'src="http' not in resp.text
    assert 'href="http' not in resp.text


def test_error_responses_also_carry_noindex(client: TestClient) -> None:
    resp = client.get("/admin/api/audit")
    assert resp.status_code == 401
    assert resp.headers["X-Robots-Tag"].startswith("noindex")
    assert resp.headers["Cache-Control"] == "no-store"


def test_session_cookie_authorizes_api_reads(client: TestClient) -> None:
    _login(client)
    assert client.get("/admin/api/audit").status_code != 401


def test_forged_and_tampered_cookies_rejected(client: TestClient) -> None:
    _login(client)
    good = client.cookies.get("tb_admin_session", path="/admin")
    assert good
    for forged in (good[:-1] + ("0" if good[-1] != "0" else "1"), "x.y.z", "", TOKEN):
        client.cookies.clear()
        client.cookies.set("tb_admin_session", forged, path="/admin")
        assert client.get("/admin/api/audit").status_code == 401


def test_session_signed_with_other_token_rejected(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    _login(client)
    monkeypatch.setenv("ADMIN_TOKEN", "rotated-token")
    assert client.get("/admin/api/audit").status_code == 401


def test_expired_session_is_rejected(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    _login(client)
    assert client.get("/admin/api/audit").status_code != 401
    real_now = admin_auth.now()
    monkeypatch.setattr(admin_auth, "now", lambda: real_now + 12 * 3600 + 60)
    assert client.get("/admin/api/audit").status_code == 401
    page = client.get("/admin")
    assert 'name="token"' in page.text  # back to the login form


def test_cookie_post_without_csrf_is_403(client: TestClient) -> None:
    _login(client)
    resp = client.post("/admin/api/candidates/decide", json={"approve": ["x"]})
    assert resp.status_code == 403
    wrong = client.post(
        "/admin/api/candidates/decide", json={"approve": ["x"]}, headers={"X-CSRF-Token": "bad"}
    )
    assert wrong.status_code == 403


def test_logout_requires_csrf_and_clears_cookie(client: TestClient) -> None:
    csrf = _login(client)
    assert client.post("/admin/logout", data={}).status_code == 403
    resp = client.post("/admin/logout", data={"csrf_token": csrf}, follow_redirects=False)
    assert resp.status_code == 303
    assert client.get("/admin/api/audit").status_code == 401


def test_admin_skips_hmac_signing(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(security, "HMAC_SECRET", "k")
    assert client.get("/admin").status_code == 200
    assert client.get("/api/trends/names").status_code == 401
    assert client.get("/administrator").status_code == 401  # prefix match is path-aware


# ------------------------------------------------------------------ rate limit


def test_admin_rate_limit_is_separate_and_strict(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("RATE_LIMIT_ENABLED", "true")
    monkeypatch.setenv("RATE_LIMIT", "1000/minute")
    monkeypatch.setenv("RATE_LIMIT_ADMIN", "3/minute")
    for _ in range(3):
        assert client.get("/admin/api/audit").status_code == 401
    resp = client.get("/admin/api/audit")
    assert resp.status_code == 429
    assert int(resp.headers["Retry-After"]) >= 1
    assert resp.json() == {"error": "Rate limit exceeded"}
    assert client.get("/health").status_code != 429


def test_failed_logins_are_rate_limited(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("RATE_LIMIT_ENABLED", "true")
    monkeypatch.setenv("RATE_LIMIT_ADMIN", "2/minute")
    codes = [client.post("/admin/login", data={"token": "x"}).status_code for _ in range(3)]
    assert codes == [401, 401, 429]


def test_admin_limit_applies_even_when_public_rate_limits_are_off(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("RATE_LIMIT_ENABLED", raising=False)
    monkeypatch.setenv("RATE_LIMIT_ADMIN", "2/minute")
    codes = [client.post("/admin/login", data={"token": "x"}).status_code for _ in range(3)]
    assert codes == [401, 401, 429]


# ------------------------------------------------------------------ data


def _seed(url: str) -> dict[str, int]:
    ids: dict[str, int] = {}
    with psycopg.connect(url) as c:
        for name, status, score, source in [
            ("sure-yes", "candidate", 0.98, "ner"),
            ("coin-flip", "candidate", 0.5, "ner"),
            ("lean-no", "candidate", 0.2, "ner"),
            ("unscored", "candidate", None, "ner"),
            ("done-one", "approved", 0.9, "manual"),
        ]:
            row = c.execute(
                "INSERT INTO tech_names (canonical_name) VALUES (%s) RETURNING id", (name,)
            ).fetchone()
            assert row
            ids[name] = row[0]
            c.execute(
                "INSERT INTO tech_aliases (tech_id, alias, source, status, model_score)"
                " VALUES (%s, %s, %s, %s, %s)",
                (row[0], name, source, status, score),
            )
        for i in range(5):
            c.execute(
                "INSERT INTO mentions (source, name, url, description)"
                " VALUES ('hackernews', %s, %s, '')",
                (f"Show HN: coin-flip number {i}", f"https://example.com/{i}"),
            )
        c.execute(
            "INSERT INTO mentions (source, name, url, description)"
            " VALUES ('hackernews', 'sure-yes launch', 'javascript:alert(1)', '')"
        )
        c.execute(
            "INSERT INTO mentions (source, name, url, description)"
            " VALUES ('hackernews', 'nothing to see with coin-flipper', 'https://x.io', '')"
        )
        c.commit()
    return ids


def test_candidates_most_uncertain_first_with_context(dbclient: TestClient, db_url: str) -> None:
    _seed(db_url)
    data = dbclient.get("/admin/api/candidates", headers=BEARER).json()
    assert [i["alias"] for i in data["items"]] == ["coin-flip", "lean-no", "sure-yes", "unscored"]
    top = data["items"][0]
    assert top["uncertainty"] == 1.0
    assert top["model_score"] == pytest.approx(0.5)
    assert top["canonical_name"] == "coin-flip"
    assert top["source"] == "ner"
    assert top["mentions"] == 5  # "coin-flipper" is a different token
    assert len(top["samples"]) == 3
    assert {s["url"] for s in top["samples"]} <= {f"https://example.com/{i}" for i in range(5)}
    sure = data["items"][2]
    assert sure["uncertainty"] == pytest.approx(0.04)
    assert sure["samples"][0]["url"] is None  # non-http(s) urls are dropped
    assert data["items"][3]["uncertainty"] is None


def test_candidates_other_orders_and_paging(dbclient: TestClient, db_url: str) -> None:
    _seed(db_url)
    by_score = dbclient.get("/admin/api/candidates?order=score", headers=BEARER).json()
    assert [i["alias"] for i in by_score["items"]][:3] == ["sure-yes", "coin-flip", "lean-no"]
    by_mentions = dbclient.get("/admin/api/candidates?order=mentions", headers=BEARER).json()
    assert by_mentions["items"][0]["alias"] == "coin-flip"
    page = dbclient.get("/admin/api/candidates?limit=1&offset=1", headers=BEARER).json()
    assert [i["alias"] for i in page["items"]] == ["lean-no"]
    assert dbclient.get("/admin/api/candidates?order=bogus", headers=BEARER).status_code == 422
    assert dbclient.get("/admin/api/candidates?limit=0", headers=BEARER).status_code == 422


def _status(url: str, alias: str) -> tuple[str, str | None]:
    with psycopg.connect(url) as c:
        row = c.execute(
            "SELECT status, review_note FROM tech_aliases WHERE alias = %s", (alias,)
        ).fetchone()
    assert row
    return row[0], row[1]


def test_decide_only_touches_candidates_and_audits(dbclient: TestClient, db_url: str) -> None:
    _seed(db_url)
    resp = dbclient.post(
        "/admin/api/candidates/decide",
        headers=BEARER,
        json={
            "approve": ["sure-yes", "done-one"],
            "reject": ["LEAN-NO", "ghost"],
            "note": "checked by hand",
        },
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body == {
        "approved": ["sure-yes"],
        "rejected": ["lean-no"],
        "skipped": ["done-one", "ghost"],
    }
    assert _status(db_url, "sure-yes") == ("approved", "checked by hand")
    assert _status(db_url, "lean-no")[0] == "rejected"
    assert _status(db_url, "done-one")[0] == "approved"
    assert _status(db_url, "coin-flip")[0] == "candidate"
    audit = dbclient.get("/admin/api/audit", headers=BEARER).json()["items"]
    assert {(a["action"], a["target"]) for a in audit} == {
        ("alias.approved", "sure-yes"),
        ("alias.rejected", "lean-no"),
    }
    assert audit[0]["actor"] == "admin:bearer"
    assert audit[0]["detail"]["note"] == "checked by hand"


def test_decide_rejects_conflicting_and_oversized_input(dbclient: TestClient) -> None:
    both = dbclient.post(
        "/admin/api/candidates/decide", headers=BEARER, json={"approve": ["a"], "reject": ["A"]}
    )
    assert both.status_code == 422
    big = dbclient.post(
        "/admin/api/candidates/decide",
        headers=BEARER,
        json={"approve": [str(i) for i in range(201)]},
    )
    assert big.status_code == 422


def test_session_decision_with_csrf_is_audited_as_session(
    dbclient: TestClient, db_url: str
) -> None:
    _seed(db_url)
    csrf = _login(dbclient)
    resp = dbclient.post(
        "/admin/api/candidates/decide", json={"reject": ["lean-no"]}, headers={"X-CSRF-Token": csrf}
    )
    assert resp.status_code == 200
    audit = dbclient.get("/admin/api/audit").json()["items"]
    assert audit[0]["actor"] == "admin:session"


def _seed_categories(url: str) -> dict[str, int]:
    ids = _seed(url)
    with psycopg.connect(url) as c:
        cat = {r[1]: r[0] for r in c.execute("SELECT id, name FROM categories").fetchall()}
        # an approved alias for 'done-one' and the model's suggestions
        c.execute(
            "INSERT INTO tech_aliases (tech_id, alias, status) VALUES (%s, 'done 1', 'approved')",
            (ids["done-one"],),
        )
        c.execute(
            "INSERT INTO tech_aliases (tech_id, alias, status) VALUES (%s, 'DoneOne', 'rejected')",
            (ids["done-one"],),
        )
        c.execute(
            "UPDATE tech_names SET category_id = %s, category_status = 'suggested' WHERE id = %s",
            (cat["ai"], ids["done-one"]),
        )
        c.execute(
            "INSERT INTO category_keywords (category_id, keyword, status) VALUES (%s, 'done-one', 'approved')",
            (cat["ai"],),
        )
        for name, cname, conf in [
            ("done-one", "web", 0.9),
            ("lean-no", "devops", 0.6),
            ("sure-yes", "ai", 0.7),
        ]:
            c.execute(
                "INSERT INTO category_suggestions (tech_id, category_id, confidence, model_version)"
                " VALUES (%s, %s, %s, 1)",
                (ids[name], cat[cname], conf),
            )
        c.commit()
    return ids


def test_suggestions_listing(dbclient: TestClient, db_url: str) -> None:
    _seed_categories(db_url)
    data = dbclient.get("/admin/api/categories/suggestions", headers=BEARER).json()
    assert [i["canonical_name"] for i in data["items"]] == ["done-one", "sure-yes", "lean-no"]
    first = data["items"][0]
    assert first["suggested_category"] == "web"
    assert first["current_category"] == "ai"
    assert first["confidence"] == pytest.approx(0.9)
    assert first["aliases"] == ["done 1", "done-one"]
    assert "web" in data["categories"]


def test_category_accept_updates_tech_keywords_and_audit(dbclient: TestClient, db_url: str) -> None:
    ids = _seed_categories(db_url)
    resp = dbclient.post(
        "/admin/api/categories/decide", headers=BEARER, json={"accept": [ids["done-one"], 99999]}
    )
    assert resp.json() == {
        "accepted": [ids["done-one"]],
        "rejected": [],
        "set": [],
        "skipped": [99999],
    }
    with psycopg.connect(db_url) as c:
        tech = c.execute(
            "SELECT c.name, t.category_status, t.category_reviewed_at IS NOT NULL"
            " FROM tech_names t JOIN categories c ON c.id = t.category_id WHERE t.id = %s",
            (ids["done-one"],),
        ).fetchone()
        kws = c.execute(
            "SELECT c.name, k.keyword, k.status FROM category_keywords k"
            " JOIN categories c ON c.id = k.category_id"
            " WHERE k.keyword IN ('done 1', 'done-one', 'doneone') ORDER BY 1, 2"
        ).fetchall()
        left = c.execute(
            "SELECT count(*) FROM category_suggestions WHERE tech_id = %s", (ids["done-one"],)
        ).fetchone()
    assert tech == ("web", "approved", True)
    assert ("web", "done 1", "approved") in kws
    assert ("web", "done-one", "approved") in kws
    assert not any(k[1] == "doneone" for k in kws)  # rejected alias gets no keyword
    assert ("ai", "done-one", "legacy") in kws  # the older category stops voting
    assert left == (0,)
    audit = dbclient.get("/admin/api/audit", headers=BEARER).json()["items"]
    assert audit[0]["action"] == "category.accept"
    assert audit[0]["detail"] == {"tech_id": ids["done-one"], "category": "web"}


def test_category_reject_and_set(dbclient: TestClient, db_url: str) -> None:
    ids = _seed_categories(db_url)
    resp = dbclient.post(
        "/admin/api/categories/decide",
        headers=BEARER,
        json={
            "reject": [ids["lean-no"]],
            "set": [
                {"tech_id": ids["sure-yes"], "category": "security"},
                {"tech_id": ids["coin-flip"], "category": "nonsense"},
            ],
        },
    )
    body = resp.json()
    assert body["rejected"] == [ids["lean-no"]]
    assert body["set"] == [ids["sure-yes"]]
    assert body["skipped"] == [ids["coin-flip"]]
    with psycopg.connect(db_url) as c:
        lean = c.execute(
            "SELECT category_id, category_status FROM tech_names WHERE id = %s", (ids["lean-no"],)
        ).fetchone()
        sure = c.execute(
            "SELECT c.name, t.category_status FROM tech_names t JOIN categories c ON c.id = t.category_id WHERE t.id = %s",
            (ids["sure-yes"],),
        ).fetchone()
        remaining = c.execute(
            "SELECT count(*) FROM category_suggestions WHERE tech_id IN (%s, %s)",
            (ids["lean-no"], ids["sure-yes"]),
        ).fetchone()
    assert lean == (None, None)  # a rejected suggestion changes nothing else
    assert sure == ("security", "approved")
    assert remaining == (0,)
    actions = [
        a["action"] for a in dbclient.get("/admin/api/audit", headers=BEARER).json()["items"]
    ]
    assert sorted(actions) == ["category.reject", "category.set"]


def test_category_decide_rejects_overlapping_ids(dbclient: TestClient) -> None:
    resp = dbclient.post(
        "/admin/api/categories/decide", headers=BEARER, json={"accept": [1], "reject": [1]}
    )
    assert resp.status_code == 422


def test_audit_limit_and_order(dbclient: TestClient, db_url: str) -> None:
    with psycopg.connect(db_url) as c:
        for i in range(5):
            c.execute(
                "INSERT INTO review_audit (actor, action, target) VALUES ('t', 'a', %s)", (str(i),)
            )
        c.commit()
    items: list[dict[str, Any]] = dbclient.get("/admin/api/audit?limit=2", headers=BEARER).json()[
        "items"
    ]
    assert [i["target"] for i in items] == ["4", "3"]


def test_migration_is_idempotent(db_url: str) -> None:
    from pathlib import Path

    sql = (Path(__file__).parents[1] / "migrations" / "029_review_audit.sql").read_text()
    with psycopg.connect(db_url) as c:
        c.execute(sql)
        c.execute(sql)
