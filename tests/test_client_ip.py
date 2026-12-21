"""Client IP resolution for rate limiting."""

from __future__ import annotations

import hashlib
import hmac
import time

import pytest
from starlette.requests import Request

from api import security
from api.client_ip import client_ip

SECRET = "s3cret"


def _request(
    headers: dict[str, str] | None = None,
    peer: str | None = "10.0.0.1",
    method: str = "GET",
    path: str = "/api/trends",
) -> Request:
    raw = [(k.lower().encode(), v.encode()) for k, v in (headers or {}).items()]
    scope = {
        "type": "http",
        "method": method,
        "path": path,
        "query_string": b"",
        "headers": raw,
        "client": (peer, 1234) if peer else None,
    }
    return Request(scope)


def _sign(ts: int, method: str = "GET", path: str = "/api/trends", secret: str = SECRET) -> str:
    return hmac.new(secret.encode(), f"{ts}{method}{path}".encode(), hashlib.sha256).hexdigest()


@pytest.fixture(autouse=True)
def _env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("TRUSTED_PROXY_HOPS", raising=False)
    monkeypatch.delenv("CLIENT_IP_HEADER", raising=False)
    monkeypatch.setattr(security, "HMAC_SECRET", "")
    monkeypatch.setattr(security, "HMAC_SECRET_PREVIOUS", "")


def test_no_headers_uses_peer() -> None:
    assert client_ip(_request()) == "10.0.0.1"


def test_no_headers_no_peer_is_unknown() -> None:
    assert client_ip(_request(peer=None)) == "unknown"


def test_rightmost_xff_entry_is_used() -> None:
    assert client_ip(_request({"X-Forwarded-For": "203.0.113.9"})) == "203.0.113.9"


def test_spoofed_left_entries_are_ignored() -> None:
    req = _request({"X-Forwarded-For": "1.1.1.1, 2.2.2.2, 203.0.113.9"})
    assert client_ip(req) == "203.0.113.9"


