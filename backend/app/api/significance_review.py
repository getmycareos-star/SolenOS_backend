"""Caregiver review lifecycle for immutable care-significance assessments.

A review never edits the generated assessment. It appends an attributable decision
against the exact assessment version and its validated source lineage.
"""
from __future__ import annotations

import hashlib
import json
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.encoders import jsonable_encoder
from pydantic import BaseModel, Field
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.api.care_delta import _scoped_identity
from app.core.database import get_db
from app.core.evidence_status import RETIRED_EVIDENCE_STATUSES, blocked_by_latest_source_reviews
from app.models.care import Evidence
from app.models.care_continuity import EvidenceReviewRecord
from app.models.significance import (
    SignificanceAssessment,
    SignificanceAssessmentEvidence,
    SignificanceAssessmentReviewEvent,
)
from app.services.caregiver_permissions import require_caregiver_permission

router = APIRouter(
    prefix="/change/significance-assessments",
    tags=["care-significance-review"],
)

ReviewAction = Literal["acknowledge", "dispute", "correct", "follow_up"]


class SignificanceAssessmentReviewRequest(BaseModel):
    action: ReviewAction
    reason: str = Field(min_length=8, max_length=2000)
    corrected_interpretation: str | None = Field(default=None, min_length=3, max_length=3000)
    evidence_ids: list[str] = Field(default_factory=list, max_length=50)
    expected_previous_review_id: str | None = Field(default=None, max_length=80)


def _review_payload(row: SignificanceAssessmentReviewEvent) -> dict:
    return jsonable_encoder({
        "id": row.id,
        "assessment_id": row.assessment_id,
        "person_id": row.person_id,
        "actor_caregiver_id": row.actor_caregiver_id,
        "action": row.action,
        "reason": row.reason,
        "corrected_interpretation": row.corrected_interpretation,
        "evidence_ids": row.evidence_ids or [],
        "expected_previous_review_id": row.expected_previous_review_id,
        "sequence_number": row.sequence_number,
        "created_at": row.created_at,
    })


@router.get("/{assessment_id}/reviews")
def list_significance_assessment_reviews(
    assessment_id: str,
    request: Request,
    db: Session = Depends(get_db),
):
    person_id, _caregiver_id = _scoped_identity(request, db)
    require_caregiver_permission(
        db, person_id, _caregiver_id, "view_lcr",
        request_id=getattr(request.state, "request_id", None),
    )
    assessment = db.query(SignificanceAssessment).filter(
        SignificanceAssessment.id == assessment_id,
        SignificanceAssessment.person_id == person_id,
    ).one_or_none()
    if assessment is None:
        raise HTTPException(status_code=404, detail="Care significance assessment was not found.")
    # Fetch the newest bounded page, then reverse it for chronological display.
    # Taking the first 200 ascending rows would silently omit the latest decisions
    # and could report an obsolete review status for long-lived assessments.
    rows = db.query(SignificanceAssessmentReviewEvent).filter(
        SignificanceAssessmentReviewEvent.assessment_id == assessment_id,
        SignificanceAssessmentReviewEvent.person_id == person_id,
    ).order_by(
        SignificanceAssessmentReviewEvent.sequence_number.desc(),
        SignificanceAssessmentReviewEvent.id.desc(),
    ).limit(201).all()
    truncated = len(rows) > 200
    rows = list(reversed(rows[:200]))
    return {
        "assessment_id": assessment_id,
        "person_id": person_id,
        "assessment_active": bool(assessment.is_active) and not assessment.superseded_by_assessment_id,
        "review_status": rows[-1].action if rows else "awaiting_review",
        "review_history_truncated": truncated,
        "reviews": [_review_payload(row) for row in rows],
    }


