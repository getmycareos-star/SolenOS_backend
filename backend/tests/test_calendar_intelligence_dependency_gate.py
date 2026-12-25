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

def test_calendar_event_link_rejects_appointment_awaiting_correction_review(monkeypatch):
    from fastapi import HTTPException
    import pytest

    event = SimpleNamespace(
        id="calendar-event-1",
        deleted_at=None,
        understanding_status="confirmed",
        calendar_id="calendar-1",
        classification="medical_appointment",
        caregiver_confirmed_category=None,
        source_hash="a" * 64,
    )
    appointment = SimpleNamespace(
        id="appointment-stale",
        title="Appointment awaiting review",
        scheduled_at=None,
    )
    event_query = Mock()
    event_query.filter_by.return_value = event_query
    event_query.with_for_update.return_value = event_query
    event_query.first.return_value = event
    appointment_query = Mock()
    appointment_query.filter_by.return_value = appointment_query
    appointment_query.with_for_update.return_value = appointment_query
    appointment_query.first.return_value = appointment
    db = Mock()
    db.query.side_effect = [event_query, appointment_query]
    monkeypatch.setattr(calendar_intelligence, "_identity", lambda request, session, *args: ("person-1", "caregiver-1"))
    monkeypatch.setattr(
        calendar_intelligence,
        "has_unresolved_care_dependency_reassessment",
        lambda session, **kwargs: True,
    )
    monkeypatch.setattr(calendar_intelligence, "_require_calendar_grant", lambda *args: None)

    with pytest.raises(HTTPException) as exc:
        calendar_intelligence.link_event_to_appointment(
            "calendar-event-1",
            SimpleNamespace(appointment_id="appointment-stale"),
            None,
            db,
        )

    assert exc.value.status_code == 409
    assert "corrected care information is reviewed" in exc.value.detail
