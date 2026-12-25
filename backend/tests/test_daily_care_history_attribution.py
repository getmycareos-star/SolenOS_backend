"""Care history attribution keeps original reporter separate from recorder."""
from types import SimpleNamespace

from app.api.daily_care_intelligence import _event_json


def _event(**overrides):
    values = {
        "id": "event-1",
        "event_type": "daily_care_entry",
        "status": "recorded",
        "title": "Daily care update",
        "description": "Mum seemed unsettled.",
        "occurred_at": None,
        "recorded_at": None,
        "time_provenance": "unknown",
        "evidence_ids": ["evidence-1"],
        "tags": [],
        "created_by_caregiver_id": "caregiver-recorder",
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def test_history_event_keeps_reporter_uploader_and_recorder_distinct():
    evidence = SimpleNamespace(
        reported_by_caregiver_id=None,
        reported_by_label="Aunt Mary",
        uploaded_by_caregiver_id="caregiver-recorder",
    )
    row = _event_json(_event(), primary_evidence=evidence)
    assert row["reported_by_label"] == "Aunt Mary"
    assert row["reported_by_caregiver_id"] is None
    assert row["uploaded_by_caregiver_id"] == "caregiver-recorder"
    assert row["recorded_by_caregiver_id"] == "caregiver-recorder"
    assert row["created_by_caregiver_id"] == "caregiver-recorder"


def test_history_event_does_not_infer_reporter_from_recorder_when_source_is_missing():
    row = _event_json(_event(), primary_evidence=None)
    assert row["reported_by_label"] is None
    assert row["reported_by_caregiver_id"] is None
    assert row["recorded_by_caregiver_id"] == "caregiver-recorder"


def test_history_event_preserves_unknown_recorder_without_stringifying_none():
    row = _event_json(_event(created_by_caregiver_id=None), primary_evidence=None)
    assert row["recorded_by_caregiver_id"] is None
    assert row["created_by_caregiver_id"] is None
