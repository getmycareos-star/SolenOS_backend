from datetime import datetime, timezone
from typing import Literal, List, Optional
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


CoverageStatus = Literal["covered", "partial", "uncovered", "unknown"]


class ObservationCoverageCreate(BaseModel):
    person_id: str = Field(min_length=1, max_length=128)
    subject_type: str = Field(min_length=1, max_length=120)
    subject_id: Optional[str] = Field(default=None, min_length=1, max_length=128)
    supersedes_coverage_id: Optional[str] = Field(default=None, min_length=1, max_length=128)
    window_start: datetime
    window_end: datetime
    coverage_status: CoverageStatus
    source_evidence_ids: List[str] = Field(default_factory=list, max_length=100)
    rationale: str = Field(min_length=3, max_length=2000)

    @field_validator("source_evidence_ids")
    @classmethod
    def validate_source_evidence_ids(cls, values):
        normalized = [str(value).strip() for value in values]
        if any(not value for value in normalized):
            raise ValueError("source_evidence_ids cannot contain blank identifiers")
        if len(normalized) != len(set(normalized)):
            raise ValueError("source_evidence_ids must be unique")
        return normalized

    @model_validator(mode="after")
    def validate_window(self):
        if not self.subject_type.strip():
            raise ValueError("subject_type must not be blank")
        if self.subject_id is not None and not self.subject_id.strip():
            raise ValueError("subject_id must be omitted or contain a real care-subject identifier")
        if self.supersedes_coverage_id is not None and not self.supersedes_coverage_id.strip():
            raise ValueError("supersedes_coverage_id must be omitted or contain a real record identifier")
        if not self.rationale.strip():
            raise ValueError("rationale must not be blank")
        for name, value in (("window_start", self.window_start), ("window_end", self.window_end)):
            if value.tzinfo is None or value.utcoffset() is None:
                raise ValueError(f"{name} must include an explicit timezone offset")
        if self.window_end <= self.window_start:
            raise ValueError("window_end must be later than window_start")
        return self


class ObservationCoverageRecord(BaseModel):
    # Request validation requires explicit timezone offsets. Read models accept
    # database-normalized timestamps; SQLite strips timezone metadata from
    # timezone-aware columns, so normalize those values without rerunning the
    # request-only validator.
    id: str
    person_id: str
    subject_type: str
    subject_id: Optional[str] = None
    supersedes_coverage_id: Optional[str] = None
    window_start: datetime
    window_end: datetime
    coverage_status: CoverageStatus
    source_evidence_ids: List[str]
    rationale: str
    recorded_by_caregiver_id: str
    created_at: datetime

    @field_validator("window_start", "window_end", "created_at", mode="before")
    @classmethod
    def normalize_sqlite_naive_datetimes(cls, value):
        if isinstance(value, datetime) and (value.tzinfo is None or value.utcoffset() is None):
            return value.replace(tzinfo=timezone.utc)
        return value

    model_config = ConfigDict(from_attributes=True)


class CoverageAssessment(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    person_id: str
    subject_type: str
    subject_id: Optional[str] = None
    window_start: datetime
    window_end: datetime
    coverage_status: CoverageStatus
    covered_seconds: int
    window_seconds: int
    coverage_fraction: Optional[float]
    records: List[ObservationCoverageRecord]
    history_records: List[ObservationCoverageRecord] = Field(default_factory=list)
    limitations: List[str]
