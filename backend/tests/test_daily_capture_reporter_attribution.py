"""Unit tests for Daily Care reporter/recorder separation."""
import pytest
from fastapi import HTTPException

from app.api.v1 import _daily_capture_reporter_attribution
from app.models.care import Caregiver


@pytest.fixture
def caregiver():
    return Caregiver(id="caregiver-recorder-1", name="Alex", relationship="daughter", person_id="person-1")


def test_unknown_reporter_does_not_inherit_recorder_identity(caregiver):
    reporter_id, reporter_label = _daily_capture_reporter_attribution({}, caregiver)
    assert reporter_id is None
    assert reporter_label == "Not sure"


def test_self_reporter_is_linked_to_authenticated_caregiver(caregiver):
    reporter_id, reporter_label = _daily_capture_reporter_attribution({"reporter_kind": "self"}, caregiver)
    assert reporter_id == caregiver.id
    assert reporter_label == "Alex"


@pytest.mark.parametrize(
    ("kind", "label", "expected"),
    [
        ("family_member", "Sam", "Sam"),
        ("family_member", None, "Another family member"),
        ("healthcare_professional", "Dr Lee", "Dr Lee"),
        ("other", "Neighbour", "Neighbour"),
        ("unsure", "   ", "Not sure"),
    ],
)
def test_non_self_reporters_remain_unlinked(kind, label, expected, caregiver):
    reporter_id, reporter_label = _daily_capture_reporter_attribution(
        {"reporter_kind": kind, "reporter_label": label}, caregiver
    )
    assert reporter_id is None
    assert reporter_label == expected


@pytest.mark.parametrize("invalid_kind", ["workspace_member", [], {}, None])
def test_invalid_reporter_kind_is_rejected(invalid_kind, caregiver):
    with pytest.raises(HTTPException) as error:
        _daily_capture_reporter_attribution({"reporter_kind": invalid_kind}, caregiver)
    assert error.value.status_code == 422


def test_reporter_label_is_bounded(caregiver):
    with pytest.raises(HTTPException) as error:
        _daily_capture_reporter_attribution({"reporter_kind": "other", "reporter_label": "x" * 121}, caregiver)
    assert error.value.status_code == 422
