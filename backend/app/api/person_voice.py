"""Person's Voice correction workflow.

A correction supersedes the prior assertion and creates its replacement in one
transaction. The original report remains in the append-only revision history.
"""
from __future__ import annotations

import hashlib
import logging
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.encoders import jsonable_encoder
from pydantic import BaseModel, Field, model_validator
from sqlalchemy import inspect
from sqlalchemy.orm import Session

from app.api.care_delta import _scoped_identity
from app.core.database import get_db
from app.models.care_continuity import CareAssertion, CareContinuityExecutionReceipt
from app.schemas.care_continuity import CareAssertionCreate
from app.services.caregiver_permissions import require_caregiver_permission
from app.services.care_continuity import create_assertion, _append_assertion_revision
from app.services.cuaf import record_caregiver_authored_operation
from app.services.care_continuity_execution import execute_care_continuity_reconciliation, _execution_fingerprint

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/care-continuity/person-voice", tags=["person-voice"])

VoiceCategory = Literal[
    "identity_individuality",
    "personal_preferences",
    "expressed_wishes",
    "communication",
    "decision_participation",
    "comfort_distress",
    "daily_routines",
    "personal_priorities",
]
VoiceSource = Literal[
    "direct_expression",
    "historical_person_statement",
    "caregiver_observation",
    "caregiver_interpretation",
    "third_party_report",
    "professional_documented_assessment",
    "ai_interpretation",
]
VoiceCommunicationMethod = Literal[
    "spoken",
    "written",
    "gesture_or_sign",
    "communication_aid",
    "supported_communication",
    "familiar_person_assistance",
    "observable_expression",
    "other",
    "not_recorded",
]
VoiceCommunicationCertainty = Literal["clear", "uncertain", "not_assessed"]


class PersonVoiceDecisionRecord(BaseModel):
    decision_under_consideration: str = Field(min_length=3, max_length=1000)
    decision_context: str | None = Field(default=None, max_length=2000)
    source_kind: VoiceSource
    contributor_label: str | None = Field(default=None, max_length=160)
    participation: Literal[
        "expressed_choice", "asked_questions", "shared_preference",
        "declined", "no_response", "not_involved", "unable_to_determine",
    ]
    person_expression: str | None = Field(default=None, max_length=2000)
    communication_method: VoiceCommunicationMethod | None = None
    communication_certainty: VoiceCommunicationCertainty | None = None
    support_provided: str | None = Field(default=None, max_length=1000)
    outcome: Literal["considering", "decided", "deferred", "not_recorded"]
    relationship_to_wishes: Literal[
        "consistent", "partly_consistent", "not_consistent", "not_assessed", "unknown",
    ] = "not_assessed"
    rationale: str | None = Field(default=None, max_length=2000)
    unresolved_questions: str | None = Field(default=None, max_length=2000)
    event_time_text: str | None = Field(default=None, max_length=80)
    request_key: str | None = Field(default=None, min_length=8, max_length=128)

    @model_validator(mode="after")
    def validate_participation_evidence(self):
        if len(self.decision_under_consideration.strip()) < 3:
            raise ValueError("Describe the care decision in at least three non-space characters.")
        if self.request_key is not None and not self.request_key.strip():
            raise ValueError("request_key cannot contain only whitespace.")
        expression = (self.person_expression or "").strip()
        if expression and self.source_kind not in {"direct_expression", "historical_person_statement"}:
            raise ValueError("A person's own words must be attributed as a direct or historical person statement.")
        if self.source_kind == "historical_person_statement" and (
            not expression or not (self.event_time_text or "").strip()
        ):
            raise ValueError("A historical person statement requires the person's words and their original time context.")
        if self.source_kind == "ai_interpretation" and (
            expression
            or self.communication_method not in (None, "not_recorded")
            or (self.support_provided or "").strip()
            or self.participation != "unable_to_determine"
            or self.outcome != "not_recorded"
            or self.relationship_to_wishes not in {"not_assessed", "unknown"}
        ):
            raise ValueError("AI interpretation cannot be recorded as the person's expression, participation, decision or wishes.")
        if self.participation in {"no_response", "not_involved", "unable_to_determine"} and expression:
            raise ValueError("Do not record quoted or attributed words when no expression was established.")
        if self.source_kind == "direct_expression" and not expression and self.participation in {
            "expressed_choice", "asked_questions", "shared_preference", "declined",
        }:
            raise ValueError("Record what the person communicated, or choose an observation/report source.")
        if self.source_kind not in {"direct_expression", "historical_person_statement"} and (
            self.communication_method not in (None, "not_recorded")
            or self.communication_certainty is not None
            or (self.support_provided or "").strip()
        ):
            raise ValueError("Communication method, certainty and support details require a direct or historically documented person expression.")
        if self.communication_method in {"gesture_or_sign", "observable_expression"} and self.communication_certainty is None:
            raise ValueError("Record whether the meaning of a gesture or observable expression is clear, uncertain or not assessed.")
        if self.communication_method == "familiar_person_assistance" and not (self.support_provided or "").strip():
            raise ValueError("Describe how the familiar person supported communication.")
        if self.participation == "no_response" and self.outcome == "decided" and self.relationship_to_wishes == "consistent":
            raise ValueError("A decision outcome cannot be described as reflecting the person's wishes when no response was recorded.")
        return self


