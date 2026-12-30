from pydantic import BaseModel, Field, field_validator, model_validator
from datetime import date, datetime
from typing import Optional, List, Any, Dict, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


class CareWindowBase(BaseModel):
    person_id: str
    window_type: str
    source_event_id: Optional[str] = None
    started_at: datetime
    ended_at: Optional[datetime] = None
    ends_at: datetime
    status: str = "active"
    time_provenance: Optional[str] = None
    extra_metadata: Optional[List[Any]] = None


class CareWindowCreate(CareWindowBase):
    pass


class CareWindow(CareWindowBase):
    id: str
    created_at: datetime

    class Config:
        from_attributes = True


class AppointmentBase(BaseModel):
    person_id: str
    title: str
    scheduled_at: Optional[datetime] = None
    scheduled_date: Optional[date] = None
    time_precision: Literal["exact", "date_only", "unknown"] = "unknown"
    scheduled_at_timezone: Optional[str] = None
    location: Optional[str] = None
    location_type: Optional[str] = None
    provider: Optional[str] = None
    healthcare_org: Optional[str] = None
    preparation_notes: Optional[str] = None
    documents_to_bring: Optional[List[str]] = None
    medication_questions: Optional[List[str]] = None
    travel_notes: Optional[str] = None
    status: str = "scheduled"
    booking_status: Literal["not_booked", "booking_requested", "confirmed", "cancelled", "rescheduled"] = "not_booked"
    booking_confirmation_method: Optional[Literal["phone", "provider_portal", "provider_email", "in_person", "other"]] = None
    booking_confirmation_note: Optional[str] = None
    booking_confirmed_at: Optional[datetime] = None
    booking_confirmed_by_caregiver_id: Optional[str] = None
    booking_contact: Optional[str] = Field(default=None, max_length=1000)
    booking_instructions: Optional[str] = Field(default=None, max_length=5000)
    time_provenance: Optional[str] = None
    location_provenance: Optional[str] = None
    evidence_ids: Optional[List[str]] = None
    created_by_caregiver_id: str


class AppointmentCreate(AppointmentBase):
    scheduled_at_local: Optional[datetime] = None
    idempotency_key: Optional[str] = Field(default=None, min_length=16, max_length=128)

    @model_validator(mode="after")
    def prevent_client_created_booking_confirmation(self):
        if self.booking_status != "not_booked" or any((
            self.booking_confirmation_method,
            self.booking_confirmation_note,
            self.booking_confirmed_at,
            self.booking_confirmed_by_caregiver_id,
        )):
            raise ValueError("New appointments start as not_booked; record provider confirmation through the booking-status workflow.")
        return self

    @model_validator(mode="after")
    def validate_appointment_time_contract(self):
        # An exact appointment instant must carry an explicit UTC offset.
        # A missing date remains valid and is represented by the API as date_unknown.
        if self.scheduled_at_local is not None and (
            self.scheduled_at_local.tzinfo is not None
            and self.scheduled_at_local.utcoffset() is not None
        ):
            raise ValueError("scheduled_at_local must be a local wall time without a UTC offset")
        if self.scheduled_at_local is not None and (
            self.scheduled_at is not None or self.scheduled_date is not None
        ):
            raise ValueError("provide either scheduled_at_local, scheduled_at, or scheduled_date")
        if self.scheduled_at is not None and self.scheduled_date is not None:
            raise ValueError("an appointment cannot carry both an exact instant and a date-only value")
        if self.scheduled_at_local is not None:
            if not self.scheduled_at_timezone:
                raise ValueError("scheduled_at_timezone is required with scheduled_at_local")
            if self.status == "date_unknown":
                raise ValueError("date_unknown appointments cannot carry scheduled_at_local")
            if self.time_precision not in {"unknown", "exact"}:
                raise ValueError("a local appointment wall time requires time_precision=exact")
            self.time_precision = "exact"
        elif self.scheduled_at is not None:
            if self.scheduled_at.tzinfo is None or self.scheduled_at.utcoffset() is None:
                raise ValueError("scheduled_at must include an explicit timezone offset")
            if not self.scheduled_at_timezone:
                raise ValueError("scheduled_at_timezone must be an explicit IANA region for an exact appointment time")
            if self.status == "date_unknown":
                raise ValueError("date_unknown appointments cannot carry scheduled_at")
            if self.time_precision not in {"unknown", "exact"}:
                raise ValueError("an exact appointment instant requires time_precision=exact")
            self.time_precision = "exact"
        elif self.scheduled_date is not None:
            if self.status == "date_unknown":
                raise ValueError("date_unknown appointments cannot carry scheduled_date")
            if self.time_precision not in {"unknown", "date_only"}:
                raise ValueError("a date-only appointment requires time_precision=date_only")
            self.time_precision = "date_only"
        else:
            if self.time_precision != "unknown":
                raise ValueError("exact/date_only precision requires a corresponding date or datetime")
            self.time_precision = "unknown"
        if self.scheduled_at_timezone:
            if "/" not in self.scheduled_at_timezone and self.scheduled_at_timezone not in {"UTC", "Etc/UTC", "Etc/GMT"}:
                raise ValueError("scheduled_at_timezone must be an IANA region identifier, not an abbreviation")
            try:
                ZoneInfo(self.scheduled_at_timezone)
            except (ZoneInfoNotFoundError, ValueError):
                raise ValueError("scheduled_at_timezone must be a valid IANA timezone") from None
        return self


