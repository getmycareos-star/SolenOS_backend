from datetime import datetime, timezone
from typing import Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator


class CareReminderCreate(BaseModel):
    person_id: str
    title: str = Field(min_length=1, max_length=180)
    note: Optional[str] = Field(default=None, max_length=2000)
    due_at: datetime
    assigned_to_caregiver_id: Optional[str] = None


class CareReminderAssign(BaseModel):
    assigned_to_caregiver_id: str = Field(min_length=1, max_length=160)
    expected_version: int = Field(ge=1)
    idempotency_key: Optional[str] = Field(default=None, min_length=1, max_length=160)


class CareReminderComplete(BaseModel):
    completion_note: Optional[str] = Field(default=None, max_length=2000)
    expected_version: Optional[int] = Field(default=None, ge=1)
    idempotency_key: Optional[str] = Field(default=None, min_length=1, max_length=160)


class CareReminderCancel(BaseModel):
    expected_version: Optional[int] = Field(default=None, ge=1)
    idempotency_key: Optional[str] = Field(default=None, min_length=1, max_length=160)
    reason: Optional[str] = Field(default=None, max_length=2000)


class CareReminderSnooze(BaseModel):
    snooze_until: datetime
    idempotency_key: Optional[str] = Field(default=None, min_length=1, max_length=160)


class CareReminderAssignmentEvent(BaseModel):
    actor_caregiver_id: str
    previous_assignee_caregiver_id: Optional[str] = None
    assigned_to_caregiver_id: str
    occurred_at: datetime


class CareReminderLifecycleEvent(BaseModel):
    action: str
    actor_caregiver_id: str
    occurred_at: datetime
    details: dict = Field(default_factory=dict)


class CareReminderRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    person_id: str
    action_id: Optional[str] = None
    created_by_caregiver_id: str
    assigned_to_caregiver_id: Optional[str] = None
    version: int = 1
    assignment_history: list[CareReminderAssignmentEvent] = Field(default_factory=list)
    lifecycle_history: list[CareReminderLifecycleEvent] = Field(default_factory=list)
    title: str
    note: Optional[str] = None
    due_at: datetime
    status: Literal["open", "completed", "cancelled"]
    snoozed_at: Optional[datetime] = None
    snoozed_by_caregiver_id: Optional[str] = None
    snooze_count: int = 0
    completed_at: Optional[datetime] = None
    completed_by_caregiver_id: Optional[str] = None
    completion_note: Optional[str] = None
    cancelled_at: Optional[datetime] = None
    cancelled_by_caregiver_id: Optional[str] = None
    created_at: datetime
    updated_at: Optional[datetime] = None
    delivery_mode: Literal["in_app_notification_feed"] = "in_app_notification_feed"
    notification_delivery_status: Literal["not_created", "in_app_notification_created"] = "not_created"
    pending_assignment_transfer_id: Optional[str] = None

    @field_validator("due_at", "snoozed_at", "completed_at", "cancelled_at", "created_at", "updated_at", mode="before")
    @classmethod
    def normalize_sqlite_timestamps(cls, value):
        if isinstance(value, datetime) and value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value
