import pytest
from fastapi import HTTPException
from starlette.requests import Request

from app.api.plugins import require_google_calendar_enabled
from app.core.config import Settings


def make_request(path: str, method: str = "GET") -> Request:
    return Request({
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": method,
        "scheme": "https",
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "headers": [],
        "server": ("testserver", 443),
        "client": ("127.0.0.1", 12345),
    })


def test_google_calendar_is_disabled_by_default():
    assert Settings().google_calendar_enabled is False


def test_paused_google_calendar_keeps_registry_readable(monkeypatch):
    monkeypatch.setattr("app.api.plugins.get_settings", lambda: Settings(google_calendar_enabled=False))
    require_google_calendar_enabled(make_request("/api/v1/plugins"))


def test_paused_google_calendar_blocks_oauth_and_calendar_operations(monkeypatch):
    monkeypatch.setattr("app.api.plugins.get_settings", lambda: Settings(google_calendar_enabled=False))
    for path in (
        "/api/v1/plugins/google/oauth/start",
        "/api/v1/plugins/google/oauth/callback",
        "/api/v1/plugins/google/calendars",
        "/api/v1/calendar-intelligence/calendars/example/sync",
    ):
        with pytest.raises(HTTPException) as exc:
            require_google_calendar_enabled(make_request(path, "POST"))
        assert exc.value.status_code == 503


def test_enabling_google_calendar_is_an_explicit_operator_choice():
    assert Settings(google_calendar_enabled=True).google_calendar_enabled is True