class AppointmentLifecycleUpdate(BaseModel):
    # Required by mutation handlers; prevents last-write-wins from stale clients.
    expected_revision: Optional[int] = Field(default=None, ge=1)
    change_reason: Optional[str] = Field(default=None, min_length=3, max_length=2000)
    scheduled_at_timezone: Optional[str] = Field(default=None, max_length=80)
    scheduled_at_local: Optional[datetime] = None
    status: Optional[Literal[
        "scheduled", "upcoming", "today", "completed", "cancelled",
        "rescheduled", "date_unknown", "resolved", "historical", "overdue",
    ]] = None
    scheduled_at: Optional[datetime] = None
    scheduled_date: Optional[date] = None

    @field_validator("scheduled_at")
    @classmethod
    def require_explicit_schedule_offset(cls, value):
        if value is not None and (value.tzinfo is None or value.utcoffset() is None):
            raise ValueError("scheduled_at must include an explicit timezone offset")
        return value

    @field_validator("scheduled_at_local")
    @classmethod
    def require_naive_local_schedule(cls, value):
        if value is not None and (value.tzinfo is not None and value.utcoffset() is not None):
            raise ValueError("scheduled_at_local must be a local wall time without an offset; pair it with scheduled_at_timezone")
        return value

    @field_validator("scheduled_at_timezone")
    @classmethod
    def require_iana_schedule_timezone(cls, value):
        if value is None:
            return value
        if "/" not in value and value not in {"UTC", "Etc/UTC", "Etc/GMT"}:
            raise ValueError("scheduled_at_timezone must be an IANA region identifier")
        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError):
            raise ValueError("scheduled_at_timezone must be a valid IANA timezone") from None
        return value


class AppointmentBookingStatusUpdate(BaseModel):
    expected_revision: int = Field(ge=1)
    status: Literal["not_booked", "booking_requested", "confirmed", "cancelled", "rescheduled"]
    change_reason: str = Field(min_length=3, max_length=2000)
    confirmation_method: Optional[Literal["phone", "provider_portal", "provider_email", "in_person", "other"]] = None
    confirmation_note: Optional[str] = Field(default=None, min_length=5, max_length=2000)
    scheduled_at: Optional[datetime] = None
    scheduled_at_local: Optional[datetime] = None
    scheduled_date: Optional[date] = None
    scheduled_at_timezone: Optional[str] = Field(default=None, max_length=80)

    @model_validator(mode="after")
    def validate_booking_update(self):
        if self.scheduled_at is not None and (self.scheduled_at.tzinfo is None or self.scheduled_at.utcoffset() is None):
            raise ValueError("scheduled_at must include an explicit timezone offset")
        if self.scheduled_at_local is not None and (
            self.scheduled_at_local.tzinfo is not None and self.scheduled_at_local.utcoffset() is not None
        ):
            raise ValueError("scheduled_at_local must be a local wall time without a UTC offset")
        supplied_times = sum(value is not None for value in (self.scheduled_at, self.scheduled_at_local, self.scheduled_date))
        if supplied_times > 1:
            raise ValueError("provide only one of scheduled_at, scheduled_at_local, or scheduled_date")
        if (self.scheduled_at is not None or self.scheduled_at_local is not None) and not self.scheduled_at_timezone:
            raise ValueError("scheduled_at_timezone is required for an exact appointment time")
        if self.scheduled_at_timezone:
            if "/" not in self.scheduled_at_timezone and self.scheduled_at_timezone not in {"UTC", "Etc/UTC", "Etc/GMT"}:
                raise ValueError("scheduled_at_timezone must be an IANA region identifier")
            try:
                ZoneInfo(self.scheduled_at_timezone)
            except (ZoneInfoNotFoundError, ValueError):
                raise ValueError("scheduled_at_timezone must be a valid IANA timezone") from None
        if self.status == "confirmed":
            if not self.confirmation_method or not self.confirmation_note:
                raise ValueError("Provider confirmation method and caregiver confirmation note are required.")
        elif self.confirmation_method is not None or self.confirmation_note is not None:
            raise ValueError("Confirmation details may only be supplied when recording confirmed status.")
        if self.status == "rescheduled" and supplied_times == 0:
            raise ValueError("A rescheduled appointment requires its new date or time.")
        if self.status not in {"confirmed", "rescheduled"} and supplied_times > 0:
            raise ValueError("New appointment timing may only be supplied when confirming or rescheduling.")
        return self