class PersonVoiceCorrection(BaseModel):
    asserted_value: str = Field(min_length=1, max_length=4000)
    understanding_confirmed: bool = False
    category: VoiceCategory
    source_kind: VoiceSource
    contributor_label: str | None = Field(default=None, max_length=160)
    communication_method: VoiceCommunicationMethod | None = None
    communication_certainty: VoiceCommunicationCertainty | None = None
    support_used: str | None = Field(default=None, max_length=500)
    event_time_text: str | None = Field(default=None, max_length=80)
    review_after_days: int | None = Field(default=None, ge=1, le=3650)
    correction_reason: str = Field(min_length=8, max_length=1000)
    expected_assertion_status: Literal[
        "reported", "review_required", "accepted", "caregiver_reviewed"
    ]
    expected_asserted_value: str = Field(min_length=1, max_length=4000)
    decision_under_consideration: str | None = Field(default=None, max_length=1000)
    decision_context: str | None = Field(default=None, max_length=2000)
    participation: Literal[
        "expressed_choice", "asked_questions", "shared_preference",
        "declined", "no_response", "not_involved", "unable_to_determine",
    ] | None = None
    person_expression: str | None = Field(default=None, max_length=2000)
    outcome: Literal["considering", "decided", "deferred", "not_recorded"] | None = None
    relationship_to_wishes: Literal[
        "consistent", "partly_consistent", "not_consistent", "not_assessed", "unknown",
    ] | None = None
    rationale: str | None = Field(default=None, max_length=2000)
    unresolved_questions: str | None = Field(default=None, max_length=2000)

    @model_validator(mode="after")
    def validate_decision_correction(self):
        if self.source_kind == "historical_person_statement" and not (self.event_time_text or "").strip():
            raise ValueError("A historical person statement needs its original time context.")
        if self.source_kind not in {"direct_expression", "historical_person_statement"} and (
            self.communication_method not in (None, "not_recorded")
            or self.communication_certainty is not None
            or (self.support_used or "").strip()
        ):
            raise ValueError("Communication method, certainty and support details require a direct or historical person expression.")
        if self.communication_method in {"gesture_or_sign", "observable_expression"} and self.communication_certainty is None:
            raise ValueError("Record whether the meaning of a gesture or observable expression is clear, uncertain or not assessed.")
        if self.communication_method == "familiar_person_assistance" and not (self.support_used or "").strip():
            raise ValueError("Describe how the familiar person supported communication.")
        if self.source_kind == "ai_interpretation" and (
            self.person_expression
            or self.communication_method not in (None, "not_recorded")
            or self.communication_certainty is not None
            or (self.support_used or "").strip()
        ):
            raise ValueError("AI interpretation cannot be attributed as the person's expression or communication method.")
        decision_fields = (
            self.decision_under_consideration, self.participation, self.outcome,
            self.person_expression, self.decision_context, self.relationship_to_wishes,
            self.rationale, self.unresolved_questions,
        )
        if self.category == "decision_participation":
            if not self.decision_under_consideration or not self.participation or not self.outcome:
                raise ValueError("Correcting a decision participation entry requires its decision, participation and outcome details.")
            if self.person_expression and self.source_kind not in {"direct_expression", "historical_person_statement"}:
                raise ValueError("A person's own words must be attributed as a direct or historical person statement.")
            if self.source_kind == "historical_person_statement" and (
                not (self.person_expression or "").strip() or not (self.event_time_text or "").strip()
            ):
                raise ValueError("A historical person statement requires the person's words and their original time context.")
            if self.source_kind == "ai_interpretation" and (
                self.person_expression
                or self.communication_method not in (None, "not_recorded")
                or (self.support_used or "").strip()
                or self.participation != "unable_to_determine"
                or self.outcome != "not_recorded"
                or self.relationship_to_wishes not in {"not_assessed", "unknown"}
            ):
                raise ValueError("AI interpretation cannot be recorded as the person's expression, participation, decision or wishes.")
            if self.participation in {"no_response", "not_involved", "unable_to_determine"} and self.person_expression:
                raise ValueError("Do not record attributed words when no expression was established.")
            if self.source_kind == "direct_expression" and not self.person_expression and self.participation in {
                "expressed_choice", "asked_questions", "shared_preference", "declined",
            }:
                raise ValueError("Record what the person communicated, or choose an observation/report source.")
            if self.participation == "no_response" and self.outcome == "decided" and self.relationship_to_wishes == "consistent":
                raise ValueError("A decision cannot be described as reflecting the person's wishes when no response was recorded.")
        elif any(value is not None for value in decision_fields):
            raise ValueError("Decision participation details can only be attached to a decision participation entry.")
        return self


