"""Strict caregiver-managed appointment booking lifecycle contract."""
from __future__ import annotations

from datetime import date, datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

BookingStatus = Literal[
    "unverified_legacy",
    "not_booked",
    "booking_requested",
    "confirmed",
    "cancelled",
    "rescheduled",
]


class BookingEvidence(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    confirmation_method: Literal["phone", "in_person", "provider_message", "provider_portal", "other"]
    provider_contact_name: str | None = Field(default=None, max_length=240)
    provider_contact_role: str | None = Field(default=None, max_length=160)
    provider_reference: str | None = Field(default=None, max_length=240)
    confirmation_notes: str | None = Field(default=None, max_length=4000)
    confirmed_at: datetime

    @field_validator("confirmed_at")
    @classmethod
    def aware_confirmation_time(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("confirmed_at must include an explicit UTC offset")
        return value


    @model_validator(mode="after")
    def require_confirmation_detail(self):
        if not any((
            (self.provider_contact_name or "").strip(),
            (self.provider_reference or "").strip(),
            (self.confirmation_notes or "").strip(),
        )):
            raise ValueError(
                "provider confirmation requires a contact name, provider reference, or confirmation notes"
            )
        return self


class BookingStatusChange(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    status: BookingStatus
    expected_revision: int = Field(ge=1)
    reason: str | None = Field(default=None, max_length=2000)
    evidence: BookingEvidence | None = None
    scheduled_at: datetime | None = None
    scheduled_date: date | None = None
    scheduled_at_timezone: str | None = Field(default=None, max_length=64)
    idempotency_key: str | None = Field(default=None, min_length=8, max_length=128, pattern=r"^[A-Za-z0-9._:-]+$")

    @model_validator(mode="after")
    def validate_payload(self):
        if self.status == "confirmed" and self.evidence is None:
            raise ValueError("confirmed requires explicit provider confirmation evidence")
        if self.status != "confirmed" and self.evidence is not None:
            raise ValueError("confirmation evidence is only valid for confirmed")
        if self.scheduled_at is not None and (self.scheduled_at.tzinfo is None or self.scheduled_at.utcoffset() is None):
            raise ValueError("scheduled_at must include an explicit UTC offset")
        if self.scheduled_at_timezone is not None and not self.scheduled_at_timezone.strip():
            raise ValueError("scheduled_at_timezone cannot be blank")
        if self.scheduled_at is not None and self.scheduled_date is not None:
            raise ValueError("provide scheduled_at or scheduled_date, not both")
        if self.scheduled_at_timezone is not None and self.scheduled_at is None:
            raise ValueError("scheduled_at_timezone is only valid with scheduled_at")
        if self.status == "rescheduled" and self.scheduled_at is None and self.scheduled_date is None:
            raise ValueError("rescheduled requires a new scheduled_at or scheduled_date")
        return self


_ALLOWED_TRANSITIONS: dict[str, frozenset[str]] = {
    "unverified_legacy": frozenset({"not_booked", "booking_requested", "confirmed", "cancelled", "rescheduled"}),
    "not_booked": frozenset({"booking_requested", "confirmed", "cancelled", "rescheduled"}),
    "booking_requested": frozenset({"not_booked", "confirmed", "cancelled", "rescheduled"}),
    "confirmed": frozenset({"cancelled", "rescheduled"}),
    "rescheduled": frozenset({"not_booked", "booking_requested", "confirmed", "cancelled", "rescheduled"}),
    "cancelled": frozenset({"not_booked", "booking_requested", "rescheduled"}),
}


def validate_booking_status_transition(current: str, requested: str) -> None:
    allowed = _ALLOWED_TRANSITIONS.get(str(current))
    if allowed is None or requested not in allowed:
        raise ValueError(f"invalid appointment booking transition: {current} -> {requested}")


def validate_booking_transition(current: str, change: BookingStatusChange) -> None:
    validate_booking_status_transition(current, change.status)
