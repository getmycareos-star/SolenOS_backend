from datetime import datetime, timezone
import pytest
from pydantic import ValidationError
from app.schemas.appointment_booking import BookingStatusChange, BookingEvidence, validate_booking_transition


def evidence():
    return BookingEvidence(
        confirmation_method="phone",
        provider_contact_name="Clinic reception",
        confirmed_at=datetime(2026, 12, 31, 9, 0, tzinfo=timezone.utc),
    )


def test_confirmed_requires_provider_evidence():
    with pytest.raises(ValidationError):
        BookingStatusChange(status="confirmed", expected_revision=1)


def test_confirmed_is_allowed_from_booking_requested_with_evidence():
    change = BookingStatusChange(status="confirmed", expected_revision=2, evidence=evidence())
    validate_booking_transition("booking_requested", change)


def test_acceptance_or_request_does_not_mean_confirmed():
    change = BookingStatusChange(status="booking_requested", expected_revision=1)
    validate_booking_transition("not_booked", change)


def test_cannot_jump_from_not_booked_to_confirmed():
    change = BookingStatusChange(status="confirmed", expected_revision=1, evidence=evidence())
    with pytest.raises(ValueError):
        validate_booking_transition("not_booked", change)


def test_legacy_records_are_not_assumed_confirmed():
    change = BookingStatusChange(status="not_booked", expected_revision=1)
    validate_booking_transition("unverified_legacy", change)


def test_reschedule_requires_new_date_or_time():
    with pytest.raises(ValidationError):
        BookingStatusChange(status="rescheduled", expected_revision=1)


def test_reschedule_rejects_naive_datetime():
    with pytest.raises(ValidationError):
        BookingStatusChange(
            status="rescheduled", expected_revision=1,
            scheduled_at=datetime(2027, 1, 8, 10, 0),
        )


def test_confirmation_evidence_cannot_be_supplied_for_booking_requested():
    with pytest.raises(ValidationError):
        BookingStatusChange(status="booking_requested", expected_revision=1, evidence=evidence())


def test_client_cannot_supply_caregiver_identity():
    with pytest.raises(ValidationError):
        BookingStatusChange(status="booking_requested", expected_revision=1, caregiver_id="forged")


def test_revision_is_required_for_optimistic_concurrency():
    with pytest.raises(ValidationError):
        BookingStatusChange(status="booking_requested")