def _voice_context(assertion: CareAssertion) -> dict:
    value = assertion.source_context
    return value if isinstance(value, dict) else {}


def _serialize(assertion: CareAssertion) -> dict:
    return jsonable_encoder({
        "id": assertion.id,
        "person_id": assertion.person_id,
        "subject_type": assertion.subject_type,
        "subject_id": assertion.subject_id,
        "field": assertion.field,
        "assertion_kind": assertion.assertion_kind,
        "asserted_value": assertion.asserted_value,
        "source_label": assertion.source_label,
        "source_text": assertion.source_text,
        "source_context": assertion.source_context or {},
        "event_time_text": assertion.event_time_text,
        "assertion_status": assertion.assertion_status,
        "epistemic_state": assertion.epistemic_state,
        "created_by_caregiver_id": assertion.created_by_caregiver_id,
        "updated_by_caregiver_id": assertion.updated_by_caregiver_id,
        "recorded_at": assertion.recorded_at,
    })


def _same_correction(existing: CareAssertion, payload: PersonVoiceCorrection, prior_id: str) -> bool:
    context = _voice_context(existing)
    if existing.assertion_status not in {"reported", "review_required", "accepted", "caregiver_reviewed"}:
        return False
    return (
        str(context.get("supersedes_assertion_id") or "") == prior_id
        and str(existing.asserted_value or "") == payload.asserted_value.strip()
        and str(context.get("category") or "") == payload.category
        and str(context.get("source_kind") or "") == payload.source_kind
        and str(context.get("contributor_label") or "") == str(payload.contributor_label or "").strip()
        and str(context.get("communication_method") or "") == str(
            payload.communication_method
            if payload.communication_method not in (None, "not_recorded")
            else ""
        )
        and str(context.get("communication_certainty") or "") == str(payload.communication_certainty or "")
        and str(context.get("support_used") or "") == str(payload.support_used or "").strip()
        and str(existing.event_time_text or "") == str(payload.event_time_text or "")
        and int(context.get("review_after_days") or existing.review_after_days or 0)
        == int(payload.review_after_days if payload.review_after_days is not None else existing.review_after_days or 0)
        and str(context.get("correction_reason") or "") == payload.correction_reason.strip()
        and (
            payload.category != "decision_participation"
            or (
                context.get("record_kind") == "care_decision_participation"
                and str(context.get("decision_under_consideration") or "") == str(payload.decision_under_consideration or "").strip()
                and str(context.get("decision_context") or "") == str(payload.decision_context or "").strip()
                and str(context.get("participation") or "") == str(payload.participation or "")
                and str(context.get("person_expression") or "") == str(payload.person_expression or "").strip()
                and str(context.get("support_provided") or "") == str(payload.support_used or "").strip()
                and str(context.get("outcome") or "") == str(payload.outcome or "")
                and str(context.get("relationship_to_wishes") or "not_assessed") == str(payload.relationship_to_wishes or "not_assessed")
                and str(context.get("rationale") or "") == str(payload.rationale or "").strip()
                and str(context.get("unresolved_questions") or "") == str(payload.unresolved_questions or "").strip()
            )
        )
    )


