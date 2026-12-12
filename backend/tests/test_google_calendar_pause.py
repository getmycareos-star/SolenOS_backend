import pytest
from fastapi import HTTPException
from fastapi.routing import APIRoute

from app.api import calendar_intelligence, cuaf, plugins
from app.services import google_calendar_availability as availability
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
    monkeypatch.setattr(availability, "get_settings", lambda: Settings(google_calendar_enabled=True))
    assert plugins._google_calendar_available() is False
    with pytest.raises(HTTPException) as exc:
        plugins.require_google_calendar_enabled()
    assert exc.value.status_code == 503
    assert "not configured" in str(exc.value.detail)


def test_calendar_is_not_advertised_when_encryption_key_is_invalid(monkeypatch):
    monkeypatch.setattr(
        availability,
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


def test_calendar_is_not_advertised_when_previous_encryption_key_is_invalid(monkeypatch):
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
            plugin_token_encryption_previous_keys="invalid-previous-key",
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


def test_paused_registry_does_not_expire_or_delete_existing_calendar_data(monkeypatch):
    monkeypatch.setattr(plugins, "_identity", lambda *_args: ("person-1", "caregiver-1"))
    monkeypatch.setattr(plugins, "_google_calendar_enabled", lambda: False)
    monkeypatch.setattr(plugins, "_google_calendar_available", lambda: False)

    def unexpected_purge(*_args, **_kwargs):
        raise AssertionError("Paused registry must not mutate retained grants or events")

    monkeypatch.setattr(plugins, "_purge_expired_calendar_grants", unexpected_purge)
    result = plugins.registry(request=None, db=object())
    item = result["plugins"][0]
    assert item["status"] == "unavailable"
    assert item["available"] is False
    assert item["unavailable_reason"] == "temporarily_paused"


def test_incomplete_enabled_configuration_is_not_advertised_as_connectable(monkeypatch):
    monkeypatch.setattr(plugins, "_identity", lambda *_args: ("person-1", "caregiver-1"))
    monkeypatch.setattr(plugins, "_google_calendar_enabled", lambda: True)
    monkeypatch.setattr(plugins, "_google_calendar_available", lambda: False)
    result = plugins.registry(request=None, db=object())
    item = result["plugins"][0]
    assert item["status"] == "unavailable"
    assert item["available"] is False
    assert item["unavailable_reason"] == "not_configured"


def test_plugin_registry_and_activity_remain_readable_while_paused():
    routes = [route for route in plugins.router.routes if isinstance(route, APIRoute)]
    guard = plugins.require_google_calendar_enabled
    readable = [route for route in routes if route.path in {"/plugins", "/plugins/activity"}]
    assert {route.path for route in readable} == {"/plugins", "/plugins/activity"}
    assert all(guard not in _dependency_calls(route) for route in readable)


def test_every_operational_plugin_route_has_the_pause_guard():
    routes = [route for route in plugins.router.routes if isinstance(route, APIRoute)]
    guard = plugins.require_google_calendar_enabled
    operational = [route for route in routes if route.path not in {"/plugins", "/plugins/activity"}]
    assert len(operational) == 7
    assert all(guard in _dependency_calls(route) for route in operational)

def test_every_calendar_intelligence_route_has_the_pause_guard():
    guard = plugins.require_google_calendar_enabled
    routes = [route for route in calendar_intelligence.router.routes if isinstance(route, APIRoute)]
    assert routes
    assert all(guard in _dependency_calls(route) for route in routes)


def test_cuaf_cannot_create_new_calendar_grants_while_paused_but_can_revoke():
    routes = [route for route in cuaf.router.routes if isinstance(route, APIRoute)]
    guard = plugins.require_google_calendar_enabled
    grant = next(route for route in routes if route.path == "/cuaf/permissions" and "POST" in route.methods)
    listing = next(route for route in routes if route.path == "/cuaf/permissions" and "GET" in route.methods)
    revoke = next(route for route in routes if route.path == "/cuaf/permissions/{permission_id}/revoke")
    assert guard in _dependency_calls(grant)
    assert guard not in _dependency_calls(listing)
    assert guard not in _dependency_calls(revoke)


def test_enabling_google_calendar_is_an_explicit_operator_choice():
    assert Settings(google_calendar_enabled=True).google_calendar_enabled is True
