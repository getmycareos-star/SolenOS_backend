"""Caregiver-managed appointment booking state contract.

This contract deliberately excludes provider search and automated booking.
A Confirmed state requires an explicit caregiver-recorded provider confirmation
event. AI proposal acceptance and an appointment row are never confirmation.
"""
from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


BookingStatus = Literal[
    "not_booked",
    "booking_requested",
    "confirmed",
    "cancelled",
    "rescheduled",
]


class BookingEvidence(BaseModel):
    """Attributable evidence for a caregiver-reported booking event."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    confirmation_method: Literal[
        "phone", "in_person", "provider_message", "provider_portal", "other"
    ]
    confirmed_by_caregiver_id: str = Field(min_length=1, max_length=36)
    provider_contact_name: str | None = Field(default=None, max_length=240)
    provider_contact_role: str | None = Field(default=None, max_length=160)
    provider_reference: str | None = Field(default=None, max_length=240)
    confirmation_notes: str | None = Field(default=None, max_length=4000)
    confirmed_at: datetime

    @field_validator("confirmed_at")
    @classmethod
    def timestamp_must_be_aware(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("confirmed_at must include an explicit UTC offset")
        return value


class BookingStatusChange(BaseModel):
    """Requested state change; persistence and authorization remain server-owned."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    status: BookingStatus
    actor_caregiver_id: str = Field(min_length=1, max_length=36)
    reason: str | None = Field(default=None, max_length=2000)
    evidence: BookingEvidence | None = None
    scheduled_at: datetime | None = None
    scheduled_date: str | None = Field(default=None, max_length=10)

    @model_validator(mode="after")
    def validate_status_evidence(self):
        if self.status == "confirmed" and self.evidence is None:
            raise ValueError("confirmed status requires explicit provider-confirmation evidence")
        if self.status != "confirmed" and self.evidence is not None:
            raise ValueError("provider-confirmation evidence is only valid for confirmed status")
        if self.status == "rescheduled" and self.scheduled_at is None and self.scheduled_date is None:
            raise ValueError("rescheduled status requires a newly recorded date or time")
        if self.scheduled_at is not None and (
            self.scheduled_at.tzinfo is None or self.scheduled_at.utcoffset() is None
        ):
            raise ValueError("scheduled_at must include an explicit UTC offset")
        return self


_ALLOWED_TRANSITIONS: dict[str, frozenset[str]] = {
    "not_booked": frozenset({"booking_requested", "cancelled"}),
    "booking_requested": frozenset({"not_booked", "confirmed", "cancelled", "rescheduled"}),
    "confirmed": frozenset({"cancelled", "rescheduled"}),
    "rescheduled": frozenset({"booking_requested", "confirmed", "cancelled", "rescheduled"}),
    "cancelled": frozenset({"not_booked", "booking_requested"}),
}


def validate_booking_transition(current: str, change: BookingStatusChange) -> None:
    """Reject illegal booking transitions without mutating any appointment record."""
    allowed = _ALLOWED_TRANSITIONS.get(str(current))
    if allowed is None or change.status not in allowed:
        raise ValueError(f"invalid appointment booking transition: {current} -> {change.status}")