@router.post("/decisions", status_code=201)
def create_person_voice_decision_record(
    payload: PersonVoiceDecisionRecord,
    request: Request,
    db: Session = Depends(get_db),
):
    """Persist the person's participation in a care decision as an attributed LCR assertion."""
    person_id, caregiver_id = _scoped_identity(request, db)
    require_caregiver_permission(db, person_id, caregiver_id, "correct_records")
    if payload.source_kind == "ai_interpretation":
        raise HTTPException(
            status_code=409,
            detail="AI interpretations cannot be written directly to the Care Record. They must be presented as a proposal for caregiver understanding and approval.",
        )
    workflow = "person_voice_decision"
    request_fingerprint = _execution_fingerprint({
        "person_id": str(person_id),
        "caregiver_id": str(caregiver_id),
        "decision_record": payload.model_dump(exclude={"request_key"}),
    })
    execution_idempotency_key = (
        f"{caregiver_id}:{payload.request_key.strip()}"
        if payload.request_key else None
    )
    idempotency_fingerprint = (
        _execution_fingerprint({
            "person_id": str(person_id),
            "workflow": workflow,
            "caller_idempotency_key": execution_idempotency_key,
        })
        if execution_idempotency_key else None
    )
    try:
        if idempotency_fingerprint:
            receipt = db.query(CareContinuityExecutionReceipt).filter(
                CareContinuityExecutionReceipt.person_id == str(person_id),
                CareContinuityExecutionReceipt.workflow == workflow,
                CareContinuityExecutionReceipt.idempotency_key == idempotency_fingerprint,
            ).one_or_none()
            if receipt is not None:
                source_refs = receipt.source_refs if isinstance(receipt.source_refs, dict) else {}
                prior_assertion_id = str(source_refs.get("source_assertion_id") or "")
                prior_assertion = db.query(CareAssertion).filter(
                    CareAssertion.id == prior_assertion_id,
                    CareAssertion.person_id == str(person_id),
                    CareAssertion.created_by_caregiver_id == str(caregiver_id),
                    CareAssertion.field == "persons_voice.decision_participation",
                ).one_or_none()
                if prior_assertion is None:
                    raise HTTPException(
                        status_code=503,
                        detail="The earlier decision record exists in the execution history but its care record cannot be retrieved.",
                    )
                prior_context = prior_assertion.source_context if isinstance(prior_assertion.source_context, dict) else {}
                if prior_context.get("decision_request_fingerprint") != request_fingerprint:
                    raise HTTPException(
                        status_code=409,
                        detail="This request key was already used for a different Person's Voice decision record.",
                    )
                execution = execute_care_continuity_reconciliation(
                    db,
                    person_id,
                    workflow=workflow,
                    source_caregiver_id=caregiver_id,
                    source_assertion_id=prior_assertion_id,
                    idempotency_key=execution_idempotency_key,
                )
                return {
                    "assertion": _serialize(prior_assertion),
                    "care_continuity_execution": execution,
                    "idempotent_replay": True,
                    "interpretation_limit": (
                        "This is an attributed record of participation, not proof of consent, "
                        "agreement, decision-making capacity, or that the outcome reflects the person's wishes."
                    ),
                }
        decision_summary = (
            f"Decision considered: {payload.decision_under_consideration.strip()}\n"
            f"Participation recorded: {payload.participation.replace('_', ' ')}\n"
            f"Outcome: {payload.outcome.replace('_', ' ')}"
        )
        source_context = {
            "kind": "persons_voice",
            "category": "decision_participation",
            "record_kind": "care_decision_participation",
            "source_kind": payload.source_kind,
            "contributor_label": (payload.contributor_label or "").strip() or None,
            "decision_under_consideration": payload.decision_under_consideration.strip(),
            "decision_context": (payload.decision_context or "").strip() or None,
            "participation": payload.participation,
            "person_expression": (payload.person_expression or "").strip() or None,
            "communication_method": (
                payload.communication_method
                if payload.source_kind in {"direct_expression", "historical_person_statement"} and payload.communication_method != "not_recorded"
                else None
            ),
            "communication_certainty": (
                payload.communication_certainty
                if payload.source_kind in {"direct_expression", "historical_person_statement"}
                else None
            ),
            "support_provided": (
                (payload.support_provided or "").strip() or None
                if payload.source_kind in {"direct_expression", "historical_person_statement"} else None
            ),
            "outcome": payload.outcome,
            "relationship_to_wishes": payload.relationship_to_wishes,
            "rationale": (payload.rationale or "").strip() or None,
            "unresolved_questions": (payload.unresolved_questions or "").strip() or None,
            "decision_record_version": "person-voice-decision.v1",
            "decision_request_fingerprint": request_fingerprint if payload.request_key else None,
            "assent_inferred": False,
        }
        source_text = "\n".join(
            value for value in (
                decision_summary,
                f"Context: {payload.decision_context.strip()}" if payload.decision_context and payload.decision_context.strip() else "",
                f"Person's expression: {payload.person_expression.strip()}" if payload.person_expression and payload.person_expression.strip() else "",
                f"Support provided: {payload.support_provided.strip()}" if payload.support_provided and payload.support_provided.strip() else "",
                f"Rationale: {payload.rationale.strip()}" if payload.rationale and payload.rationale.strip() else "",
                f"Unresolved: {payload.unresolved_questions.strip()}" if payload.unresolved_questions and payload.unresolved_questions.strip() else "",
            ) if value
        )
        cuaf_person_voice_payload = {
            "subject_id": person_id,
            "subject_type": "person",
            "field": "persons_voice.decision_participation",
            "assertion_kind": "event",
            "asserted_value": decision_summary,
            "source_kind": payload.source_kind,
            "epistemic_state": (
                "inferred" if payload.source_kind == "ai_interpretation"
                else "uncertain"
                if payload.source_kind == "caregiver_interpretation"
                or payload.participation == "unable_to_determine"
                else "reported"
            ),
            "assertion_status": "review_required" if payload.source_kind == "ai_interpretation" else "reported",
            "decision_summary_sha256": hashlib.sha256(decision_summary.encode("utf-8")).hexdigest(),
            "source_text_sha256": hashlib.sha256(source_text.encode("utf-8")).hexdigest(),
            "participation": payload.participation,
            "outcome": payload.outcome,
            "relationship_to_wishes": payload.relationship_to_wishes,
            "request_fingerprint": request_fingerprint,
        }
        cuaf_person_voice_key = "person-voice:" + (execution_idempotency_key or request_fingerprint[:64])
        record_caregiver_authored_operation(
            db, person_id=person_id, caregiver_id=caregiver_id,
            channel="person_voice", intent="save_person_voice_decision",
            operation="lcr.assertion.create",
            source_text="Caregiver submitted a structured record of the person's decision participation.",
            payload=cuaf_person_voice_payload,
            idempotency_key=cuaf_person_voice_key,
            context_status="retrieved_partial", execute_now=False,
        )
        assertion = create_assertion(
            db,
            CareAssertionCreate(
                person_id=person_id,
                subject_type="person",
                subject_id=person_id,
                field="persons_voice.decision_participation",
                assertion_kind="event",
                epistemic_state=(
                    "inferred" if payload.source_kind == "ai_interpretation"
                    else "uncertain"
                    if payload.source_kind == "caregiver_interpretation"
                    or payload.participation == "unable_to_determine"
                    else "reported"
                ),
                asserted_value=decision_summary,
                source_label="Person's Voice — decision participation",
                source_text=source_text,
                event_time_text=payload.event_time_text,
                review_after_days=effective_review_after_days,
                created_by_caregiver_id=caregiver_id,
            ),
            commit=False,
            source_context=source_context,
            assertion_status=(
                "review_required" if payload.source_kind == "ai_interpretation"
                else "reported"
            ),
        )
        execution = execute_care_continuity_reconciliation(
            db,
            person_id,
            workflow="person_voice_decision",
            source_caregiver_id=caregiver_id,
            source_assertion_id=str(assertion.id),
            idempotency_key=execution_idempotency_key,
        )
        db.flush()
        persisted_assertion = db.query(CareAssertion.id).filter(
            CareAssertion.id == assertion.id,
            CareAssertion.person_id == person_id,
        ).first()
        if persisted_assertion is None:
            raise HTTPException(status_code=503, detail="The person's voice report could not be verified in the Care Record.")
        governed_person_voice = record_caregiver_authored_operation(
            db, person_id=person_id, caregiver_id=caregiver_id,
            channel="person_voice", intent="save_person_voice_decision",
            operation="lcr.assertion.create",
            source_text="Caregiver submitted a structured record of the person's decision participation.",
            payload=cuaf_person_voice_payload,
            idempotency_key=cuaf_person_voice_key,
            result={"assertion_id": assertion.id},
            context_status="retrieved_partial", execute_now=True,
        )
        if not governed_person_voice.get("execution") or governed_person_voice["execution"].status != "verified":
            raise HTTPException(status_code=503, detail="CUAF could not verify the person's voice report.")
        db.commit()
        db.refresh(assertion)
        return {
            "assertion": _serialize(assertion),
            "care_continuity_execution": execution,
            "idempotent_replay": False,
            "interpretation_limit": (
                "This is an attributed record of participation, not proof of consent, "
                "agreement, decision-making capacity, or that the outcome reflects the person's wishes."
            ),
        }
    except HTTPException:
        db.rollback()
        raise
    except Exception as exc:
        db.rollback()
        logger.exception("Person's Voice decision participation could not be saved")
        raise HTTPException(
            status_code=503,
            detail="The decision participation record could not be saved. No partial record was retained.",
        ) from exc


