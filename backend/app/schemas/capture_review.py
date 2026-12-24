from typing import Literal, Optional

from pydantic import BaseModel, Field, model_validator


class CaptureCandidateReview(BaseModel):
    candidate_index: int = Field(ge=0)
    decision: Literal["accept", "correct", "reject"]
    understanding_confirmed: bool = False
    corrected_subject: Optional[str] = Field(default=None, max_length=160)
    corrected_observation: Optional[str] = Field(default=None, max_length=500)
    expected_source_quote: str = Field(max_length=20000)
    expected_subject: str = Field(max_length=160)
    expected_observation: str = Field(max_length=500)
    expected_corrected_subject: str = Field(default="", max_length=160)
    expected_corrected_observation: str = Field(default="", max_length=500)

    @model_validator(mode="after")
    def require_correction_text(self):
        if self.decision == "correct":
            if not ((self.corrected_subject or "").strip() or (self.corrected_observation or "").strip()):
                raise ValueError("A correction must include a subject or observation.")
        return self


class CaptureSourceAttributionReview(BaseModel):
    """Caregiver-confirmed metadata derived from the immutable original capture."""
    expected_source_text_sha256: str = Field(min_length=64, max_length=64)
    confirm_reporter: bool = False
    reported_by_label: Optional[str] = Field(default=None, max_length=120)
    confirm_event_date: bool = False
    event_date: Optional[str] = Field(default=None, max_length=10)

    @model_validator(mode="after")
    def require_confirmed_value(self):
        if not self.confirm_reporter and not self.confirm_event_date:
            raise ValueError("Confirm at least one source detail before saving.")
        if self.confirm_event_date and not self.event_date:
            raise ValueError("Choose the date before confirming when it happened.")
        if self.event_date:
            try:
                from datetime import date
                date.fromisoformat(self.event_date)
            except ValueError as exc:
                raise ValueError("Choose a valid calendar date.") from exc
        return self


class DailyCaptureDuplicateCheck(BaseModel):
    notes: str = Field(min_length=1, max_length=12000)
