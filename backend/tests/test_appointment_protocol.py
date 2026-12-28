from datetime import date, datetime, timezone

import pytest
from pydantic import ValidationError

from app.schemas.appointment_protocol import AppointmentModelProposal
from app.services.appointment_protocol import validate_appointment_model_proposal


def base_proposal(**updates):
    value = {
        "contract_version": "solenos.appointment.v1",
        "operation": "create",
        "category": "medical",
        "title": "Neurology consultation",
        "time_precision": "unknown",
        "provider_availability": "unknown",
        "confirmation_state": "awaiting_professional",
        "source_refs": ["care-event-1"],
        "unresolved_fields": ["appointment date", "appointment time"],
    }
    value.update(updates)
    return value


def test_model_proposal_preserves_unknown_time_without_inventing_a_date():
    result = validate_appointment_model_proposal(
        base_proposal(), authorized_source_ids={"care-event-1"}
    )
    assert result["time_precision"] == "unknown"
    assert result["scheduled_start"] is None
    assert result["scheduled_date"] is None


def test_exact_appointment_requires_timezone_aware_instant_and_iana_zone():
    result = AppointmentModelProposal.model_validate(base_proposal(
        time_precision="exact",
        scheduled_start="2027-01-12T10:00:00-05:00",
        timezone="America/New_York",
        scheduled_date=None,
    ))
    assert result.scheduled_start.utcoffset().total_seconds() == -18000


def test_exact_appointment_rejects_naive_datetime():
    with pytest.raises(ValidationError):
        AppointmentModelProposal.model_validate(base_proposal(
            time_precision="exact",
            scheduled_start="2027-01-12T10:00:00",
            timezone="America/New_York",
        ))


def test_exact_appointment_rejects_timezone_abbreviation():
    with pytest.raises(ValidationError):
        AppointmentModelProposal.model_validate(base_proposal(
            time_precision="exact",
            scheduled_start="2027-01-12T10:00:00-05:00",
            timezone="EST",
        ))


def test_date_only_is_not_promoted_to_midnight_datetime():
    result = AppointmentModelProposal.model_validate(base_proposal(
        time_precision="date_only",
        scheduled_date="2027-01-12",
    ))
    assert result.scheduled_date == date(2027, 1, 12)
    assert result.scheduled_start is None


def test_exact_end_must_follow_start():
    with pytest.raises(ValidationError):
        AppointmentModelProposal.model_validate(base_proposal(
            time_precision="exact",
            scheduled_start="2027-01-12T10:00:00Z",
            scheduled_end="2027-01-12T09:00:00Z",
            timezone="UTC",
        ))


@pytest.mark.parametrize("forbidden", [
    {"status": "confirmed"},
    {"confirmed_at": "2027-01-01T00:00:00Z"},
    {"person_id": "another-person"},
    {"caregiver_id": "another-caregiver"},
    {"provider_availability": "verified"},
    {"confirmation_state": "confirmed"},
])
def test_model_cannot_emit_authoritative_identity_or_confirmation(forbidden):
    with pytest.raises(ValidationError):
        AppointmentModelProposal.model_validate(base_proposal(**forbidden))


def test_update_and_cancel_require_existing_target_id():
    with pytest.raises(ValidationError):
        AppointmentModelProposal.model_validate(base_proposal(operation="reschedule"))
    result = AppointmentModelProposal.model_validate(base_proposal(
        operation="reschedule",
        target_appointment_id="appointment-123",
    ))
    assert result.target_appointment_id == "appointment-123"


def test_cancel_does_not_replace_appointment_time():
    with pytest.raises(ValidationError):
        AppointmentModelProposal.model_validate(base_proposal(
            operation="cancel",
            target_appointment_id="appointment-123",
            time_precision="date_only",
            scheduled_date="2027-01-12",
        ))


def test_model_cannot_fabricate_or_cross_scope_source_references():
    with pytest.raises(ValueError, match="outside the authorized context"):
        validate_appointment_model_proposal(
            base_proposal(source_refs=["made-up-source"]),
            authorized_source_ids={"care-event-1"},
        )


def test_participant_must_be_grounded_in_a_listed_source():
    with pytest.raises(ValidationError):
        AppointmentModelProposal.model_validate(base_proposal(
            participants=[{
                "role": "professional",
                "display_name": "Dr Example",
                "source_ref": "unlisted-source",
                "participation_state": "proposed",
            }]
        ))


def test_model_json_string_is_supported_without_accepting_extra_keys():
    result = validate_appointment_model_proposal(
        '{"contract_version":"solenos.appointment.v1","operation":"suggest",'
        '"category":"family_coordination","title":"Family care meeting",'
        '"time_precision":"unknown","source_refs":["care-event-1"]}',
        authorized_source_ids={"care-event-1"},
    )
    assert result["operation"] == "suggest"
