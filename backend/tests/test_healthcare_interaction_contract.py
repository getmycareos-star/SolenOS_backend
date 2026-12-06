import pytest
from fastapi import HTTPException

from app.services.healthcare_interaction_contract import validate_healthcare_interaction_payload


def test_legacy_workspace_payload_remains_compatible():
    payload = {"caregiverReport": "Caregiver report", "followUps": [{"action": "Call clinic"}]}
    assert validate_healthcare_interaction_payload(payload) is payload


def test_structured_consultation_accepts_timezone_and_explicit_statuses():
    payload = {
        "healthcareInteraction": {
            "type": "consultation",
            "occurred_at": "2026-12-06T10:30:00+01:00",
            "provider": "Primary care clinician",
            "recommendations": [{"text": "Arrange a review", "status": "reported"}],
            "investigations": [{
                "name": "Blood test",
                "status": "pending",
                "ordered_at": "2026-12-06T10:30:00+01:00",
                "owner_role": "clinic",
                "evidence_ids": ["evidence-1"],
            }],
            "referrals": [{
                "specialty_or_provider": "Memory clinic",
                "status": "issued",
            }],
        }
    }
    assert validate_healthcare_interaction_payload(payload) is payload


@pytest.mark.parametrize("occurred_at", ["2026-12-06T10:30:00", "not-a-date", 123])
def test_interaction_time_must_be_valid_and_timezone_aware(occurred_at):
    with pytest.raises(HTTPException) as error:
        validate_healthcare_interaction_payload({
            "healthcareInteraction": {"type": "consultation", "occurred_at": occurred_at}
        })
    assert error.value.status_code == 422


def test_unknown_investigation_status_is_rejected_instead_of_silently_relabelled():
    with pytest.raises(HTTPException) as error:
        validate_healthcare_interaction_payload({
            "healthcareInteraction": {
                "investigations": [{"name": "Imaging", "status": "normal"}]
            }
        })
    assert error.value.status_code == 422


def test_result_and_referral_entries_require_explicit_descriptions():
    with pytest.raises(HTTPException):
        validate_healthcare_interaction_payload({
            "healthcareInteraction": {"investigations": [{"status": "pending"}]}
        })
    with pytest.raises(HTTPException):
        validate_healthcare_interaction_payload({
            "healthcareInteraction": {"referrals": [{"status": "issued"}]}
        })


def test_duplicate_or_empty_evidence_references_are_rejected():
    with pytest.raises(HTTPException):
        validate_healthcare_interaction_payload({
            "healthcareInteraction": {
                "investigations": [{
                    "name": "Lab test", "status": "pending",
                    "evidence_ids": ["evidence-1", "evidence-1"],
                }]
            }
        })


def test_discharge_instructions_are_structured_not_a_freeform_scalar():
    with pytest.raises(HTTPException):
        validate_healthcare_interaction_payload({
            "healthcareInteraction": {"discharge_instructions": "Take care at home"}
        })