def test_two_hops_skips_one_from_the_right(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TRUSTED_PROXY_HOPS", "2")
    req = _request({"X-Forwarded-For": "6.6.6.6, 203.0.113.9, 10.1.1.1"})
    assert client_ip(req) == "203.0.113.9"


def test_zero_hops_ignores_xff(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TRUSTED_PROXY_HOPS", "0")
    assert client_ip(_request({"X-Forwarded-For": "203.0.113.9"})) == "10.0.0.1"


def test_fewer_entries_than_hops_falls_back_to_peer(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TRUSTED_PROXY_HOPS", "3")
    assert client_ip(_request({"X-Forwarded-For": "203.0.113.9"})) == "10.0.0.1"


def test_invalid_hops_env_uses_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TRUSTED_PROXY_HOPS", "abc")
    assert client_ip(_request({"X-Forwarded-For": "1.1.1.1, 203.0.113.9"})) == "203.0.113.9"


@pytest.mark.parametrize("value", ["garbage", "999.1.1.1", "", "1.2.3.4:80", "[::1]", "a, ,"])
def test_malformed_xff_falls_back_to_peer(value: str) -> None:
    assert client_ip(_request({"X-Forwarded-For": value})) == "10.0.0.1"


def test_ipv6_in_xff_is_normalised() -> None:
    req = _request({"X-Forwarded-For": "1.1.1.1, 2001:0DB8:0:0:0:0:0:1"})
    assert client_ip(req) == "2001:db8::1"


def test_ipv6_peer() -> None:
    assert client_ip(_request(peer="::1")) == "::1"


def test_invalid_peer_is_unknown() -> None:
    assert client_ip(_request(peer="testclient")) == "unknown"


def _signed_headers(ip: str | None, secret: str = SECRET, age: int = 0) -> dict[str, str]:
    ts = int(time.time()) - age
    headers = {"X-Timestamp": str(ts), "X-Signature": _sign(ts, secret=secret)}
    if ip is not None:
        headers["X-Client-IP"] = ip
    return headers


def test_signed_request_trusts_x_client_ip(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(security, "HMAC_SECRET", SECRET)
    headers = _signed_headers("198.51.100.7") | {"X-Forwarded-For": "203.0.113.9"}
    assert client_ip(_request(headers)) == "198.51.100.7"


def test_signed_request_accepts_ipv6_client_ip(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(security, "HMAC_SECRET", SECRET)
    assert client_ip(_request(_signed_headers("2001:db8::5"))) == "2001:db8::5"


def test_unsigned_x_client_ip_is_ignored(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(security, "HMAC_SECRET", SECRET)
    assert client_ip(_request({"X-Client-IP": "198.51.100.7"})) == "10.0.0.1"


def test_x_client_ip_ignored_when_hmac_disabled() -> None:
    headers = _signed_headers("198.51.100.7")
    assert client_ip(_request(headers)) == "10.0.0.1"


def test_bad_signature_ignores_x_client_ip(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(security, "HMAC_SECRET", SECRET)
    headers = _signed_headers("198.51.100.7", secret="wrong")
    assert client_ip(_request(headers)) == "10.0.0.1"


def test_expired_signature_ignores_x_client_ip(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(security, "HMAC_SECRET", SECRET)
    headers = _signed_headers("198.51.100.7", age=security.MAX_AGE_SECONDS + 10)
    assert client_ip(_request(headers)) == "10.0.0.1"


def test_signed_with_invalid_client_ip_falls_back_to_xff(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(security, "HMAC_SECRET", SECRET)
    headers = _signed_headers("not-an-ip") | {"X-Forwarded-For": "203.0.113.9"}
    assert client_ip(_request(headers)) == "203.0.113.9"


def test_signature_is_bound_to_method_and_path(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(security, "HMAC_SECRET", SECRET)
    headers = _signed_headers("198.51.100.7")
    assert client_ip(_request(headers, path="/api/other")) == "10.0.0.1"


def test_verify_signature_rejects_blank_inputs() -> None:
    assert not security.verify_signature("", "x", "GET", "/", SECRET)
    assert not security.verify_signature("abc", "x", "GET", "/", SECRET)
    assert not security.verify_signature(str(int(time.time())), "x", "GET", "/", "")


def test_cf_connecting_ip_preferred_over_xff(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("CLIENT_IP_HEADER", raising=False)
    req = _request({"CF-Connecting-IP": "203.0.113.5", "X-Forwarded-For": "198.51.100.7"})
    assert client_ip(req) == "203.0.113.5"


def test_invalid_cf_header_falls_back_to_xff(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("CLIENT_IP_HEADER", raising=False)
    req = _request({"CF-Connecting-IP": "not-an-ip", "X-Forwarded-For": "198.51.100.7"})
    assert client_ip(req) == "198.51.100.7"


def test_empty_client_ip_header_disables_it(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CLIENT_IP_HEADER", "")
    req = _request({"CF-Connecting-IP": "203.0.113.5", "X-Forwarded-For": "198.51.100.7"})
    assert client_ip(req) == "198.51.100.7"


def test_signed_x_client_ip_beats_cf_header(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(security, "HMAC_SECRET", SECRET)
    headers = _signed_headers("192.0.2.10") | {"CF-Connecting-IP": "203.0.113.5"}
    assert client_ip(_request(headers)) == "192.0.2.10"


def test_previous_secret_accepted_during_rotation(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(security, "HMAC_SECRET", "new-secret")
    monkeypatch.setattr(security, "HMAC_SECRET_PREVIOUS", SECRET)
    headers = _signed_headers("192.0.2.10")
    assert client_ip(_request(headers)) == "192.0.2.10"
    monkeypatch.setattr(security, "HMAC_SECRET_PREVIOUS", "")
    assert client_ip(_request(headers)) != "192.0.2.10"


def test_edge_header_ignored_without_origin_secret_when_locked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ORIGIN_SECRET", "o")
    req = _request({"CF-Connecting-IP": "198.51.100.9", "X-Forwarded-For": "203.0.113.5"})
    assert client_ip(req) == "203.0.113.5"


def test_edge_header_used_when_origin_verified(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ORIGIN_SECRET", "o")
    req = _request({"CF-Connecting-IP": "198.51.100.9", "X-Forwarded-For": "203.0.113.5"})
    req.state.origin_verified = True
    assert client_ip(req) == "198.51.100.9"


def test_edge_header_used_when_lock_unset() -> None:
    req = _request({"CF-Connecting-IP": "198.51.100.9", "X-Forwarded-For": "203.0.113.5"})
    assert client_ip(req) == "198.51.100.9"
