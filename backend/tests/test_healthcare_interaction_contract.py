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


def test_structured_interaction_is_returned_in_read_only_outcome_with_report_provenance(client):
    test_client, owner, _ = client
    headers = {"Authorization": f"Bearer {owner['access_token']}"}
    created = test_client.post("/api/v1/appointment-workspaces", headers=headers, json={
        "status": "outcome_pending",
        "payload": {
            "healthcareInteraction": {
                "type": "hospital_discharge",
                "occurred_at": "2026-12-06T10:00:00+01:00",
                "facility": "Community hospital",
                "summary": "Caregiver recorded the discharge discussion.",
                "investigations": [{"name": "Blood test", "status": "pending"}],
                "referrals": [{"specialty_or_provider": "Memory clinic", "status": "issued"}],
                "discharge_instructions": [{"text": "Arrange the documented follow-up."}],
            }
        },
        "change_reason": "Record discharge interaction",
    })
    assert created.status_code == 201, created.text
    record_id = created.json()["id"]

    draft = test_client.get(
        f"/api/v1/appointment-workspaces/{record_id}/outcome-draft",
        headers=headers,
    )
    assert draft.status_code == 200, draft.text
    body = draft.json()
    interaction = body["healthcare_interaction"]
    assert interaction["type"] == "hospital_discharge"
    assert interaction["investigations"][0]["status"] == "pending"
    assert interaction["referrals"][0]["status"] == "issued"
    assert interaction["source_record_id"] == record_id
    assert interaction["source_record_version"] == 1
    assert interaction["epistemic_status"] == "caregiver_reported"
    assert interaction["independently_verified"] is False
    assert body["read_only"] is True
    assert body["updates_lcr"] is False


def test_workspace_write_rejects_invalid_structured_interaction(client):
    test_client, owner, _ = client
    headers = {"Authorization": f"Bearer {owner['access_token']}"}
    response = test_client.post("/api/v1/appointment-workspaces", headers=headers, json={
        "status": "outcome_pending",
        "payload": {
            "healthcareInteraction": {
                "type": "hospital_discharge",
                "investigations": [{"name": "Blood test", "status": "normal"}],
            }
        },
        "change_reason": "Reject invalid investigation status",
    })
    assert response.status_code == 422, response.text
