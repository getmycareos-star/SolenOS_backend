"""Provider-neutral, untrusted AI appointment proposal contract.

This schema deliberately cannot represent a confirmed booking, accepted attendance,
completed visit, or authoritative care fact. Those states require separate,
server-authorized human/provider events.
"""
from datetime import date, datetime
from typing import Literal, Optional
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


AppointmentCategory = Literal[
    "medical",
    "care_service",
    "therapy",
    "professional_consultation",
    "family_coordination",
    "administrative",
    "community",
    "other",
]
AppointmentOperation = Literal["create", "suggest", "update", "reschedule", "cancel"]
TimePrecision = Literal["exact", "date_only", "unknown"]


class AppointmentProposalParticipant(BaseModel):
    """A proposed participant; acceptance is never inferred by the model."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    role: Literal["care_recipient", "family_caregiver", "professional", "organizer", "other"]
    display_name: Optional[str] = Field(default=None, max_length=160)
    source_ref: Optional[str] = Field(default=None, min_length=1, max_length=160)
    participation_state: Literal["not_asked", "proposed"] = "not_asked"


class AppointmentModelProposal(BaseModel):
    """Canonical JSON contract emitted by any model adapter."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    contract_version: Literal["solenos.appointment.v1"] = "solenos.appointment.v1"
    operation: AppointmentOperation
    target_appointment_id: Optional[str] = Field(default=None, min_length=1, max_length=160)
    category: AppointmentCategory
    title: str = Field(min_length=2, max_length=240)
    purpose: Optional[str] = Field(default=None, max_length=4000)
    time_precision: TimePrecision = "unknown"
    scheduled_date: Optional[date] = None
    scheduled_start: Optional[datetime] = None
    scheduled_end: Optional[datetime] = None
    timezone: Optional[str] = Field(default=None, max_length=80)
    location_mode: Literal["in_person", "virtual", "telephone", "unknown"] = "unknown"
    location: Optional[str] = Field(default=None, max_length=1000)
    provider_name: Optional[str] = Field(default=None, max_length=240)
    # AI output cannot claim provider availability or booking confirmation.
    provider_availability: Literal["unknown", "not_checked"] = "unknown"
    confirmation_state: Literal[
        "not_requested", "awaiting_family", "awaiting_professional", "awaiting_both"
    ] = "not_requested"
    participants: list[AppointmentProposalParticipant] = Field(default_factory=list, max_length=20)
    source_refs: list[str] = Field(default_factory=list, max_length=50)
    field_source_refs: dict[str, list[str]] = Field(default_factory=dict, max_length=20)
    unresolved_fields: list[str] = Field(default_factory=list, max_length=30)

    @field_validator("timezone")
    @classmethod
    def validate_iana_timezone(cls, value):
        if value is None:
            return value
        # Reject abbreviations such as EST/PST: they are ambiguous across
        # regions and often omit daylight-saving transitions. Accept region
        # identifiers plus explicit UTC aliases only.
        if "/" not in value and value not in {"UTC", "Etc/UTC", "Etc/GMT"}:
            raise ValueError("timezone must be an IANA region identifier, not an abbreviation")
        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError):
            raise ValueError("timezone must be a valid IANA timezone identifier") from None
        return value

    @field_validator("scheduled_start", "scheduled_end")
    @classmethod
    def require_aware_datetime(cls, value):
        if value is not None and (value.tzinfo is None or value.utcoffset() is None):
            raise ValueError("appointment datetimes must include an explicit UTC offset")
        return value

    @model_validator(mode="after")
    def enforce_contract_invariants(self):
        if self.operation in {"update", "reschedule", "cancel"} and not self.target_appointment_id:
            raise ValueError("update, reschedule, and cancel proposals require target_appointment_id")
        if self.operation in {"create", "suggest"} and self.target_appointment_id:
            raise ValueError("create and suggest proposals cannot target an existing appointment")

        if self.time_precision == "exact":
            if self.scheduled_start is None or self.scheduled_date is not None or self.timezone is None:
                raise ValueError("exact time requires scheduled_start and an IANA timezone, not scheduled_date")
            if self.scheduled_end is not None and self.scheduled_end <= self.scheduled_start:
                raise ValueError("scheduled_end must be later than scheduled_start")
        elif self.time_precision == "date_only":
            if self.scheduled_date is None or self.scheduled_start is not None or self.scheduled_end is not None:
                raise ValueError("date_only requires scheduled_date and forbids exact datetimes")
        elif any((self.scheduled_date, self.scheduled_start, self.scheduled_end)):
            raise ValueError("unknown time precision cannot carry a date or datetime")

        if self.operation == "cancel" and self.time_precision != "unknown":
            raise ValueError("cancellation proposals must not invent or replace appointment timing")
        refs = self.source_refs
        if len(refs) != len(set(refs)):
            raise ValueError("source_refs must not contain duplicates")
        allowed_fields = {
            "title", "purpose", "scheduled_date", "scheduled_start", "scheduled_end",
            "timezone", "location", "provider_name", "participants",
        }
        unknown_fields = set(self.field_source_refs) - allowed_fields
        if unknown_fields:
            raise ValueError("field_source_refs contains unsupported field names")
        for field_name, field_refs in self.field_source_refs.items():
            if not field_refs or len(field_refs) != len(set(field_refs)):
                raise ValueError("each field_source_refs entry must contain unique source IDs")
            if not set(field_refs).issubset(set(refs)):
                raise ValueError("field_source_refs may only use IDs listed in source_refs")
        required_source_fields = {"title"}
        if self.purpose is not None:
            required_source_fields.add("purpose")
        if self.scheduled_date is not None:
            required_source_fields.add("scheduled_date")
        if self.scheduled_start is not None:
            required_source_fields.add("scheduled_start")
        if self.scheduled_end is not None:
            required_source_fields.add("scheduled_end")
        if self.timezone is not None:
            required_source_fields.add("timezone")
        if self.location is not None:
            required_source_fields.add("location")
        if self.provider_name is not None:
            required_source_fields.add("provider_name")
        if self.participants:
            required_source_fields.add("participants")
        missing_field_sources = required_source_fields - set(self.field_source_refs)
        if missing_field_sources:
            raise ValueError(
                "material appointment fields require field-level source references: "
                + ", ".join(sorted(missing_field_sources))
            )
        for participant in self.participants:
            if participant.source_ref and participant.source_ref not in refs:
                raise ValueError("participant source_ref must also appear in source_refs")
            if participant.display_name and not participant.source_ref:
                raise ValueError("named participants require an explicit source_ref")
        return self
