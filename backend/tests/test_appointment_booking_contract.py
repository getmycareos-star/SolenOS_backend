from datetime import date, datetime, timezone
import pytest
from pydantic import ValidationError
from app.schemas.appointment_booking import BookingStatusChange, BookingEvidence, validate_booking_transition


def evidence():
    return BookingEvidence(
        confirmation_method="phone",
        provider_contact_name="Clinic reception",
        confirmed_at=datetime(2026, 12, 31, 9, 0, tzinfo=timezone.utc),
    )


def test_idempotency_key_is_required_for_booking_writes():
    with pytest.raises(ValidationError):
        BookingStatusChange(status="booking_requested", expected_revision=1)


def test_confirmed_requires_provider_evidence():
    with pytest.raises(ValidationError):
        BookingStatusChange(idempotency_key="contract-test-001", status="confirmed", expected_revision=1)


def test_provider_confirmation_requires_attributable_detail():
    with pytest.raises(ValidationError):
        BookingEvidence(
            confirmation_method="phone",
            confirmed_at=datetime(2026, 12, 31, 9, 0, tzinfo=timezone.utc),
        )


def test_confirmed_is_allowed_from_booking_requested_with_evidence():
    change = BookingStatusChange(idempotency_key="contract-test-001", status="confirmed", expected_revision=2, evidence=evidence())
    validate_booking_transition("booking_requested", change)


def test_acceptance_or_request_does_not_mean_confirmed():
    change = BookingStatusChange(idempotency_key="contract-test-001", status="booking_requested", expected_revision=1)
    validate_booking_transition("not_booked", change)


def test_direct_provider_confirmation_from_not_booked_requires_evidence():
    change = BookingStatusChange(idempotency_key="contract-test-001", status="confirmed", expected_revision=1, evidence=evidence())
    validate_booking_transition("not_booked", change)


def test_legacy_records_are_not_assumed_confirmed():
    change = BookingStatusChange(idempotency_key="contract-test-001", status="not_booked", expected_revision=1)
    validate_booking_transition("unverified_legacy", change)


def test_reschedule_requires_new_date_or_time():
    with pytest.raises(ValidationError):
        BookingStatusChange(idempotency_key="contract-test-001", status="rescheduled", expected_revision=1)


def test_reschedule_rejects_naive_datetime():
    with pytest.raises(ValidationError):
        BookingStatusChange(idempotency_key="contract-test-001", 
            status="rescheduled", expected_revision=1,
            scheduled_at=datetime(2027, 1, 8, 10, 0),
        )


def test_confirmation_evidence_cannot_be_supplied_for_booking_requested():
    with pytest.raises(ValidationError):
        BookingStatusChange(idempotency_key="contract-test-001", status="booking_requested", expected_revision=1, evidence=evidence())


def test_client_cannot_supply_caregiver_identity():
    with pytest.raises(ValidationError):
        BookingStatusChange(idempotency_key="contract-test-001", status="booking_requested", expected_revision=1, caregiver_id="forged")


def test_revision_is_required_for_optimistic_concurrency():
    with pytest.raises(ValidationError):
        BookingStatusChange(idempotency_key="contract-test-001", status="booking_requested")


def test_timezone_cannot_be_supplied_without_exact_scheduled_time():
    with pytest.raises(ValidationError):
        BookingStatusChange(idempotency_key="contract-test-001", 
            status="rescheduled",
            expected_revision=1,
            scheduled_date=date(2027, 1, 8),
            scheduled_at_timezone="America/New_York",
        )


def test_exact_reschedule_accepts_explicit_iana_timezone():
    change = BookingStatusChange(idempotency_key="contract-test-001", 
        status="rescheduled",
        expected_revision=1,
        scheduled_at=datetime(2027, 1, 8, 15, 0, tzinfo=timezone.utc),
        scheduled_at_timezone="America/New_York",
    )
    assert change.scheduled_at_timezone == "America/New_York"
