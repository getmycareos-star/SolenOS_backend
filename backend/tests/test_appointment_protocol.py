from datetime import date, datetime, timezone

import pytest
from pydantic import ValidationError

from app.schemas.appointment_protocol import AppointmentModelProposal
from app.services.appointment_protocol import validate_appointment_model_proposal
from app.schemas.time_location import AppointmentCreate, AppointmentLifecycleUpdate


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
        "field_source_refs": {"title": ["care-event-1"]},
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
        field_source_refs={
            "title": ["care-event-1"],
            "scheduled_start": ["care-event-1"],
            "timezone": ["care-event-1"],
        },
    ))
    assert result.scheduled_start.utcoffset().total_seconds() == -18000


def test_exact_appointment_rejects_naive_datetime():
    with pytest.raises(ValidationError):
        AppointmentModelProposal.model_validate(base_proposal(
            time_precision="exact",
            scheduled_start="2027-01-12T10:00:00",
            timezone="America/New_York",
            field_source_refs={
                "title": ["care-event-1"],
                "scheduled_start": ["care-event-1"],
                "timezone": ["care-event-1"],
            },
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
        field_source_refs={
            "title": ["care-event-1"],
            "scheduled_date": ["care-event-1"],
        },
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
            field_source_refs={
                "title": ["care-event-1"],
                "scheduled_start": ["care-event-1"],
                "scheduled_end": ["care-event-1"],
                "timezone": ["care-event-1"],
            },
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
            base_proposal(
                source_refs=["made-up-source"],
                field_source_refs={"title": ["made-up-source"]},
            ),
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
        '"time_precision":"unknown","source_refs":["care-event-1"],'
        '"field_source_refs":{"title":["care-event-1"]}}',
        authorized_source_ids={"care-event-1"},
    )
    assert result["operation"] == "suggest"



def test_existing_appointment_create_rejects_naive_scheduled_datetime():
    with pytest.raises(ValidationError):
        AppointmentCreate(
            person_id="person-1",
            title="Specialist appointment",
            scheduled_at="2027-01-12T10:00:00",
            created_by_caregiver_id="caregiver-1",
        )


def test_existing_appointment_create_rejects_timezone_abbreviation():
    with pytest.raises(ValidationError):
        AppointmentCreate(
            person_id="person-1",
            title="Specialist appointment",
            scheduled_at="2027-01-12T10:00:00-05:00",
            scheduled_at_timezone="EST",
            created_by_caregiver_id="caregiver-1",
        )


def test_existing_appointment_create_accepts_explicit_instant_and_iana_timezone():
    appointment = AppointmentCreate(
        person_id="person-1",
        title="Specialist appointment",
        scheduled_at="2027-01-12T15:00:00Z",
        scheduled_at_timezone="America/New_York",
        created_by_caregiver_id="caregiver-1",
    )
    assert appointment.scheduled_at.utcoffset().total_seconds() == 0
    assert appointment.scheduled_at_timezone == "America/New_York"


def test_existing_appointment_create_preserves_unknown_date():
    appointment = AppointmentCreate(
        person_id="person-1",
        title="Specialist appointment",
        created_by_caregiver_id="caregiver-1",
    )
    assert appointment.scheduled_at is None


def test_existing_appointment_create_rejects_date_unknown_with_timestamp():
    with pytest.raises(ValidationError):
        AppointmentCreate(
            person_id="person-1",
            title="Specialist appointment",
            scheduled_at="2027-01-12T15:00:00Z",
            status="date_unknown",
            created_by_caregiver_id="caregiver-1",
        )


def test_lifecycle_schema_rejects_reschedule_without_replacement_date():
    with pytest.raises(ValidationError):
        AppointmentLifecycleUpdate(
            expected_revision=1,
            status="rescheduled",
        )


def test_existing_appointment_lifecycle_update_rejects_naive_datetime():
    with pytest.raises(ValidationError):
        AppointmentLifecycleUpdate(
            status="rescheduled",
            scheduled_at="2027-01-12T10:00:00",
        )



def test_named_participant_requires_source_attribution():
    with pytest.raises(ValidationError):
        AppointmentModelProposal.model_validate(base_proposal(
            participants=[{
                "role": "professional",
                "display_name": "Dr Example",
                "participation_state": "proposed",
            }],
            field_source_refs={
                "title": ["care-event-1"],
                "participants": ["care-event-1"],
            },
        ))


def test_provider_name_requires_field_level_source_attribution():
    with pytest.raises(ValidationError):
        AppointmentModelProposal.model_validate(base_proposal(
            provider_name="Dr Example",
        ))


def test_field_level_source_reference_must_be_in_authorized_source_list():
    with pytest.raises(ValidationError):
        AppointmentModelProposal.model_validate(base_proposal(
            provider_name="Dr Example",
            field_source_refs={
                "title": ["care-event-1"],
                "provider_name": ["invented-source"],
            },
        ))


def test_existing_appointment_create_rejects_exact_time_without_iana_timezone():
    with pytest.raises(ValidationError):
        AppointmentCreate(
            person_id="person-1",
            title="Specialist appointment",
            scheduled_at="2027-01-12T15:00:00Z",
            created_by_caregiver_id="caregiver-1",
        )


def test_lifecycle_schema_accepts_naive_local_wall_time_only_with_valid_iana_zone():
    update = AppointmentLifecycleUpdate(
        expected_revision=1,
        status="rescheduled",
        scheduled_at_local="2027-02-10T10:00:00",
        scheduled_at_timezone="America/New_York",
    )
    assert update.scheduled_at_local is not None
    assert update.scheduled_at_local.tzinfo is None

    with pytest.raises(ValidationError):
        AppointmentLifecycleUpdate(
            expected_revision=1,
            status="rescheduled",
            scheduled_at_local="2027-02-10T10:00:00",
            scheduled_at_timezone="EST",
        )


def test_appointment_create_preserves_date_only_without_midnight_timestamp():
    appointment = AppointmentCreate(
        person_id="person-1",
        title="Specialist visit",
        scheduled_date="2027-02-10",
        created_by_caregiver_id="caregiver-1",
    )
    assert appointment.scheduled_at is None
    assert appointment.scheduled_date.isoformat() == "2027-02-10"
    assert appointment.time_precision == "date_only"


def test_appointment_create_rejects_exact_and_date_only_values_together():
    with pytest.raises(ValidationError):
        AppointmentCreate(
            person_id="person-1",
            title="Specialist visit",
            scheduled_at="2027-02-10T15:00:00Z",
            scheduled_at_timezone="America/New_York",
            scheduled_date="2027-02-10",
            created_by_caregiver_id="caregiver-1",
        )


def test_model_proposal_date_only_requires_date_and_rejects_timestamp():
    date_only = AppointmentModelProposal.model_validate(base_proposal(
        time_precision="date_only",
        scheduled_date="2027-02-10",
        field_source_refs={"title": ["care-event-1"], "scheduled_date": ["care-event-1"]},
    ))
    assert date_only.scheduled_date.isoformat() == "2027-02-10"
    assert date_only.scheduled_start is None

    with pytest.raises(ValidationError):
        AppointmentModelProposal.model_validate(base_proposal(
            time_precision="date_only",
            scheduled_date="2027-02-10",
            scheduled_start="2027-02-10T15:00:00Z",
            timezone="America/New_York",
            field_source_refs={
                "title": ["care-event-1"],
                "scheduled_date": ["care-event-1"],
                "scheduled_start": ["care-event-1"],
                "timezone": ["care-event-1"],
            },
        ))



def test_appointment_create_accepts_naive_local_wall_time_with_iana_zone():
    appointment = AppointmentCreate(
        person_id="person-1",
        title="Neurology consultation",
        scheduled_at_local="2027-02-10T10:30:00",
        scheduled_at_timezone="America/Chicago",
        created_by_caregiver_id="caregiver-1",
    )
    assert appointment.scheduled_at_local.tzinfo is None
    assert appointment.time_precision == "exact"


def test_appointment_create_rejects_local_wall_time_without_timezone_or_with_offset():
    with pytest.raises(ValidationError):
        AppointmentCreate(
            person_id="person-1",
            title="Neurology consultation",
            scheduled_at_local="2027-02-10T10:30:00",
            created_by_caregiver_id="caregiver-1",
        )
    with pytest.raises(ValidationError):
        AppointmentCreate(
            person_id="person-1",
            title="Neurology consultation",
            scheduled_at_local="2027-02-10T10:30:00-06:00",
            scheduled_at_timezone="America/Chicago",
            created_by_caregiver_id="caregiver-1",
        )


def test_local_appointment_time_rejects_dst_gap_and_overlap():
    from fastapi import HTTPException
    from app.api.v1 import _resolve_local_appointment_datetime

    with pytest.raises(HTTPException) as gap:
        _resolve_local_appointment_datetime(
            datetime(2027, 3, 14, 2, 30),
            "America/New_York",
        )
    assert gap.value.status_code == 422

    with pytest.raises(HTTPException) as overlap:
        _resolve_local_appointment_datetime(
            datetime(2027, 11, 7, 1, 30),
            "America/New_York",
        )
    assert overlap.value.status_code == 422


def test_local_appointment_time_resolves_unambiguous_wall_time_to_utc():
    from app.api.v1 import _resolve_local_appointment_datetime

    resolved = _resolve_local_appointment_datetime(
        datetime(2027, 2, 10, 10, 30),
        "America/Chicago",
    )
    assert resolved.tzinfo is not None
    assert resolved.utcoffset().total_seconds() == 0
    assert resolved.hour == 16
    assert resolved.minute == 30
