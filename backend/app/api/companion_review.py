"""Caregiver review endpoints for Companion proposals stored in shared AI governance records."""
import json
import logging
import uuid
from datetime import datetime, timezone

logger = logging.getLogger(__name__)

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session
from sqlalchemy.exc import IntegrityError

from app.api.collaboration import _companion_scope
from app.core.database import get_db
from app.services.caregiver_permissions import require_caregiver_permission
from app.models.caregiver_access import CaregiverAccessGrant
from app.models.ai_output_governance import AIOutputLCRDecision, AIOutputLCRProposal
from app.models.care import CareEvent, Evidence
from app.models.qwen_background_job import QwenBackgroundJob, QwenModelOutput, QwenSafetyEvaluation
from app.models.collaboration import ConversationMessage, ConversationSession
from app.models.care_continuity import CareAssertion
from app.models.cuaf import (
    CuafInteraction, CuafAuditEvent, CuafInterpretation,
    CuafActionProposal, CuafAuthorization,
)
from app.services.cuaf import (
    CUAF_POLICY_VERSION, create_action_proposal, decide_action,
    execute_approved_action, verify_interaction_context,
    _verify_caregiver_authored_result,
)
from app.schemas.care_continuity import CareAssertionCreate
from app.services.care_continuity import create_assertion
from app.services.care_continuity_execution import execute_care_continuity_reconciliation

router = APIRouter(prefix="/companion/care-updates", tags=["companion care updates"])


class CompanionCareUpdateCreate(BaseModel):
    confirm_care_report: bool
    cuaf_interaction_id: str = Field(min_length=1, max_length=36)
    event_time_text: str | None = Field(default=None, max_length=240)


class CompanionCareUpdateReview(BaseModel):
    decision: str
    corrected_text: str | None = Field(default=None, min_length=1, max_length=4000)
    correction_context: str | None = Field(default=None, max_length=4000)


