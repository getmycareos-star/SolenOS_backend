from types import SimpleNamespace
from unittest.mock import Mock

from app.api import calendar_intelligence


def test_calendar_appointment_picker_excludes_correction_invalidated_appointments(monkeypatch):
    current = SimpleNamespace(
        id="appointment-current",
        title="Current visit",
        scheduled_at=None,
        status="scheduled",
        location=None,
    )
    stale = SimpleNamespace(
        id="appointment-stale",
        title="Appointment awaiting correction review",
        scheduled_at=None,
        status="scheduled",
        location=None,
    )
    query = Mock()
    query.filter.return_value = query
    query.order_by.return_value = query
    query.limit.return_value = query
    query.all.return_value = [current, stale]
    db = Mock()
    db.query.return_value = query
    monkeypatch.setattr(calendar_intelligence, "_identity", lambda request, session: ("person-1", "caregiver-1"))
    monkeypatch.setattr(
        calendar_intelligence,
        "unresolved_care_dependency_ids",
        lambda session, **kwargs: {"appointment-stale"},
    )

    result = calendar_intelligence.list_linkable_appointments(None, db)

    assert [item["id"] for item in result["appointments"]] == ["appointment-current"]
    assert result["dependency_review_required"] is True
    assert result["withheld_appointment_count"] == 1