class Appointment(AppointmentBase):
    id: str
    created_at: datetime
    dependency_review_status: Optional[str] = None
    updated_at: Optional[datetime] = None
    completed_at: Optional[datetime] = None
    resolved_at: Optional[datetime] = None
    revision: int = 1

    class Config:
        from_attributes = True


class CareTransitionBase(BaseModel):
    person_id: str
    from_location: Optional[str] = None
    to_location: str
    transition_type: str
    triggered_by_event_id: Optional[str] = None
    occurred_at: datetime
    time_provenance: Optional[str] = None
    location_provenance: Optional[str] = None
    evidence_ids: Optional[List[str]] = None
    notes: Optional[str] = None
    created_by_caregiver_id: Optional[str] = None


class CareTransitionCreate(CareTransitionBase):
    pass


class CareTransition(CareTransitionBase):
    id: str
    created_at: datetime

    class Config:
        from_attributes = True


class LocationBase(BaseModel):
    person_id: str
    name: str
    location_type: str
    address: Optional[str] = None
    city: Optional[str] = None
    state: Optional[str] = None
    country: str = "US"
    timezone: Optional[str] = None
    is_primary: bool = False
    healthcare_org: Optional[str] = None
    provider: Optional[str] = None
    preferred_pharmacy: Optional[str] = None
    laboratory: Optional[str] = None
    specialists: Optional[List[str]] = None
    nearby_hospitals: Optional[List[str]] = None
    location_provenance: Optional[str] = None
    extra_metadata: Optional[List[Any]] = None


class LocationCreate(LocationBase):
    pass


class Location(LocationBase):
    id: str
    created_at: datetime
    updated_at: Optional[datetime] = None

    class Config:
        from_attributes = True


class DailyIntelligenceBase(BaseModel):
    person_id: str
    intelligence_date: datetime
    overdue_items: Optional[List[Dict[str, Any]]] = None
    upcoming_items: Optional[List[Dict[str, Any]]] = None
    active_windows: Optional[List[Dict[str, Any]]] = None
    expired_windows: Optional[List[Dict[str, Any]]] = None
    daily_summary: Optional[str] = None
    source_event_ids: Optional[List[str]] = None
    source_appointment_ids: Optional[List[str]] = None
    source_care_window_ids: Optional[List[str]] = None
    dependency_reassessment_status: Optional[str] = None


class DailyIntelligenceCreate(DailyIntelligenceBase):
    pass


class DailyIntelligence(DailyIntelligenceBase):
    id: str
    generated_at: datetime

    class Config:
        from_attributes = True


class TimezoneContextBase(BaseModel):
    person_id: str
    caregiver_id: Optional[str] = None
    timezone_id: str
    is_primary: bool = False


class TimezoneContextCreate(TimezoneContextBase):
    pass


class TimezoneContext(TimezoneContextBase):
    id: str
    created_at: datetime

    class Config:
        from_attributes = True


class TemporalRelationshipBase(BaseModel):
    person_id: str
    event_a_id: Optional[str] = None
    event_b_id: Optional[str] = None
    relationship_type: str
    time_difference_seconds: Optional[str] = None
    confidence: Optional[str] = None


class TemporalRelationshipCreate(TemporalRelationshipBase):
    pass


class TemporalRelationship(TemporalRelationshipBase):
    id: str
    created_at: datetime

    class Config:
        from_attributes = True


class NaturalLanguageTimeParse(BaseModel):
    original_text: str
    parsed_datetime: Optional[datetime] = None
    timezone: Optional[str] = None
    timezone_id: Optional[str] = None
    confidence: Optional[float] = Field(default=None, ge=0.0, le=1.0)
    interpretation: str
    is_ambiguous: bool = False
    provenance: Optional[str] = None
