import pytest
from fastapi import HTTPException
from fastapi.routing import APIRoute

from app.api import calendar_intelligence, plugins
from app.core.config import Settings


def _dependency_calls(route: APIRoute) -> set:
    return {dependency.call for dependency in route.dependant.dependencies}


def test_google_calendar_is_disabled_by_default():
    assert Settings().google_calendar_enabled is False


def test_google_credentials_are_not_required_when_feature_is_paused(monkeypatch):
    monkeypatch.setattr(plugins, "get_settings", lambda: Settings(google_calendar_enabled=False))
    with pytest.raises(HTTPException) as exc:
        plugins._settings()
    assert exc.value.status_code == 503
    assert "temporarily unavailable" in str(exc.value.detail)


def test_enabled_feature_still_requires_all_oauth_and_encryption_secrets(monkeypatch):
    monkeypatch.setattr(plugins, "get_settings", lambda: Settings(google_calendar_enabled=True))
    assert plugins._google_calendar_available() is False
    with pytest.raises(HTTPException) as exc:
        plugins.require_google_calendar_enabled()
    assert exc.value.status_code == 503
    assert "not configured" in str(exc.value.detail)


def test_calendar_is_not_advertised_when_encryption_key_is_invalid(monkeypatch):
    monkeypatch.setattr(
        plugins,
        "get_settings",
        lambda: Settings(
            google_calendar_enabled=True,
            google_oauth_client_id="client-id",
            google_oauth_client_secret="client-secret",
            google_oauth_redirect_uri="https://example.test/callback",
            plugin_token_encryption_key="not-a-fernet-key",
        ),
    )
    assert plugins._google_calendar_available() is False


def test_calendar_is_advertised_only_with_complete_usable_configuration(monkeypatch):
    from cryptography.fernet import Fernet

    monkeypatch.setattr(
        plugins,
        "get_settings",
        lambda: Settings(
            google_calendar_enabled=True,
            google_oauth_client_id="client-id",
            google_oauth_client_secret="client-secret",
            google_oauth_redirect_uri="https://example.test/callback",
            plugin_token_encryption_key=Fernet.generate_key().decode("ascii"),
        ),
    )
    assert plugins._google_calendar_available() is True


def test_plugin_registry_and_activity_remain_readable_while_paused():
    routes = {route.path.removeprefix("/plugins"): route for route in plugins.router.routes if isinstance(route, APIRoute)}
    guard = plugins.require_google_calendar_enabled
    assert guard not in _dependency_calls(routes[""])
    assert guard not in _dependency_calls(routes["/activity"])


def test_every_operational_plugin_route_has_the_pause_guard():
    operational_paths = {
        "/google/oauth/start",
        "/google/oauth/callback",
        "/google/calendars",
        "/google/calendars/{calendar_id}/permission",
        "/google/events",
        "/google/connection",
    }
    routes = {route.path.removeprefix("/plugins"): route for route in plugins.router.routes if isinstance(route, APIRoute)}
    guard = plugins.require_google_calendar_enabled
    for path in operational_paths:
        assert guard in _dependency_calls(routes[path]), path


def test_every_calendar_intelligence_route_has_the_pause_guard():
    guard = plugins.require_google_calendar_enabled
    routes = [route for route in calendar_intelligence.router.routes if isinstance(route, APIRoute)]
    assert routes
    assert all(guard in _dependency_calls(route) for route in routes)


def test_enabling_google_calendar_is_an_explicit_operator_choice():
    assert Settings(google_calendar_enabled=True).google_calendar_enabled is True