def _parse_explicit_event_time(value: str | None):
    """Parse only unambiguous timezone-aware ISO timestamps; retain other wording separately."""
    if not isinstance(value, str) or not value.strip():
        return None
    from datetime import datetime
    candidate = value.strip()
    try:
        parsed = datetime.fromisoformat(candidate.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else None


def _proposal_json(proposal: AIOutputLCRProposal) -> dict:
    return {
        "id": proposal.id,
        "status": proposal.status,
        "proposal_type": proposal.proposal_type,
        "proposed_change": proposal.proposed_change_json or {},
        "source_message_id": proposal.source_message_id,
        "source_conversation_id": proposal.source_conversation_id,
        "candidate_index": proposal.candidate_index,
        "proposal_version": proposal.proposal_version,
        "created_at": proposal.created_at.isoformat() if proposal.created_at else None,
    }


def _lock_caregiver_permissions(
    db: Session,
    person_id: str,
    caregiver_id: str,
    *permissions: str,
    request_id: str | None = None,
) -> CaregiverAccessGrant:
    """Hold SCAL's shared grant lock through the protected Companion write."""
    grant = None
    for permission in permissions:
        # The central evaluator audits the decision and takes a PostgreSQL
        # FOR SHARE lock on the active grant. That lock prevents concurrent
        # revocation until this transaction commits, without upgrading a
        # shared lock to FOR UPDATE (which can deadlock under concurrent turns).
        grant = require_caregiver_permission(
            db, person_id, caregiver_id, permission, request_id=request_id
        )
    if grant is None:
        raise HTTPException(status_code=403, detail="This caregiver is not authorized to perform this operation.")
    return grant


@router.post("/qwen/{proposal_id}/review")
def review_qwen_assistance_proposal(
    proposal_id: str,
    payload: CompanionCareUpdateReview,
    request: Request,
    db: Session = Depends(get_db),
):
    """Caregiver explicitly accepts or rejects a source-validated Qwen summary."""
    person_id, caregiver_id = _companion_scope(request, db)
    decision = (payload.decision or "").strip().lower()
    if decision not in {"accept", "reject"}:
        raise HTTPException(status_code=422, detail="Decision must be accept or reject")
    required_permissions = ["view_conversations"]
    if decision == "accept":
        required_permissions.extend(["view_lcr", "add_evidence"])
    # Lock the active grant through the proposal decision and its LCR write.
    # A concurrent revocation must serialize with this review transaction.
    _lock_caregiver_permissions(
        db, person_id, caregiver_id, *required_permissions,
        request_id=getattr(request.state, "request_id", None),
    )
    proposal = db.query(AIOutputLCRProposal).filter(
        AIOutputLCRProposal.id == proposal_id,
        AIOutputLCRProposal.person_id == person_id,
        AIOutputLCRProposal.caregiver_id == caregiver_id,
        AIOutputLCRProposal.proposal_type == "qwen_assistance_summary",
    ).with_for_update().first()
    if proposal is None:
        raise HTTPException(status_code=404, detail="Care suggestion not found")

    prior = db.query(AIOutputLCRDecision).filter(
        AIOutputLCRDecision.proposal_id == proposal.id,
        AIOutputLCRDecision.person_id == person_id,
    ).order_by(AIOutputLCRDecision.created_at.asc()).all()
    terminal = "accepted" if decision == "accept" else "rejected"
    if proposal.status != "pending_authorization":
        if proposal.status == terminal and prior:
            assertion = db.query(CareAssertion).filter_by(source_proposal_id=proposal.id).first()
            return {
                "proposal_id": proposal.id,
                "status": proposal.status,
                "decision": decision,
                "assertion_id": assertion.id if assertion else None,
                "written_to_lcr": bool(assertion),
                "idempotent_replay": True,
            }
        raise HTTPException(status_code=409, detail="This care suggestion already has a review decision")

    output = db.query(QwenModelOutput).filter(
        QwenModelOutput.id == proposal.output_id,
        QwenModelOutput.job_id == proposal.job_id,
        QwenModelOutput.person_id == person_id,
        QwenModelOutput.caregiver_id == caregiver_id,
    ).with_for_update().first()
    job = db.query(QwenBackgroundJob).filter(
        QwenBackgroundJob.id == proposal.job_id,
        QwenBackgroundJob.person_id == person_id,
        QwenBackgroundJob.caregiver_id == caregiver_id,
        QwenBackgroundJob.status == "completed",
    ).first()
    if (
        output is None or job is None or output.written_to_lcr
        or output.review_required is not True
        or output.review_status != "pending_review"
    ):
        raise HTTPException(status_code=409, detail="The original care suggestion is no longer available")
    safety = db.query(QwenSafetyEvaluation).filter(
        QwenSafetyEvaluation.output_id == output.id,
        QwenSafetyEvaluation.job_id == job.id,
        QwenSafetyEvaluation.person_id == person_id,
        QwenSafetyEvaluation.caregiver_id == caregiver_id,
    ).order_by(QwenSafetyEvaluation.created_at.desc()).first()
    if (
        safety is None
        or safety.human_review_required is not True
        or safety.decision != "review_required"
        or safety.risk_class not in {"unassessed", "low"}
    ):
        raise HTTPException(status_code=409, detail="This suggestion is not eligible for caregiver approval")
    change = dict(proposal.proposed_change_json or {})
    if change.get("asserted_value") != output.output_text or change.get("information_status") != "ai_generated_interpretation_pending_caregiver_review":
        raise HTTPException(status_code=409, detail="The saved suggestion no longer matches its review proposal")

    event_ids = list(dict.fromkeys(str(value) for value in (proposal.source_event_ids_json or [])))
    evidence_ids = list(dict.fromkeys(str(value) for value in (proposal.source_evidence_ids_json or [])))
    event_rows = db.query(CareEvent.id).filter(
        CareEvent.person_id == person_id, CareEvent.id.in_(event_ids or ["__none__"])
    ).all()
    evidence_rows = db.query(Evidence.id).filter(
        Evidence.person_id == person_id, Evidence.id.in_(evidence_ids or ["__none__"])
    ).all()
    if {str(row[0]) for row in event_rows} != set(event_ids) or {str(row[0]) for row in evidence_rows} != set(evidence_ids):
        raise HTTPException(status_code=409, detail="One or more original care sources are no longer available")

    now = datetime.now(timezone.utc)
    assertion_id = None
    if decision == "reject":
        proposal.status = "rejected"
        output.review_status = "rejected"
        rationale = "Caregiver declined the Qwen-generated interpretation; no Living Care Record assertion was created."
    else:
        accepted_text = (change.get("asserted_value") or "").strip()
        if not accepted_text:
            raise HTTPException(status_code=409, detail="The care suggestion is empty")
        assertion = create_assertion(
            db,
            CareAssertionCreate(
                person_id=person_id,
                subject_type="person",
                subject_id=person_id,
                field="care_record_summary",
                assertion_kind="ai_assisted_summary",
                epistemic_state="inferred",
                asserted_value=accepted_text,
                source_event_id=event_ids[0] if len(event_ids) == 1 else None,
                source_label="Caregiver-approved Qwen summary",
                source_text=(
                    "AI-generated interpretation approved by the caregiver. "
                    "This is not independent clinical verification.\n"
                    f"Source event IDs: {', '.join(event_ids)}\n"
                    f"Source evidence IDs: {', '.join(evidence_ids)}\n"
                    f"Generated summary: {accepted_text}"
                )[:12000],
                evidence_ids=evidence_ids,
                created_by_caregiver_id=caregiver_id,
                updated_by_caregiver_id=caregiver_id,
                source_proposal_id=proposal.id,
            ),
            commit=False,
        )
        assertion.assertion_status = "caregiver_reviewed"
        assertion_id = assertion.id
        proposal.status = "accepted"
        output.review_status = "accepted"
        output.written_to_lcr = True
        rationale = "Caregiver explicitly approved this AI-generated interpretation. It remains classified as inferred, not verified."

    execution = None
    try:
        if decision == "accept":
            execution = execute_care_continuity_reconciliation(
                db,
                person_id,
                workflow="qwen_assistance_summary_review",
                # A Companion summary may cite reports from several caregivers.
                # The proposal reviewer is not necessarily the source author;
                # person scope and persisted event/evidence linkage are validated
                # by the shared coordinator, while this endpoint validates the
                # reviewer's own session and proposal ownership.
                source_event_ids=event_ids,
                source_evidence_ids=evidence_ids,
                source_assertion_id=assertion_id,
            )
        db.add(AIOutputLCRDecision(
            id=str(uuid.uuid4()),
            proposal_id=proposal.id,
            person_id=person_id,
            reviewer_caregiver_id=caregiver_id,
            decision=terminal,
            rationale=rationale,
            resulting_lcr_revision_id=assertion_id,
            created_at=now,
        ))
        db.add(proposal)
        db.add(output)
        db.commit()
    except Exception as exc:
        db.rollback()
        raise HTTPException(
            status_code=503,
            detail="The Qwen care suggestion review could not be saved with its care-record reassessment. Retry after refreshing.",
        ) from exc
    if execution is not None:
        execution["stages"]["transaction"] = "committed"
        if execution.get("lifecycle_status") == "completed_in_caller_transaction":
            execution["stages"]["reconciliation"] = "committed"
    return {
        "proposal_id": proposal.id,
        "status": proposal.status,
        "decision": decision,
        "assertion_id": assertion_id,
        "written_to_lcr": decision == "accept",
        "epistemic_state": "inferred" if decision == "accept" else None,
        "reconciliation": execution,
        "idempotent_replay": False,
    }


@router.post("/from-message/{message_id}")
def create_companion_care_update_from_message(
    message_id: str,
    payload: CompanionCareUpdateCreate,
    request: Request,
    db: Session = Depends(get_db),
):
    """Create a review-only care report from an exact caregiver message after explicit confirmation."""
    person_id, caregiver_id = _companion_scope(request, db)
    _lock_caregiver_permissions(
        db, person_id, caregiver_id, "view_conversations", "view_lcr", "add_evidence",
        request_id=getattr(request.state, "request_id", None),
    )
    if payload.confirm_care_report is not True:
        raise HTTPException(status_code=422, detail="Explicit confirmation that this is a care report is required")
    source = (
        db.query(ConversationMessage, ConversationSession)
        .join(ConversationSession, ConversationMessage.session_id == ConversationSession.id)
        .filter(
            ConversationMessage.id == message_id,
            ConversationMessage.role == "user",
            ConversationSession.person_id == person_id,
            ConversationSession.caregiver_id == caregiver_id,
            ConversationSession.status == "active",
        )
        .with_for_update()
        .first()
    )
    if source is None:
        raise HTTPException(status_code=404, detail="The original Companion message was not found")
    source_message, session = source
    exact_text = (source_message.content or "").strip()
    if len(exact_text) < 3 or len(exact_text) > 4000:
        raise HTTPException(status_code=422, detail="This message is not suitable for a care report")

    # CUAF Gate 01 is mandatory before this source can become a care-report
    # proposal. The interaction must belong to this caregiver/person and bind
    # to the exact original message; a different or edited message cannot reuse it.
    cuaf_interaction = db.query(CuafInteraction).filter(
        CuafInteraction.id == payload.cuaf_interaction_id,
        CuafInteraction.person_id == person_id,
        CuafInteraction.caregiver_id == caregiver_id,
        CuafInteraction.channel == "companion",
        CuafInteraction.source_text == exact_text,
    ).with_for_update().first()
    if cuaf_interaction is None or cuaf_interaction.state != "understood_confirmed":
        raise HTTPException(
            status_code=409,
            detail="Confirm that SolenOS understood the original message before saving it as a care report.",
        )
    can_view_documents = True
    try:
        require_caregiver_permission(db, person_id, caregiver_id, "view_documents")
    except HTTPException as exc:
        if exc.status_code != 403:
            raise
        can_view_documents = False
    context_verification = verify_interaction_context(
        db, interaction=cuaf_interaction, person_id=person_id,
        caregiver_id=caregiver_id, can_view_documents=can_view_documents,
    )
    if context_verification.get("status") == "unavailable":
        db.rollback()
        raise HTTPException(
            status_code=503,
            detail="SolenOS could not verify the relevant Care Record context. No care-report proposal was created; retry after refreshing.",
        )

    existing = db.query(AIOutputLCRProposal).filter(
        AIOutputLCRProposal.person_id == person_id,
        AIOutputLCRProposal.caregiver_id == caregiver_id,
        AIOutputLCRProposal.proposal_type == "companion_care_observation",
        AIOutputLCRProposal.source_message_id == source_message.id,
        AIOutputLCRProposal.candidate_index == 0,
        AIOutputLCRProposal.proposal_version == 1,
    ).first()
    companion_proposal_id = str(existing.id) if existing is not None else str(uuid.uuid4())
    cuaf_action = create_action_proposal(
        db, interaction=cuaf_interaction, person_id=person_id, caregiver_id=caregiver_id,
        operation="lcr.assertion.create",
        payload={
            "target": "care_assertion",
            "subject_id": person_id,
            "subject_type": "person",
            "field": "care_observation",
            "assertion_kind": "time_bound_observation",
            "source_message_id": str(source_message.id),
            "source_conversation_id": str(session.id),
            "source_proposal_id": companion_proposal_id,
            "source_text": exact_text,
            "asserted_value": exact_text,
            "information_status": "caregiver_reported_pending_review",
        },
        idempotency_key="companion-care-report:" + str(source_message.id),
    )

    if existing is not None:
        existing_change = dict(existing.proposed_change_json or {})
        if not existing_change.get("cuaf_interaction_id") or not existing_change.get("cuaf_action_proposal_id"):
            existing_change["cuaf_interaction_id"] = cuaf_interaction.id
            existing_change["cuaf_action_proposal_id"] = cuaf_action.id
            existing.proposed_change_json = existing_change
            db.add(existing)
            db.commit()
            db.refresh(existing)
        return {"proposal": _proposal_json(existing), "context_verification": context_verification, "idempotent_replay": True}

    proposal = AIOutputLCRProposal(
        id=companion_proposal_id,
        person_id=person_id,
        caregiver_id=caregiver_id,
        proposal_type="companion_care_observation",
        proposed_change_json={
            "subject_type": "person",
            "subject_id": person_id,
            "field": "care_observation",
            "assertion_kind": "time_bound_observation",
            "asserted_value": exact_text,
            "source_quote": exact_text,
            "event_time_text": payload.event_time_text.strip() if payload.event_time_text and payload.event_time_text.strip() else None,
            "source_message_id": str(source_message.id),
            "source_conversation_id": str(session.id),
            "cuaf_interaction_id": cuaf_interaction.id,
            "cuaf_action_proposal_id": cuaf_action.id,
            "information_status": "caregiver_reported_pending_review",
            "model_generated_paraphrase_used": False,
        },
        source_event_ids_json=[],
        source_evidence_ids_json=[],
        rationale="The caregiver explicitly marked the original Companion message as a care report. It remains pending until a separate review decision.",
        uncertainty_json={"source_grounding": "exact_original_caregiver_message", "event_time": "caregiver_supplied_or_not_supplied"},
        source_conversation_id=session.id,
        source_message_id=source_message.id,
        candidate_index=0,
        proposal_version=1,
        status="pending_authorization",
    )
    db.add(proposal)
    try:
        db.commit()
        db.refresh(proposal)
    except IntegrityError as exc:
        db.rollback()
        existing = db.query(AIOutputLCRProposal).filter(
            AIOutputLCRProposal.person_id == person_id,
            AIOutputLCRProposal.caregiver_id == caregiver_id,
            AIOutputLCRProposal.proposal_type == "companion_care_observation",
            AIOutputLCRProposal.source_message_id == source_message.id,
            AIOutputLCRProposal.candidate_index == 0,
            AIOutputLCRProposal.proposal_version == 1,
        ).first()
        if existing is not None:
            return {"proposal": _proposal_json(existing), "idempotent_replay": True}
        raise HTTPException(status_code=503, detail="The care report could not be saved for review. Please try again.") from exc
    except Exception as exc:
        db.rollback()
        raise HTTPException(status_code=503, detail="The care report could not be saved for review. Please try again.") from exc
    return {
        "proposal": _proposal_json(proposal),
        "context_verification": context_verification,
        "idempotent_replay": False,
    }


@router.get("")
def list_companion_care_updates(
    request: Request,
    session_id: str | None = None,
    include_reviewed: bool = False,
    db: Session = Depends(get_db),
):
    person_id, caregiver_id = _companion_scope(request, db)
    require_caregiver_permission(db, person_id, caregiver_id, "view_conversations")
    query = db.query(AIOutputLCRProposal).filter(
        AIOutputLCRProposal.person_id == person_id,
        AIOutputLCRProposal.caregiver_id == caregiver_id,
        AIOutputLCRProposal.proposal_type == "companion_care_observation",
    )
    if include_reviewed:
        query = query.filter(AIOutputLCRProposal.status != "pending_authorization")
    else:
        query = query.filter(AIOutputLCRProposal.status == "pending_authorization")
    if session_id:
        session = db.query(ConversationSession).filter_by(
            id=session_id, person_id=person_id, caregiver_id=caregiver_id
        ).first()
        if session is None:
            raise HTTPException(status_code=404, detail="Conversation not found")
        query = query.filter(AIOutputLCRProposal.source_conversation_id == session.id)
    ordering = AIOutputLCRProposal.created_at.desc() if include_reviewed else AIOutputLCRProposal.created_at.asc()
    proposals = query.order_by(ordering, AIOutputLCRProposal.id.asc()).limit(100).all()
    return {
        "items": [_proposal_json(item) for item in proposals],
        "limit": 100,
        "ordering": "newest_first" if include_reviewed else "oldest_first",
    }


@router.get("/{proposal_id}/history")
def companion_care_update_history(
    proposal_id: str,
    request: Request,
    db: Session = Depends(get_db),
):
    person_id, caregiver_id = _companion_scope(request, db)
    require_caregiver_permission(db, person_id, caregiver_id, "view_conversations")
    proposal = db.query(AIOutputLCRProposal).filter(
        AIOutputLCRProposal.id == proposal_id,
        AIOutputLCRProposal.person_id == person_id,
        AIOutputLCRProposal.caregiver_id == caregiver_id,
        AIOutputLCRProposal.proposal_type == "companion_care_observation",
    ).first()
    if proposal is None:
        raise HTTPException(status_code=404, detail="Care-update proposal not found")
    decisions = db.query(AIOutputLCRDecision).filter(
        AIOutputLCRDecision.proposal_id == proposal.id,
        AIOutputLCRDecision.person_id == person_id,
    ).order_by(AIOutputLCRDecision.created_at.asc(), AIOutputLCRDecision.id.asc()).all()
    return {
        "proposal": _proposal_json(proposal),
        "items": [{
            "id": item.id,
            "decision": item.decision,
            "reviewer_caregiver_id": item.reviewer_caregiver_id,
            "rationale": item.rationale,
            "correction_context": item.clarification_request,
            "resulting_lcr_revision_id": item.resulting_lcr_revision_id,
            "created_at": item.created_at.isoformat() if item.created_at else None,
        } for item in decisions],
        "append_only": True,
    }


@router.post("/{proposal_id}/review")
def review_companion_care_update(
    proposal_id: str,
    payload: CompanionCareUpdateReview,
    request: Request,
    db: Session = Depends(get_db),
):
    person_id, caregiver_id = _companion_scope(request, db)
    decision = (payload.decision or "").strip().lower()
    if decision not in {"accept", "correct", "reject", "withdraw"}:
        raise HTTPException(status_code=422, detail="Decision must be accept, correct, reject, or withdraw")

    required_permissions = ["view_conversations"]
    if decision == "accept":
        required_permissions.extend(["view_lcr", "add_evidence"])
    _lock_caregiver_permissions(
        db, person_id, caregiver_id, *required_permissions,
        request_id=getattr(request.state, "request_id", None),
    )
    proposal = db.query(AIOutputLCRProposal).filter(
        AIOutputLCRProposal.id == proposal_id,
        AIOutputLCRProposal.person_id == person_id,
        AIOutputLCRProposal.caregiver_id == caregiver_id,
        AIOutputLCRProposal.proposal_type == "companion_care_observation",
    ).with_for_update().first()
    if proposal is None:
        raise HTTPException(status_code=404, detail="Care-update proposal not found")

    existing_decisions = db.query(AIOutputLCRDecision).filter(
        AIOutputLCRDecision.proposal_id == proposal.id,
        AIOutputLCRDecision.person_id == person_id,
    ).order_by(AIOutputLCRDecision.created_at.asc()).all()
    if proposal.status != "pending_authorization":
        terminal_status = {"accept": "accepted", "correct": "corrected", "reject": "rejected", "withdraw": "withdrawn"}[decision]
        if proposal.status == terminal_status and existing_decisions:
            if decision == "correct":
                corrected_value = (payload.corrected_text or "").strip()
                next_version = int(proposal.proposal_version or 1) + 1
                corrected_proposal = db.query(AIOutputLCRProposal).filter(
                    AIOutputLCRProposal.person_id == person_id,
                    AIOutputLCRProposal.caregiver_id == caregiver_id,
                    AIOutputLCRProposal.proposal_type == "companion_care_observation",
                    AIOutputLCRProposal.source_message_id == proposal.source_message_id,
                    AIOutputLCRProposal.candidate_index == proposal.candidate_index,
                    AIOutputLCRProposal.proposal_version == next_version,
                ).first()
                if corrected_proposal is None or (corrected_proposal.proposed_change_json or {}).get("asserted_value") != corrected_value:
                    raise HTTPException(status_code=409, detail="This proposal already has a different correction decision")
                return {
                    "proposal": _proposal_json(proposal),
                    "corrected_proposal": _proposal_json(corrected_proposal),
                    "decision": decision,
                    "idempotent_replay": True,
                }
            assertion = db.query(CareAssertion).filter_by(source_proposal_id=proposal.id).first()
            active_assertion = assertion is not None and assertion.assertion_status not in {"rejected", "superseded", "retracted", "withdrawn"}
            return {
                "proposal": _proposal_json(proposal),
                "status": proposal.status,
                "decision": decision,
                "assertion_id": assertion.id if active_assertion else None,
                "written_to_lcr": active_assertion,
                "idempotent_replay": True,
            }
        raise HTTPException(status_code=409, detail="This proposal already has a review decision")

    session = db.query(ConversationSession).filter(
        ConversationSession.id == proposal.source_conversation_id,
        ConversationSession.person_id == person_id,
        ConversationSession.caregiver_id == caregiver_id,
    ).first()
    source_message = db.query(ConversationMessage).filter(
        ConversationMessage.id == proposal.source_message_id,
        ConversationMessage.session_id == proposal.source_conversation_id,
        ConversationMessage.role == "user",
    ).first()
    if session is None or source_message is None:
        raise HTTPException(status_code=409, detail="The original Companion source message is no longer available")

    original = dict(proposal.proposed_change_json or {})
    source_quote = original.get("source_quote")
    if not isinstance(source_quote, str) or source_quote not in source_message.content:
        raise HTTPException(status_code=409, detail="The proposal no longer has valid source grounding")

    cuaf_interaction_id = original.get("cuaf_interaction_id")
    cuaf_interaction_row = None
    if cuaf_interaction_id:
        cuaf_interaction_row = db.query(CuafInteraction).filter(
            CuafInteraction.id == cuaf_interaction_id,
            CuafInteraction.person_id == person_id,
            CuafInteraction.caregiver_id == caregiver_id,
        ).with_for_update().first()
        if cuaf_interaction_row is None or cuaf_interaction_row.state != "understood_confirmed":
            raise HTTPException(status_code=409, detail="The caregiver understanding confirmation is no longer valid.")
    cuaf_action_id = original.get("cuaf_action_proposal_id")
    cuaf_action_row = None
    if cuaf_action_id:
        cuaf_action_row = db.query(CuafActionProposal).filter(
            CuafActionProposal.id == cuaf_action_id,
            CuafActionProposal.person_id == person_id,
            CuafActionProposal.caregiver_id == caregiver_id,
        ).with_for_update().first()
        if cuaf_action_row is None:
            raise HTTPException(status_code=409, detail="The governed action proposal is unavailable.")
        expected_value = (original.get("asserted_value") or "").strip()
        action_payload = cuaf_action_row.payload if isinstance(cuaf_action_row.payload, dict) else {}
        if action_payload.get("asserted_value") != expected_value:
            raise HTTPException(status_code=409, detail="The action no longer matches the caregiver-reviewed wording.")
        decide_action(
            db, proposal=cuaf_action_row, person_id=person_id, caregiver_id=caregiver_id,
            decision="approved" if decision == "accept" else "rejected",
            approved_payload_sha256=cuaf_action_row.payload_sha256,
            reason="Caregiver approved the exact reviewed report" if decision == "accept"
                else "Caregiver rejected, withdrew, or replaced the pending report",
        )

    now = datetime.now(timezone.utc)
    assertion_id = None
    corrected_proposal = None

    if decision == "withdraw":
        proposal.status = "withdrawn"
        db.add(AIOutputLCRDecision(
            id=str(uuid.uuid4()), proposal_id=proposal.id, person_id=person_id,
            reviewer_caregiver_id=caregiver_id, decision="withdrawn",
            rationale="Caregiver withdrew this pending suggestion. No Care Record change was made.",
            created_at=now,
        ))
    elif decision == "reject":
        proposal.status = "rejected"
        db.add(AIOutputLCRDecision(
            id=str(uuid.uuid4()), proposal_id=proposal.id, person_id=person_id,
            reviewer_caregiver_id=caregiver_id, decision="rejected",
            rationale="Caregiver rejected the proposed Companion care update.",
            created_at=now,
        ))
    elif decision == "correct":
        corrected = (payload.corrected_text or "").strip()
        context = (payload.correction_context or "").strip()
        if not corrected:
            raise HTTPException(status_code=422, detail="A corrected statement is required")
        if corrected not in source_message.content and (not context or corrected not in context):
            raise HTTPException(
                status_code=422,
                detail="The correction must be grounded in the original message or an explicitly supplied correction context.",
            )
        next_version = int(proposal.proposal_version or 1) + 1
        existing_corrected = db.query(AIOutputLCRProposal).filter(
            AIOutputLCRProposal.person_id == person_id,
            AIOutputLCRProposal.caregiver_id == caregiver_id,
            AIOutputLCRProposal.proposal_type == "companion_care_observation",
            AIOutputLCRProposal.source_message_id == proposal.source_message_id,
            AIOutputLCRProposal.candidate_index == proposal.candidate_index,
            AIOutputLCRProposal.proposal_version == next_version,
        ).first()
        if existing_corrected:
            return {
                "proposal": _proposal_json(proposal),
                "corrected_proposal": _proposal_json(existing_corrected),
                "status": proposal.status,
                "decision": "correct",
                "idempotent_replay": True,
            }
        proposal.status = "corrected"
        # A caregiver-authored correction is a new interpretation revision.
        # It is separately confirmed as caregiver-authored, then receives its
        # own action proposal and approval fingerprint.
        _lock_caregiver_permissions(
            db, person_id, caregiver_id, "view_lcr", "add_evidence",
            request_id=getattr(request.state, "request_id", None),
        )
        corrected_interaction = CuafInteraction(
            person_id=person_id, caregiver_id=caregiver_id, channel="companion",
            source_text=corrected, intent="correct_care_report",
            subject_id=person_id, understanding_status="confirmed",
            state="understood_confirmed", confirmed_at=now, version=1,
        )
        db.add(corrected_interaction)
        db.flush()
        corrected_interpretation = CuafInterpretation(
            interaction_id=corrected_interaction.id, person_id=person_id,
            caregiver_id=caregiver_id, revision=1,
            interpretation={
                "summary": "The caregiver corrected the proposed report to this exact wording.",
                "original_statement": source_message.content,
                "corrected_statement": corrected,
                "correction_context": context or None,
                "source": "caregiver_authored_correction",
            },
            understanding_status="understood", ambiguity_items=[],
            missing_context=[], conflicts=[], origin="caregiver_corrected",
        )
        db.add(corrected_interpretation)
        db.flush()
        corrected_interaction.current_interpretation_id = corrected_interpretation.id
        can_view_documents = True
        try:
            require_caregiver_permission(db, person_id, caregiver_id, "view_documents")
        except HTTPException as exc:
            if exc.status_code != 403:
                raise
            can_view_documents = False
        corrected_context = verify_interaction_context(
            db, interaction=corrected_interaction, person_id=person_id,
            caregiver_id=caregiver_id, can_view_documents=can_view_documents,
        )
        if corrected_context.get("status") == "unavailable":
            raise HTTPException(status_code=503, detail="The corrected report could not be checked against the Care Record. No corrected proposal was created.")
        corrected_proposal_id = str(uuid.uuid5(uuid.NAMESPACE_URL, f"solenos:companion-care-correction:{proposal.id}:{int(proposal.proposal_version or 1) + 1}"))
        corrected_action = create_action_proposal(
            db, interaction=corrected_interaction, person_id=person_id, caregiver_id=caregiver_id,
            operation="lcr.assertion.create",
            payload={
                "target": "care_assertion",
                "subject_id": str(original.get("subject_id") or person_id),
                "subject_type": str(original.get("subject_type") or "person"),
                "field": str(original.get("field") or "care_observation"),
                "assertion_kind": str(original.get("assertion_kind") or "time_bound_observation"),
                "source_message_id": str(source_message.id),
                "source_conversation_id": str(session.id),
                "source_proposal_id": corrected_proposal_id,
                "source_text": source_message.content,
                "asserted_value": corrected,
                "correction_context": context or None,
                "information_status": "caregiver_corrected_pending_review",
            },
            idempotency_key="companion-care-report-correction:" + str(source_message.id) + ":" + str(int(proposal.proposal_version or 1) + 1),
        )
        db.add(CuafAuditEvent(
            person_id=person_id, caregiver_id=caregiver_id,
            interaction_id=corrected_interaction.id,
            event_type="understanding.caregiver_authored_correction",
            outcome="understood_confirmed",
            policy_version=CUAF_POLICY_VERSION,
            details={"supersedes_companion_proposal_id": proposal.id, "interpretation_revision": 1},
        ))
        corrected_proposal = AIOutputLCRProposal(
            id=corrected_proposal_id, person_id=person_id, caregiver_id=caregiver_id,
            proposal_type="companion_care_observation",
            proposed_change_json={
                **original,
                "cuaf_interaction_id": corrected_interaction.id,
                "cuaf_action_proposal_id": corrected_action.id,
                "asserted_value": corrected,
                "correction_text": corrected,
                "correction_context": context or None,
                "source_quote": source_quote,
                "information_status": "caregiver_corrected_pending_review",
                "supersedes_proposal_id": proposal.id,
            },
            source_event_ids_json=list(proposal.source_event_ids_json or []),
            source_evidence_ids_json=list(proposal.source_evidence_ids_json or []),
            rationale="Caregiver correction stored separately. It remains pending until a separate explicit acceptance.",
            uncertainty_json={**(proposal.uncertainty_json or {}), "correction_grounding": "original_message_or_explicit_context"},
            source_conversation_id=proposal.source_conversation_id,
            source_message_id=proposal.source_message_id,
            candidate_index=proposal.candidate_index,
            proposal_version=next_version,
            status="pending_authorization",
        )
        db.add(corrected_proposal)
        db.add(AIOutputLCRDecision(
            id=str(uuid.uuid4()), proposal_id=proposal.id, person_id=person_id,
            reviewer_caregiver_id=caregiver_id, decision="corrected",
            rationale=corrected, clarification_request=context or None, created_at=now,
        ))
    else:
        accepted_value = (original.get("asserted_value") or "").strip()
        correction_context = (original.get("correction_context") or "").strip()
        if not accepted_value or (
            accepted_value not in source_message.content
            and (not correction_context or accepted_value not in correction_context)
        ):
            raise HTTPException(status_code=422, detail="The accepted statement is not grounded in the original message or recorded correction context")
        existing_assertion = db.query(CareAssertion).filter_by(source_proposal_id=proposal.id).first()
        if existing_assertion is None:
            assertion = create_assertion(
                db,
                CareAssertionCreate(
                    person_id=person_id, subject_type="person", subject_id=person_id,
                    field="care_observation", assertion_kind="time_bound_observation",
                    asserted_value=accepted_value,
                    source_label="Caregiver-reviewed Companion conversation",
                    source_text=source_quote + (("\nCaregiver-supplied correction context: " + correction_context) if correction_context else ""),
                    source_conversation_id=session.id, source_message_id=source_message.id,
                    source_proposal_id=proposal.id, event_time_text=original.get("event_time_text"),
                    evidence_ids=[],
                    observed_at=_parse_explicit_event_time(original.get("event_time_text")),
                    created_by_caregiver_id=caregiver_id,
                    updated_by_caregiver_id=caregiver_id,
                ),
                commit=False,
            )
            # This is the caregiver's own exact report, not an AI interpretation.
            # Keep it reported even though the review proposal provides lineage.
            assertion.epistemic_state = "reported"
            assertion.assertion_status = "caregiver_reviewed"
            raw_behavioural_context = original.get("behavioral_context")
            allowed_behavioural_context = {
                "preceding_activity", "environment", "noise", "lighting", "temperature",
                "location", "people_present", "caregiver_approach", "communication",
                "routine_change", "intervention", "outcome", "possible_discomfort",
                "duration", "intensity", "caregiver_impact", "supervision_requirement", "care_task_difficulty",
            }
            source_quoted_context = {
                key: value.strip()[:240]
                for key, value in (raw_behavioural_context.items() if isinstance(raw_behavioural_context, dict) else [])
                if key in allowed_behavioural_context
                and isinstance(value, str)
                and value.strip()
                and value.strip() in source_quote
            }
            if source_quoted_context:
                existing_context = assertion.source_context if isinstance(assertion.source_context, dict) else {}
                assertion.source_context = {
                    **existing_context,
                    "behavioral_context": source_quoted_context,
                    "behavioral_context_status": "caregiver_reported_source_quoted",
                }
            assertion_id = assertion.id
        else:
            expected_source_text = source_quote + (("\nCaregiver-supplied correction context: " + correction_context) if correction_context else "")
            if (
                existing_assertion.asserted_value != accepted_value
                or existing_assertion.source_text != expected_source_text
                or existing_assertion.source_message_id != source_message.id
                or existing_assertion.source_conversation_id != session.id
            ):
                raise HTTPException(status_code=409, detail="An existing care-record assertion differs from this proposal; it was not overwritten")
            assertion_id = existing_assertion.id
        proposal.status = "accepted"
        db.add(AIOutputLCRDecision(
            id=str(uuid.uuid4()), proposal_id=proposal.id, person_id=person_id,
            reviewer_caregiver_id=caregiver_id, decision="accepted",
            rationale="Caregiver explicitly accepted this source-attributed report into the LCR; acceptance is not independent clinical verification.",
            resulting_lcr_revision_id=assertion_id, created_at=now,
        ))

    db.add(proposal)
    cuaf_interaction_id = original.get("cuaf_interaction_id")
    if cuaf_interaction_id:
        cuaf_interaction_row = db.query(CuafInteraction).filter(
            CuafInteraction.id == cuaf_interaction_id,
            CuafInteraction.person_id == person_id,
            CuafInteraction.caregiver_id == caregiver_id,
        ).with_for_update().first()
        if cuaf_interaction_row is None or cuaf_interaction_row.state != "understood_confirmed":
            raise HTTPException(status_code=409, detail="The caregiver understanding confirmation is no longer valid.")
        db.add(CuafAuditEvent(
            person_id=person_id, caregiver_id=caregiver_id,
            interaction_id=cuaf_interaction_id,
            event_type="companion.care_report_authorization",
            outcome={"accept": "approved", "reject": "rejected", "withdraw": "withdrawn", "correct": "correction_requested"}[decision],
            policy_version="cuaf.v1",
            details={"companion_proposal_id": proposal.id, "decision": decision},
        ))
    change_intelligence_status = "not_required"
    execution = None
    if decision == "accept":
        # The original user message is the persisted Companion source. Verify
        # its conversation/person scope before reconciling the accepted claim.
        try:
            execution = execute_care_continuity_reconciliation(
                db,
                person_id,
                workflow="companion_care_update_review",
                source_caregiver_id=caregiver_id,
                source_message_id=source_message.id,
                source_conversation_id=session.id,
            )
            change_intelligence_status = (
                "degraded" if execution.get("lifecycle_status") == "degraded_in_caller_transaction"
                else "available"
            )
        except Exception as exc:
            db.rollback()
            raise HTTPException(
                status_code=503,
                detail="Care-continuity reconciliation failed; the Companion review was not committed. Retry the review.",
            ) from exc
    if decision == "accept" and cuaf_action_row is not None:
        db.flush()
        persisted_assertion = db.query(CareAssertion.id).filter(
            CareAssertion.id == assertion_id,
            CareAssertion.person_id == person_id,
        ).first()
        if persisted_assertion is None:
            raise HTTPException(status_code=503, detail="The approved care report could not be verified in the Care Record.")
        approved_authorization = db.query(CuafAuthorization).filter(
            CuafAuthorization.proposal_id == cuaf_action_row.id,
            CuafAuthorization.person_id == person_id,
            CuafAuthorization.caregiver_id == caregiver_id,
            CuafAuthorization.decision == "approved",
        ).order_by(CuafAuthorization.decision_version.desc()).first()
        if approved_authorization is None:
            raise HTTPException(status_code=403, detail="The action has no matching explicit authorization.")
        cuaf_execution = execute_approved_action(
            db, proposal=cuaf_action_row,
            authorization=approved_authorization,
            person_id=person_id, caregiver_id=caregiver_id,
            idempotency_key="companion-care-report-execution:" + str(source_message.id) + ":" + str(proposal.proposal_version),
            handler=lambda approved_payload: _verify_caregiver_authored_result(
                db, operation="lcr.assertion.create", person_id=person_id,
                caregiver_id=caregiver_id, payload=approved_payload,
                result={"assertion_id": assertion_id},
            ),
        )
        if cuaf_execution.status != "verified":
            raise HTTPException(status_code=503, detail="The approved action did not reach verified completion.")

    try:
        db.commit()
    except Exception as exc:
        db.rollback()
        logger.exception("Companion care-update review transaction failed")
        raise HTTPException(
            status_code=503,
            detail="Your review could not be saved. No Care Record change is confirmed; please retry.",
        ) from exc
    if execution is not None:
        execution["stages"]["transaction"] = "committed"
        if execution.get("lifecycle_status") == "completed_in_caller_transaction":
            execution["stages"]["reconciliation"] = "committed"
    db.refresh(proposal)
    if corrected_proposal is not None:
        db.refresh(corrected_proposal)
    return {
        "proposal": _proposal_json(proposal),
        "corrected_proposal": _proposal_json(corrected_proposal) if corrected_proposal else None,
        "status": proposal.status,
        "decision": decision,
        "assertion_id": assertion_id,
        "written_to_lcr": bool(assertion_id),
        "change_intelligence_status": change_intelligence_status,
        "care_continuity_execution": execution,
        "idempotent_replay": False,
    }