@router.post("/{assessment_id}/reviews", status_code=201)
def create_significance_assessment_review(
    assessment_id: str,
    payload: SignificanceAssessmentReviewRequest,
    request: Request,
    db: Session = Depends(get_db),
):
    person_id, caregiver_id = _scoped_identity(request, db)
    require_caregiver_permission(
        db, person_id, caregiver_id, "correct_records",
        request_id=getattr(request.state, "request_id", None),
    )
    person_id = str(person_id)
    caregiver_id = str(caregiver_id)
    normalized_reason = payload.reason.strip()
    if len(normalized_reason) < 8:
        raise HTTPException(
            status_code=422,
            detail="Provide a meaningful review reason of at least 8 characters.",
        )
    if payload.action == "correct" and len((payload.corrected_interpretation or "").strip()) < 3:
        raise HTTPException(
            status_code=422,
            detail="Provide a corrected interpretation of at least three characters.",
        )
    if payload.action != "correct" and payload.corrected_interpretation is not None:
        raise HTTPException(
            status_code=422,
            detail="A corrected interpretation is only valid for a correction decision.",
        )
    normalized_evidence_ids = sorted({str(value).strip() for value in payload.evidence_ids if str(value).strip()})
    if len(normalized_evidence_ids) != len(payload.evidence_ids):
        raise HTTPException(status_code=422, detail="Evidence references must be non-empty and unique.")

    assessment = db.query(SignificanceAssessment).filter(
        SignificanceAssessment.id == assessment_id,
        SignificanceAssessment.person_id == person_id,
    ).with_for_update().one_or_none()
    if assessment is None:
        raise HTTPException(status_code=404, detail="Care significance assessment was not found.")
    if not assessment.is_active or assessment.superseded_by_assessment_id:
        raise HTTPException(
            status_code=409,
            detail="This assessment has been superseded. Review the latest assessment instead.",
        )

    dependencies = db.query(SignificanceAssessmentEvidence).filter(
        SignificanceAssessmentEvidence.assessment_id == assessment_id,
        SignificanceAssessmentEvidence.person_id == person_id,
    ).all()
    # A source retained for historical traceability must not automatically
    # remain eligible as support after it was withdrawn, rejected or superseded.
    # Only canonical Evidence IDs are accepted in a caregiver's review.
    # The polymorphic dependency table also contains care-event, baseline,
    # assertion and review-record IDs; treating every source_id as an evidence
    # ID creates cross-table ID-collision ambiguity.
    allowed_evidence_ids = {
        str(row.source_id)
        for row in dependencies
        if row.source_type == "evidence"
        and str(row.source_status or "").strip().casefold() not in RETIRED_EVIDENCE_STATUSES
    }
    unknown_evidence_ids = sorted(set(normalized_evidence_ids) - allowed_evidence_ids)
    if unknown_evidence_ids:
        raise HTTPException(
            status_code=422,
            detail="One or more evidence references do not belong to this assessment.",
        )

    # Assessment lineage is a historical snapshot. A source may have been
    # withdrawn, rejected or reliability-contested since the assessment ran.
    # Re-check its live state at review time so a caregiver cannot accidentally
    # reaffirm a conclusion using evidence that is no longer eligible.
    live_evidence = db.query(Evidence).filter(
        Evidence.person_id == person_id,
        Evidence.id.in_(normalized_evidence_ids or ["__no_evidence_selected__"]),
    ).all()
    live_by_id = {str(row.id): row for row in live_evidence}
    missing_live_ids = sorted(set(normalized_evidence_ids) - set(live_by_id))
    retired_live_ids = sorted(
        evidence_id for evidence_id, row in live_by_id.items()
        if str(row.evidence_status or row.epistemic_status or "").strip().casefold()
        in RETIRED_EVIDENCE_STATUSES
    )
    review_rows = db.query(EvidenceReviewRecord).filter(
        EvidenceReviewRecord.person_id == person_id,
        EvidenceReviewRecord.evidence_id.in_(normalized_evidence_ids or ["__no_evidence_selected__"]),
    ).all()
    blocked_live_ids = sorted(
        blocked_by_latest_source_reviews(review_rows, normalized_evidence_ids)
    )
    if missing_live_ids or retired_live_ids or blocked_live_ids:
        raise HTTPException(
            status_code=409,
            detail={
                "message": "Selected evidence is no longer eligible to support this review.",
                "missing_evidence_ids": missing_live_ids,
                "retired_evidence_ids": retired_live_ids,
                "review_blocked_evidence_ids": blocked_live_ids,
            },
        )

    latest = db.query(SignificanceAssessmentReviewEvent).filter(
        SignificanceAssessmentReviewEvent.assessment_id == assessment_id,
        SignificanceAssessmentReviewEvent.person_id == person_id,
    ).order_by(
        SignificanceAssessmentReviewEvent.sequence_number.desc(),
        SignificanceAssessmentReviewEvent.id.desc(),
    ).first()

    canonical_request = {
        "assessment_id": assessment_id,
        "person_id": person_id,
        "caregiver_id": caregiver_id,
        "action": payload.action,
        "reason": normalized_reason,
        "corrected_interpretation": (payload.corrected_interpretation or "").strip() or None,
        "evidence_ids": normalized_evidence_ids,
        "expected_previous_review_id": payload.expected_previous_review_id,
    }
    request_fingerprint = hashlib.sha256(
        json.dumps(canonical_request, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    ).hexdigest()

    replay = db.query(SignificanceAssessmentReviewEvent).filter(
        SignificanceAssessmentReviewEvent.person_id == person_id,
        SignificanceAssessmentReviewEvent.actor_caregiver_id == caregiver_id,
        SignificanceAssessmentReviewEvent.request_fingerprint == request_fingerprint,
    ).one_or_none()
    if replay is not None:
        return {"review": _review_payload(replay), "idempotent_replay": True}

    latest_id = str(latest.id) if latest else None
    if payload.expected_previous_review_id != latest_id:
        raise HTTPException(
            status_code=409,
            detail="The review history changed. Refresh it before recording another decision.",
        )

    row = SignificanceAssessmentReviewEvent(
        assessment_id=assessment_id,
        person_id=person_id,
        actor_caregiver_id=caregiver_id,
        action=payload.action,
        reason=normalized_reason,
        corrected_interpretation=(payload.corrected_interpretation or "").strip() or None,
        evidence_ids=normalized_evidence_ids,
        expected_previous_review_id=latest_id,
        sequence_number=(int(latest.sequence_number) + 1) if latest else 1,
        request_fingerprint=request_fingerprint,
    )
    try:
        db.add(row)
        db.commit()
        db.refresh(row)
        return {"review": _review_payload(row), "idempotent_replay": False}
    except IntegrityError:
        db.rollback()
        replay = db.query(SignificanceAssessmentReviewEvent).filter(
            SignificanceAssessmentReviewEvent.person_id == person_id,
            SignificanceAssessmentReviewEvent.actor_caregiver_id == caregiver_id,
            SignificanceAssessmentReviewEvent.request_fingerprint == request_fingerprint,
        ).one_or_none()
        if replay is not None:
            return {"review": _review_payload(replay), "idempotent_replay": True}
        raise HTTPException(
            status_code=409,
            detail="The review could not be recorded because another update changed the review history.",
        )
    except Exception:
        db.rollback()
        raise HTTPException(
            status_code=503,
            detail="The review could not be saved. The generated assessment remains unchanged.",
        )
