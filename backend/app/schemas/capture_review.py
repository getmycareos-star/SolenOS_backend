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
