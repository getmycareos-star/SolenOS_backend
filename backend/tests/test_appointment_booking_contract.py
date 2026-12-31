from datetime import datetime, timezone

import pytest
from pydantic import ValidationError

from app.schemas.appointment_booking import (
    BookingEvidence,
    BookingStatusChange,
    validate_booking_transition,
)


def _evidence():
    return BookingEvidence(
        confirmation_method="phone",
        confirmed_by_caregiver_id="caregiver-1",
        provider_contact_name="Clinic reception",
        confirmation_notes="Caregiver reports the clinic confirmed the appointment.",
        confirmed_at=datetime(2026, 12, 30, 10, 0, tzinfo=timezone.utc),
    )


def test_confirmed_requires_provider_confirmation_evidence():
    with pytest.raises(ValidationError):
        BookingStatusChange(status="confirmed", actor_caregiver_id="caregiver-1")


def test_confirmed_accepts_explicit_caregiver_attributed_evidence():
    change = BookingStatusChange(
        status="confirmed",
        actor_caregiver_id="caregiver-1",
        evidence=_evidence(),
    )
    validate_booking_transition("booking_requested", change)


def test_proposal_acceptance_is_not_a_booking_confirmation():
    change = BookingStatusChange(
        status="booking_requested",
        actor_caregiver_id="caregiver-1",
    )
    validate_booking_transition("not_booked", change)


def test_confirmed_cannot_transition_directly_from_not_booked():
    change = BookingStatusChange(
        status="confirmed",
        actor_caregiver_id="caregiver-1",
        evidence=_evidence(),
    )
    with pytest.raises(ValueError, match="invalid appointment booking transition"):
        validate_booking_transition("not_booked", change)


def test_rescheduled_requires_new_date_or_time():
    with pytest.raises(ValidationError):
        BookingStatusChange(status="rescheduled", actor_caregiver_id="caregiver-1")


def test_rescheduled_accepts_explicit_new_time():
    change = BookingStatusChange(
        status="rescheduled",
        actor_caregiver_id="caregiver-1",
        scheduled_at=datetime(2027, 1, 8, 9, 30, tzinfo=timezone.utc),
    )
    validate_booking_transition("confirmed", change)


def test_confirmation_evidence_cannot_be_attached_to_non_confirmed_state():
    with pytest.raises(ValidationError):
        BookingStatusChange(
            status="booking_requested",
            actor_caregiver_id="caregiver-1",
            evidence=_evidence(),
        )


def test_naive_confirmation_timestamp_is_rejected():
    with pytest.raises(ValidationError):
        BookingEvidence(
            confirmation_method="phone",
            confirmed_by_caregiver_id="caregiver-1",
            confirmed_at=datetime(2026, 12, 30, 10, 0),
        )


def test_cancelled_appointment_can_be_reopened_for_new_booking_attempt():
    change = BookingStatusChange(
        status="booking_requested",
        actor_caregiver_id="caregiver-1",
        reason="Caregiver is arranging a new appointment.",
    )
    validate_booking_transition("cancelled", change)
