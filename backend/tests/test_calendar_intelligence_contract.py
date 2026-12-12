import inspect
from datetime import datetime, timezone, timedelta
from types import SimpleNamespace

from app.api.calendar_intelligence import (
    _classify, _normalize, _event_overlaps, _cancelled_event_projection, _understanding_basis_changed, _CATEGORIES,
    confirm_event_understanding, create_appointment_from_calendar_event, link_event_to_appointment,
    list_synced_events, list_appointment_calendar_events,
)
from app.services.cuaf import OPERATION_POLICIES


def test_ambiguous_calendar_event_requires_caregiver_clarification():
    result = _classify({"title": "Thursday appointment", "description": "", "location": ""})
    assert result["category"] == "unknown"
    assert result["confidence"] == "low"
    assert result["requires_clarification"] is True


def test_specific_medical_appointment_terms_do_not_require_generic_appointment_word():
    result = _classify({"title": "Neurology follow-up", "description": "", "location": ""})
    assert result["category"] == "medical_appointment"
    assert result["requires_clarification"] is False


def test_calendar_classifier_does_not_overstate_weak_evidence():
    result = _classify({"title": "Dinner with family", "description": "", "location": ""})
    assert result["category"] == "personal"
    assert result["confidence"] == "medium"


def test_medical_event_classification_is_evidence_bounded():
    result = _classify({"title": "Neurology clinic", "description": "", "location": ""})
    assert result["category"] == "medical_appointment"
    assert result["confidence"] == "medium"
    assert result["evidence"][0]["field"] == "title"


def test_calendar_normalization_preserves_timezone_and_recurring_identity():
    normalized = _normalize({
        "id": "evt-1", "summary": "Doctor", "start": {"dateTime": "2026-12-15T10:30:00-05:00", "timeZone": "America/New_York"},
        "end": {"dateTime": "2026-12-15T11:00:00-05:00"}, "recurringEventId": "series-1",
        "attendees": [{"email": "private@example.com"}], "status": "confirmed",
    })
    assert normalized["timezone"] == "America/New_York"
    assert normalized["start_at_utc"] == "2026-12-15T15:30:00+00:00"
    assert normalized["recurring_event_id"] == "series-1"
    assert normalized["attendee_count"] == 1
    assert "private@example.com" not in str(normalized)


def test_calendar_event_is_not_a_canonical_care_fact():
    assert OPERATION_POLICIES["lcr.assertion.create"]["approval"] == "explicit"
    assert OPERATION_POLICIES["lcr.assertion.create"]["standing"] is False
    assert "unknown" in _CATEGORIES



def test_calendar_understanding_linking_and_appointment_creation_use_cuaf_boundaries():
    assert OPERATION_POLICIES["calendar.event.understand"]["approval"] == "explicit"
    assert OPERATION_POLICIES["calendar.event.understand"]["standing"] is False
    assert OPERATION_POLICIES["calendar.event.link"]["approval"] == "explicit"
    assert OPERATION_POLICIES["calendar.event.link"]["standing"] is False
    assert OPERATION_POLICIES["appointment.create"]["approval"] == "explicit"
    assert OPERATION_POLICIES["appointment.create"]["standing"] is False



def test_understanding_and_appointment_actions_are_routed_through_cuaf():
    assert "record_caregiver_authored_operation" in inspect.getsource(confirm_event_understanding)
    assert 'operation="calendar.event.understand"' in inspect.getsource(confirm_event_understanding)
    create_source = inspect.getsource(create_appointment_from_calendar_event)
    assert '_identity(request, db, "correct_records")' in create_source
    assert 'operation="appointment.create"' in create_source
    assert "row.understanding_status not in" in create_source
    link_source = inspect.getsource(link_event_to_appointment)
    assert 'operation="calendar.event.link"' in link_source
    assert '_identity(request, db, "correct_records")' in link_source



def test_calendar_import_never_assumes_a_past_event_was_attended():
    source = inspect.getsource(create_appointment_from_calendar_event)
    assert "(row.end_at or row.start_at) < now" in source
    assert 'status="scheduled"' in source
    assert 'status="completed"' not in source



def test_calendar_classifier_requires_title_evidence_before_proposing_care_category():
    result = _classify({
        "title": "Thursday",
        "description": "The person has a neurology appointment",
        "location": "",
    })
    assert result["category"] == "unknown"
    assert result["requires_clarification"] is True
    assert result["evidence"][0]["field"] == "description"


def test_calendar_classifier_does_not_match_clinical_terms_inside_unrelated_words():
    result = _classify({
        "title": "Doctor Who watch party",
        "description": "Bring snacks",
        "location": "",
    })
    assert result["category"] == "unknown"
    assert result["requires_clarification"] is True


def test_calendar_classifier_preserves_conflicting_category_evidence():
    result = _classify({
        "title": "Doctor appointment",
        "description": "Pharmacy medication review",
        "location": "",
    })
    assert result["category"] == "unknown"
    assert result["confidence"] == "low"
    assert result["requires_clarification"] is True


def test_calendar_classifier_records_the_matched_term_and_field():
    result = _classify({"title": "Dr. Smith", "description": "", "location": ""})
    assert result["category"] == "medical_appointment"
    assert result["evidence"][0]["matched_term"] == "dr."
    assert result["evidence"][0]["field"] == "title"



