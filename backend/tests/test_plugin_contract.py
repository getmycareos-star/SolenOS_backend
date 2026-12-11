from app.api.plugins import GOOGLE_SCOPE, INTEGRATION
from app.services.cuaf import OPERATION_POLICIES


def test_google_calendar_plugin_uses_read_only_provider_scope():
    assert INTEGRATION == "google_calendar"
    assert GOOGLE_SCOPE == "https://www.googleapis.com/auth/calendar.readonly"


def test_calendar_access_is_standing_permission_not_implicit_access():
    assert OPERATION_POLICIES["calendar.read"] == {
        "risk": "low",
        "approval": "standing_permission",
        "standing": True,
    }
    assert OPERATION_POLICIES["calendar.import"]["standing"] is True


def test_plugin_execution_cannot_bypass_explicit_cuaf_approval():
    assert OPERATION_POLICIES["plugin.execute"]["approval"] == "explicit"
    assert OPERATION_POLICIES["plugin.execute"]["standing"] is False
    assert OPERATION_POLICIES["lcr.assertion.create"]["approval"] == "explicit"
    assert OPERATION_POLICIES["lcr.assertion.create"]["standing"] is False