@router.post("/{assertion_id}/corrections", status_code=201)
def correct_person_voice_entry(
    assertion_id: str,
    payload: PersonVoiceCorrection,
    request: Request,
    db: Session = Depends(get_db),
):
    """Atomically supersede a Person's Voice assertion and persist its replacement."""
    person_id, caregiver_id = _scoped_identity(request, db)
    require_caregiver_permission(db, person_id, caregiver_id, "correct_records")
    if payload.understanding_confirmed is not True:
        raise HTTPException(status_code=409, detail="Review and confirm the corrected Person's Voice wording before replacing the existing entry.")
    if payload.source_kind == "ai_interpretation":
        raise HTTPException(status_code=409, detail="AI interpretations cannot be written directly to the Care Record.")
    if not payload.asserted_value.strip():
        raise HTTPException(status_code=422, detail="Enter the corrected wording before saving.")
    if len(payload.correction_reason.strip()) < 8:
        raise HTTPException(status_code=422, detail="Explain what needed correcting in at least eight characters.")

    try:
        if not inspect(db.connection()).has_table("care_assertion_revisions"):
            raise HTTPException(
                status_code=503,
                detail="Care-record history is unavailable; this entry was not changed.",
            )

        previous = (
            db.query(CareAssertion)
            .filter(
                CareAssertion.id == assertion_id,
                CareAssertion.person_id == person_id,
            )
            .with_for_update()
            .first()
        )
        if previous is None:
            raise HTTPException(status_code=404, detail="Person's Voice entry was not found.")

        previous_context = _voice_context(previous)
        if (
            previous.subject_type != "person"
            or str(previous.subject_id) != str(person_id)
            or previous_context.get("kind") != "persons_voice"
            or previous_context.get("category") != payload.category
            or previous.field != f"persons_voice.{payload.category}"
        ):
            raise HTTPException(status_code=422, detail="Only the matching Person's Voice entry can be corrected.")

        if previous.assertion_status == "superseded":
            replacements = (
                db.query(CareAssertion)
                .filter(
                    CareAssertion.person_id == person_id,
                    CareAssertion.subject_type == "person",
                    CareAssertion.subject_id == person_id,
                    CareAssertion.field == previous.field,
                )
                .order_by(CareAssertion.recorded_at.desc(), CareAssertion.id.desc())
                .limit(100)
                .all()
            )
            replay = next(
                (item for item in replacements if _same_correction(item, payload, assertion_id)),
                None,
            )
            if replay is not None:
                return {
                    "superseded_assertion": _serialize(previous),
                    "replacement_assertion": _serialize(replay),
                    "idempotent_replay": True,
                }
            raise HTTPException(
                status_code=409,
                detail="This entry has already been corrected. Refresh the Person's Voice history before making another change.",
            )

        if previous.assertion_status not in {
            "reported", "review_required", "accepted", "caregiver_reviewed"
        }:
            raise HTTPException(
                status_code=409,
                detail="This entry is no longer current and cannot be corrected.",
            )
        if previous.assertion_status != payload.expected_assertion_status:
            raise HTTPException(
                status_code=409,
                detail="This entry changed after it was displayed. Refresh it before correcting it.",
            )
        if str(previous.asserted_value or "") != payload.expected_asserted_value:
            raise HTTPException(
                status_code=409,
                detail="This entry's content changed after it was displayed. Refresh it before correcting it.",
            )

        prior_payload = {
            "id": previous.id,
            "person_id": previous.person_id,
            "subject_type": previous.subject_type,
            "subject_id": previous.subject_id,
            "field": previous.field,
            "assertion_kind": previous.assertion_kind,
            "asserted_value": previous.asserted_value,
            "source_text": previous.source_text,
            "source_label": previous.source_label,
            "source_context": previous_context,
            "event_time_text": previous.event_time_text,
            "assertion_status": previous.assertion_status,
            "epistemic_state": previous.epistemic_state,
            "review_after_days": previous.review_after_days,
            "evidence_ids": list(previous.evidence_ids or []),
        }

        cuaf_person_voice_correction_payload = {
            "previous_assertion_id": str(previous.id),
            "expected_asserted_value": str(previous.asserted_value),
            "asserted_value": payload.asserted_value.strip(),
            "subject_id": str(previous.subject_id),
            "subject_type": str(previous.subject_type),
            "field": str(previous.field),
            "assertion_kind": str(previous.assertion_kind),
            "expected_assertion_status": payload.expected_assertion_status,
            "previous_value_sha256": hashlib.sha256(str(previous.asserted_value).encode("utf-8")).hexdigest(),
            "corrected_value_sha256": hashlib.sha256(payload.asserted_value.strip().encode("utf-8")).hexdigest(),
            "category": payload.category,
            "source_kind": payload.source_kind,
            "correction_reason_sha256": hashlib.sha256(payload.correction_reason.strip().encode("utf-8")).hexdigest(),
        }
        cuaf_person_voice_correction_key = (
            "person-voice-correction:" + str(previous.id) + ":"
            + hashlib.sha256(payload.asserted_value.strip().encode("utf-8")).hexdigest()[:16]
        )
        record_caregiver_authored_operation(
            db, person_id=person_id, caregiver_id=caregiver_id,
            channel="person_voice", intent="correct_person_voice_assertion",
            operation="lcr.assertion.correct",
            source_text="Caregiver reviewed and corrected an existing Person's Voice entry.",
            payload=cuaf_person_voice_correction_payload,
            idempotency_key=cuaf_person_voice_correction_key,
            context_status="retrieved_partial", execute_now=False,
        )
        # Retire the old assertion before creating its replacement so it cannot
        # be misclassified as a live contradiction by create_assertion().
        previous.assertion_status = "superseded"
        previous.updated_by_caregiver_id = caregiver_id
        db.flush()
        _append_assertion_revision(
            db,
            previous,
            prior_payload,
            "Person's Voice correction: " + payload.correction_reason.strip(),
            caregiver_id,
        )

        value = payload.asserted_value.strip()
        source_kind = payload.source_kind
        effective_review_after_days = (
            payload.review_after_days
            if payload.review_after_days is not None
            else previous.review_after_days
        )
        if payload.category != "decision_participation" and effective_review_after_days is None:
            raise HTTPException(
                status_code=422,
                detail="Choose when this Person's Voice entry should be checked again. It will not expire automatically.",
            )
        if source_kind not in {"direct_expression", "historical_person_statement"} and (payload.communication_method or payload.support_used):
            raise HTTPException(
                status_code=422,
                detail="Communication method and support details require a direct or historically documented person expression.",
            )
        source_context = {
            "kind": "persons_voice",
            "category": payload.category,
            "source_kind": source_kind,
            "contributor_label": (payload.contributor_label or "").strip() or None,
            "communication_method": (
                payload.communication_method
                if source_kind in {"direct_expression", "historical_person_statement"} and payload.communication_method != "not_recorded"
                else None
            ),
            "communication_certainty": (
                payload.communication_certainty
                if source_kind in {"direct_expression", "historical_person_statement"}
                else None
            ),
            "support_used": (
                (payload.support_used or "").strip() or None
                if source_kind in {"direct_expression", "historical_person_statement"}
                else None
            ),
            "supersedes_assertion_id": str(previous.id),
            "correction_reason": payload.correction_reason.strip(),
            "review_after_days": effective_review_after_days,
            "previous_source_kind": previous_context.get("source_kind"),
            **({
                "record_kind": "care_decision_participation",
                "decision_under_consideration": payload.decision_under_consideration.strip(),
                "decision_context": (payload.decision_context or "").strip() or None,
                "participation": payload.participation,
                "person_expression": (payload.person_expression or "").strip() or None,
                "support_provided": (
                    (payload.support_used or "").strip() or None
                    if payload.source_kind == "direct_expression" else None
                ),
                "outcome": payload.outcome,
                "relationship_to_wishes": payload.relationship_to_wishes or "not_assessed",
                "rationale": (payload.rationale or "").strip() or None,
                "unresolved_questions": (payload.unresolved_questions or "").strip() or None,
                "decision_record_version": "person-voice-decision.v1",
                "assent_inferred": False,
            } if payload.category == "decision_participation" else {}),
        }
        new_assertion = create_assertion(
            db,
            CareAssertionCreate(
                person_id=person_id,
                subject_type="person",
                subject_id=person_id,
                field=f"persons_voice.{payload.category}",
                assertion_kind=str(previous.assertion_kind or "current_state"),
                epistemic_state=(
                    "inferred" if source_kind == "ai_interpretation"
                    else "uncertain" if source_kind == "caregiver_interpretation"
                    else "reported"
                ),
                asserted_value=value,
                source_label="Person's Voice",
                source_text=value,
                event_time_text=payload.event_time_text,
                created_by_caregiver_id=caregiver_id,
            ),
            commit=False,
            source_context=source_context,
            assertion_status=("review_required" if source_kind == "ai_interpretation" else "reported"),
        )
        _append_assertion_revision(
            db,
            new_assertion,
            None,
            "Created as the replacement for a corrected Person's Voice entry",
            caregiver_id,
        )

        db.flush()
        persisted_replacement = db.query(CareAssertion.id).filter(
            CareAssertion.id == new_assertion.id,
            CareAssertion.person_id == person_id,
        ).first()
        if persisted_replacement is None:
            raise RuntimeError("The corrected Person's Voice entry was not retained")
        governed_person_voice_correction = record_caregiver_authored_operation(
            db, person_id=person_id, caregiver_id=caregiver_id,
            channel="person_voice", intent="correct_person_voice_assertion",
            operation="lcr.assertion.correct",
            source_text="Caregiver reviewed and corrected an existing Person's Voice entry.",
            payload=cuaf_person_voice_correction_payload,
            idempotency_key=cuaf_person_voice_correction_key,
            result={"previous_assertion_id": str(previous.id), "replacement_assertion_id": str(new_assertion.id)},
            context_status="retrieved_partial", execute_now=True,
        )
        if not governed_person_voice_correction.get("execution") or governed_person_voice_correction["execution"].status != "verified":
            raise RuntimeError("CUAF could not verify the corrected Person's Voice entry")
        execution = execute_care_continuity_reconciliation(
            db,
            person_id,
            workflow="person_voice_correction",
            source_assertion_id=str(new_assertion.id),
        )
        db.commit()
        db.refresh(previous)
        db.refresh(new_assertion)
        return {
            "superseded_assertion": _serialize(previous),
            "replacement_assertion": _serialize(new_assertion),
            "idempotent_replay": False,
            "care_continuity_execution": execution,
        }
    except HTTPException:
        db.rollback()
        raise
    except Exception as exc:
        db.rollback()
        logger.exception("Person's Voice correction could not be committed")
        raise HTTPException(
            status_code=503,
            detail="The correction could not be saved. The previous entry remains unchanged.",
        ) from exc
