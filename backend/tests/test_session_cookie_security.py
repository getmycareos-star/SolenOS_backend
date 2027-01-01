"""Regression tests for the HttpOnly browser-session trust boundary.

These tests protect the CSRF/origin rules independently of route handlers:
cookie authentication is ambient browser authority, so unsafe requests must
prove a trusted origin; explicit bearer credentials remain a separate path.
"""
import pytest
from fastapi import HTTPException
from starlette.requests import Request

from app.core.session_cookies import (
    COOKIE_AUTH_SENTINEL,
    SESSION_COOKIE_NAME,
    cookie_request_origin_is_valid,
    request_session_token,
    require_request_session_token,
)


def make_request(method="GET", headers=None, cookies=None):
    raw_headers = [(key.lower().encode("latin-1"), value.encode("latin-1")) for key, value in (headers or {}).items()]
    if cookies:
        raw_headers.append((
            b"cookie",
            "; ".join(f"{key}={value}" for key, value in cookies.items()).encode("latin-1"),
        ))
    return Request({
        "type": "http",
        "http_version": "1.1",
        "method": method,
        "scheme": "https",
        "path": "/api/v1/test",
        "raw_path": b"/api/v1/test",
        "query_string": b"",
        "headers": raw_headers,
        "server": ("testserver", 443),
        "client": ("127.0.0.1", 12345),
    })



def test_nonproduction_cookie_origin_requires_explicit_allowlist(monkeypatch):
    from app.core.session_cookies import is_trusted_browser_origin

    monkeypatch.setenv("CORS_ORIGINS", "https://preview.example")
    assert is_trusted_browser_origin("https://preview.example")
    assert not is_trusted_browser_origin("https://unlisted-preview.example")

def test_cookie_mutation_requires_trusted_origin():
    request = make_request(
        "POST",
        {"origin": "https://solenosai.netlify.app"},
        {SESSION_COOKIE_NAME: "opaque-session"},
    )
    assert cookie_request_origin_is_valid(request)
    assert require_request_session_token(request) == "opaque-session"


@pytest.mark.parametrize("origin", [
    "https://attacker.example",
    "http://solenosai.netlify.app",
    "https://solenosai.netlify.app.attacker.example",
    "https://random-preview--solenosai.netlify.app",
    "https://history-preview--solenosai.netlify.app",
    "null",
    "https://[::1",
])
def test_cookie_mutation_rejects_untrusted_origin(origin):
    request = make_request(
        "POST",
        {"origin": origin},
        {SESSION_COOKIE_NAME: "opaque-session"},
    )
    assert not cookie_request_origin_is_valid(request)
    with pytest.raises(HTTPException) as exc:
        require_request_session_token(request)
    assert exc.value.status_code == 403


def test_cookie_mutation_without_origin_is_rejected():
    request = make_request("POST", cookies={SESSION_COOKIE_NAME: "opaque-session"})
    assert not cookie_request_origin_is_valid(request)
    with pytest.raises(HTTPException) as exc:
        require_request_session_token(request)
    assert exc.value.status_code == 403


def test_cross_site_safe_read_signal_is_rejected_for_cookie_auth():
    request = make_request(
        "GET",
        {"sec-fetch-site": "cross-site"},
        {SESSION_COOKIE_NAME: "opaque-session"},
    )
    assert not cookie_request_origin_is_valid(request)
    with pytest.raises(HTTPException) as exc:
        require_request_session_token(request)
    assert exc.value.status_code == 403


def test_safe_read_without_origin_remains_compatible_with_browser_clients():
    request = make_request("GET", cookies={SESSION_COOKIE_NAME: "opaque-session"})
    assert cookie_request_origin_is_valid(request)
    assert require_request_session_token(request) == "opaque-session"


def test_bearer_token_is_not_confused_with_cookie_sentinel():
    request = make_request(
        "POST",
        {
            "authorization": "Bearer real-bearer-token",
            "origin": "https://attacker.example",
        },
        {SESSION_COOKIE_NAME: "cookie-token"},
    )
    assert request_session_token(request) == ("real-bearer-token", "bearer")


def test_cookie_sentinel_does_not_override_real_cookie_identity():
    request = make_request(
        "GET",
        {"authorization": f"Bearer {COOKIE_AUTH_SENTINEL}"},
        {SESSION_COOKIE_NAME: "opaque-session"},
    )
    assert request_session_token(request) == ("opaque-session", "cookie")


def test_missing_credentials_fail_with_bearer_challenge():
    request = make_request("GET")
    with pytest.raises(HTTPException) as exc:
        require_request_session_token(request)
    assert exc.value.status_code == 401
    assert exc.value.headers["WWW-Authenticate"] == "Bearer"
