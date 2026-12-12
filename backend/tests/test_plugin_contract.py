from app.api.plugins import GOOGLE_SCOPE, INTEGRATION, PLUGIN_MANIFEST
from app.services.cuaf import OPERATION_POLICIES


def test_google_calendar_plugin_uses_read_only_provider_scope():
    assert INTEGRATION == "google_calendar"
    assert GOOGLE_SCOPE == "https://www.googleapis.com/auth/calendar.readonly"
    assert PLUGIN_MANIFEST["version"] == "1.0.0"
    assert PLUGIN_MANIFEST["access_mode"] == "read_only"
    assert PLUGIN_MANIFEST["capabilities"] == ["calendar.read"]
    assert PLUGIN_MANIFEST["marketplace_distribution"] is False


def test_calendar_access_is_standing_permission_not_implicit_access():
    assert OPERATION_POLICIES["calendar.read"] == {
        "risk": "low",
        "approval": "standing_permission",
        "standing": True,
    }
    assert OPERATION_POLICIES["calendar.import"]["approval"] == "explicit"
    assert OPERATION_POLICIES["calendar.import"]["standing"] is False
    assert OPERATION_POLICIES["calendar.event.understand"]["approval"] == "explicit"
    assert OPERATION_POLICIES["calendar.event.understand"]["standing"] is False
    assert OPERATION_POLICIES["calendar.event.link"]["approval"] == "explicit"
    assert OPERATION_POLICIES["appointment.create"]["approval"] == "explicit"
    assert OPERATION_POLICIES["appointment.create"]["standing"] is False


def test_plugin_execution_cannot_bypass_explicit_cuaf_approval():
    assert OPERATION_POLICIES["plugin.execute"]["approval"] == "explicit"
    assert OPERATION_POLICIES["plugin.execute"]["standing"] is False
    assert OPERATION_POLICIES["lcr.assertion.create"]["approval"] == "explicit"
    assert OPERATION_POLICIES["lcr.assertion.create"]["standing"] is False


def test_calendar_permission_grant_and_revoke_require_permission_management_authority():
    import inspect
    from app.api import plugins

    grant_source = inspect.getsource(plugins.grant_calendar)
    revoke_source = inspect.getsource(plugins.revoke_calendar)
    assert '_identity(request,db,"manage_members")' in grant_source
    assert '_identity(request,db,"manage_members")' in revoke_source
