import json
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from app.services.safety_incident_lifecycle import (
    JOURNAL_PREFIX,
    _decode,
    list_incidents,
    validate_hazard_mitigation,
    validate_incident_creation,
    validate_status_change,
)


def _event(action, *, incident_id="incident-1", payload=None, minute=0):
    data = {"action": action, **(payload or {})}
    return SimpleNamespace(
        id=f"event-{minute}", person_id="person-1",
        subject_type="safety_incident", subject_id=incident_id,
        description=JOURNAL_PREFIX + json.dumps(data),
        timestamp=datetime(2026, 12, 1, 12, minute, tzinfo=timezone.utc),
        created_by_caregiver_id="caregiver-1",
    )


class _Query:
    def __init__(self, rows):
        self.rows = rows

    def filter(self, *args, **kwargs):
        return self

    def order_by(self, *args, **kwargs):
        return self

    def all(self):
        return self.rows


class _DB:
    def __init__(self, rows):
        self.rows = rows

    def query(self, model):
        return _Query(self.rows)


def test_incident_projection_replays_append_only_lifecycle():
    rows = [
        _event("created", payload={
            "category": "environmental_hazard",
            "summary": "Loose rug beside the bathroom",
            "event_occurred_at": None,
            "event_time_precision": "unknown",
            "evidence_ids": ["evidence-1"],
        }, minute=0),
        _event("hazard_mitigation_recorded", payload={
            "mitigation": {"action_taken": "Rug removed", "status": "reported_complete"},
        }, minute=1),
        _event("status_changed", payload={
            "status": "monitoring", "resolution_note": None,
        }, minute=2),
    ]
    result = list_incidents(_DB(rows), "person-1")
    assert len(result) == 1
    incident = result[0]
    assert incident["status"] == "monitoring"
    assert incident["hazard_mitigation"]["status"] == "reported_complete"
    assert incident["resolution_note"] is None
    assert len(incident["history"]) == 3


def test_orphan_update_does_not_create_incident():
    result = list_incidents(
        _DB([_event("status_changed", payload={"status": "resolved"})]),
        "person-1",
    )
    assert result == []


def test_creation_requires_valid_category_and_keeps_unknown_time_unknown():
    value = validate_incident_creation({
        "category": "fall_or_near_fall",
        "summary": "Caregiver reports a fall beside the bed",
    })
    assert value["event_occurred_at"] is None
    assert value["event_time_precision"] == "unknown"
    with pytest.raises(ValueError):
        validate_incident_creation({"category": "fall", "summary": "Invalid category"})


def test_status_transition_requires_explicit_resolution_note():
    with pytest.raises(ValueError):
        validate_status_change("open", {"status": "resolved"})
    value = validate_status_change(
        "open", {"status": "resolved", "resolution_note": "Caregiver reviewed follow-up"},
    )
    assert value["status"] == "resolved"
    with pytest.raises(ValueError):
        validate_status_change("resolved", {"status": "monitoring"})


def test_resolved_incident_can_only_reopen_through_explicit_transition():
    value = validate_status_change("resolved", {"status": "open"})
    assert value["status"] == "open"


def test_hazard_cannot_be_marked_verified_without_note_and_linked_evidence():
    with pytest.raises(ValueError):
        validate_hazard_mitigation({
            "action_taken": "Repaired handrail",
            "status": "verified_complete",
            "verification_note": "Checked",
        })
    value = validate_hazard_mitigation({
        "action_taken": "Repaired handrail",
        "status": "verified_complete",
        "verification_note": "Caregiver checked the repaired handrail",
        "evidence_ids": ["evidence-2"],
    })
    assert value["mitigation"]["verification_evidence_ids"] == ["evidence-2"]


def test_reported_complete_is_not_equivalent_to_verified_complete():
    value = validate_hazard_mitigation({
        "action_taken": "Removed loose rug",
        "status": "reported_complete",
    })
    assert value["mitigation"]["status"] == "reported_complete"
    assert value["mitigation"]["verification_evidence_ids"] == []


def test_incident_journal_payload_decoder_rejects_unrelated_event():
    event = SimpleNamespace(subject_type="ordinary_safety_event", description=JOURNAL_PREFIX + "{}")
    assert _decode(event) is None