def test_calendar_overlap_detection_requires_definite_timed_intersection():
    start = datetime(2026, 12, 15, 10, tzinfo=timezone.utc)
    rows = [
        SimpleNamespace(id="a", start_at=start, end_at=start + timedelta(hours=1), deleted_at=None, event_status="confirmed"),
        SimpleNamespace(id="b", start_at=start + timedelta(minutes=30), end_at=start + timedelta(hours=2), deleted_at=None, event_status="confirmed"),
        SimpleNamespace(id="c", start_at=start + timedelta(hours=1), end_at=start + timedelta(hours=2), deleted_at=None, event_status="confirmed"),
        SimpleNamespace(id="d", start_at=None, end_at=None, deleted_at=None, event_status="confirmed"),
    ]
    overlaps = _event_overlaps(rows)
    assert [item["event_id"] for item in overlaps["a"]] == ["b"]
    assert [item["event_id"] for item in overlaps["b"]] == ["a"]
    assert overlaps["c"] == []
    assert overlaps["d"] == []


def test_calendar_overlap_detection_ignores_cancelled_and_invalid_intervals():
    start = datetime(2026, 12, 15, 10, tzinfo=timezone.utc)
    rows = [
        SimpleNamespace(id="a", start_at=start, end_at=start + timedelta(hours=1), deleted_at=None, event_status="confirmed"),
        SimpleNamespace(id="cancelled", start_at=start, end_at=start + timedelta(hours=1), deleted_at=None, event_status="cancelled"),
        SimpleNamespace(id="invalid", start_at=start + timedelta(hours=2), end_at=start, deleted_at=None, event_status="confirmed"),
    ]
    overlaps = _event_overlaps(rows)
    assert overlaps["a"] == []



def test_sparse_calendar_cancellation_preserves_last_known_event_details():
    now = datetime(2026, 12, 12, 12, tzinfo=timezone.utc)
    previous = {
        "title": "Neurology appointment",
        "description": "Bring the latest care notes",
        "location": "Clinic",
        "start": {"dateTime": "2026-12-15T10:00:00-05:00"},
        "end": {"dateTime": "2026-12-15T10:45:00-05:00"},
        "status": "confirmed",
    }
    result = _cancelled_event_projection(previous, now)
    assert result["title"] == previous["title"]
    assert result["location"] == previous["location"]
    assert result["start"] == previous["start"]
    assert result["status"] == "cancelled"
    assert result["provider_cancellation_received_at"] == now.isoformat()
    assert previous["status"] == "confirmed"



def test_schedule_only_calendar_edits_do_not_force_reclassification():
    previous = {
        "title": "Neurology appointment",
        "description": "Bring care notes",
        "location": "Clinic",
        "start": {"dateTime": "2026-12-15T10:00:00-05:00"},
    }
    rescheduled = {
        **previous,
        "start": {"dateTime": "2026-12-16T10:00:00-05:00"},
    }
    assert _understanding_basis_changed(previous, rescheduled) is False


def test_calendar_meaning_changes_require_reconfirmation():
    previous = {"title": "Neurology appointment", "description": "", "location": "Clinic"}
    edited = {"title": "Family dinner", "description": "", "location": "Restaurant"}
    assert _understanding_basis_changed(previous, edited) is True



def test_cancelled_calendar_events_remain_visible_in_schedule_and_appointment_context():
    schedule_source = inspect.getsource(list_synced_events)
    appointment_source = inspect.getsource(list_appointment_calendar_events)
    assert '"is_removed": row.deleted_at is not None' in schedule_source
    assert '"is_removed": row.deleted_at is not None' in appointment_source
    assert "ExternalCalendarEvent.deleted_at.is_(None)" not in schedule_source
    assert "ExternalCalendarEvent.deleted_at.is_(None)" not in appointment_source



def test_personal_title_and_care_location_conflict_requires_clarification():
    result = _classify({
        "title": "Birthday dinner",
        "description": "",
        "location": "Hospital",
    })
    assert result["category"] == "unknown"
    assert result["confidence"] == "low"
    assert result["requires_clarification"] is True
    assert {item["category"] for item in result["evidence"]} == {"personal", "medical_appointment"}



def test_caregiver_calendar_note_is_encrypted_at_rest_and_bound_to_cuaf_fingerprint():
    source = inspect.getsource(confirm_event_understanding)
    assert "_enc(payload.correction_note.strip())" in source
    assert '"correction_note_sha256"' in source
    assert "hashlib.sha256(payload.correction_note.strip().encode" in source


def test_caregiver_note_is_returned_only_through_caregiver_scoped_calendar_queries():
    schedule_source = inspect.getsource(list_synced_events)
    appointment_source = inspect.getsource(list_appointment_calendar_events)
    assert '"caregiver_note": _safe_decrypt_optional(row.caregiver_note_ciphertext)' in schedule_source
    assert '"caregiver_note": _safe_decrypt_optional(row.caregiver_note_ciphertext)' in appointment_source
    assert '_identity(request, db)' in schedule_source
    assert '_identity(request, db)' in appointment_source



def test_cuaf_verifies_the_persisted_calendar_clarification_note_hash():
    from app.services import cuaf
    verifier = inspect.getsource(cuaf._verify_caregiver_authored_result)
    assert "correction_note_sha256" in verifier
    assert "actual_note_hash != expected_note_hash" in verifier
