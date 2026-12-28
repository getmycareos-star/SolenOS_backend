"""Person-scoped appointment workflow persistence.

The workspace stores caregiver-entered notes and follow-up metadata separately from
canonical LCR facts. It never promotes a note to a verified clinical fact.
"""
import hashlib
import json
import logging
import re
import uuid
from datetime import datetime, timezone, timedelta
from typing import Any, Optional

from pydantic import BaseModel, Field
from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy.orm import Session
from sqlalchemy import text, inspect, case, or_
from sqlalchemy.exc import IntegrityError, SQLAlchemyError

from app.core.database import get_db
from app.core.session_cookies import require_request_session_token
from app.models.cuaf import CuafAuditEvent
from app.services.cuaf import CUAF_POLICY_VERSION, record_caregiver_authored_operation
from app.core.uncertainty_enums import Priority
from app.api.document_intelligence import (
    _is_paginated_pdf,
    _persisted_unprocessed_pages,
    _unreadable_page_numbers,
    _verified_pdf_page_count,
)
from app.services.caregiver_permissions import require_caregiver_permission
from app.models.anonymous_session import AnonymousSession
from app.models.time_location import Appointment
from app.models.care import CareEvent, Correction, Evidence
from app.models.collaboration import EvidenceUpload
from app.models.capture_analysis import CaptureAnalysis
from app.models.care_continuity import EvidenceSourceRelationship, EvidenceFreshnessAssessment, EvidenceFreshnessPolicy, EvidenceReviewRecord, EvidenceClaimAssessment, EvidenceCompletenessAssessment, CareAssertion, CareStateRevision, CareRecordRelationship
from app.models.ai_output_governance import AIOutputLCRProposal, AIOutputLCRDecision
from app.models.uncertainty import Contradiction, OpenQuestion
from app.models.appointment_workspace import AppointmentWorkspaceRecord, AppointmentWorkspaceRevision
from app.models.open_loop import OpenLoopRecord, OpenLoopOccurrence
from app.models.open_
…[1 chars truncated — re-run with head/grep/tail for full output]…
rkspace",
                    "source_record_id": record_id,
                    "source_record_version": revision_number,
                    "source_proposal_id": proposal.id,
                    "source_evidence_id": source_evidence.id,
                    "medication_name": original.get("matched_lcr_medication_name"),
                    "existing_medication_status": original.get("matched_lcr_medication_status") or "unknown",
                    "source_quote": source_quote,
                    "reported_change_fields": list(original.get("reported_change_fields") or []),
                    "interpretation": "caregiver_reported_appointment_change_requires_professional_confirmation",
                }]
                question_evidence_ids = list(dict.fromkeys([
                    str(source_evidence.id),
                    *(str(value) for value in (status_claim.evidence_ids or [])),
                ]))
                existing_question = db.query(OpenQuestion).filter(
                    OpenQuestion.person_id == person_id,
                    OpenQuestion.subject_type == "medication",
                    OpenQuestion.subject_id == medication_id,
                    OpenQuestion.intended_answerer_role == "professional",
                    OpenQuestion.status == "open",
                ).with_for_update().first()
                if existing_question is None:
                    existing_question = OpenQuestion(
                        person_id=person_id,
                        question=(
                            f"The appointment notes report a change to {original.get('matched_lcr_medication_name')}. "
                            "Please confirm the current instructions with the prescribing professional or pharmacist "
                            "before changing or administering this medicine. SolenOS has not changed the medication record."
                        ),
                        subject_type="medication",
                        subject_id=medication_id,
                        claim_id=status_claim.id,
                        intended_answerer_role="professional",
                        intended_answerer_label="Prescribing professional or pharmacist",
                        necessity="necessary",
                        necessity_rationale=(
                            "A caregiver-approved appointment report describes a medication change. "
                            "The current instruction needs professional confirmation before anyone acts on it."
                        ),
                        status="open",
                        priority=Priority.HIGH,
                        evidence_ids=question_evidence_ids,
                        context=question_context,
                        created_by_caregiver_id=caregiver_id,
                    )
                    db.add(existing_question)
                else:
                    existing_question.evidence_ids = list(dict.fromkeys([
                        *(str(value) for value in (existing_question.evidence_ids or [])),
                        *question_evidence_ids,
                    ]))
                    existing_context = list(existing_question.context or [])
                    if not any(
                        isinstance(item, dict) and item.get("source_proposal_id") == proposal.id
                        for item in existing_context
                    ):
                        existing_context.extend(question_context)
                        existing_question.context = existing_context
                db.flush()
                original["professional_confirmation_question_id"] = str(existing_question.id)
                proposal.proposed_change_json = original

        assertion_id = assertion.id
        proposal.status = "accepted"
        db.add(AIOutputLCRDecision(
            id=str(uuid.uuid4()), proposal_id=proposal.id, person_id=person_id,
            reviewer_caregiver_id=caregiver_id, decision="accepted",
            rationale="Caregiver explicitly accepted a source-attributed appointment report. This is not independent clinical verification.",
            resulting_lcr_revision_id=assertion_id,
            created_at=now,
        ))

    reconciliation_receipt = None
    try:
        if decision == "accept":
            reconciliation_receipt = execute_care_continuity_reconciliation(
                db,
                person_id,
                workflow="appointment_outcome_review",
                source_caregiver_id=revision.changed_by_caregiver_id,
                source_assertion_id=assertion_id,
                source_appointment_workspace_id=record.id,
                source_appointment_workspace_revision_id=revision.id,
            )
        if decision == "accept" and assertion_id:
            # Re-attach the source assertion after the shared reconciliation
            # pass and verify it remains in this caller-owned transaction.
            db.flush()
            persisted_assertion = db.query(CareAssertion.id).filter(
                CareAssertion.id == assertion_id,
                CareAssertion.person_id == person_id,
            ).first()
            if persisted_assertion is None:
                raise RuntimeError("Accepted appointment assertion was not retained by reconciliation")
            governed_appointment_acceptance = record_caregiver_authored_operation(
                db, person_id=person_id, caregiver_id=caregiver_id,
                channel="appointments", intent="approve_appointment_outcome_report",
                operation="lcr.assertion.create",
                source_text="Caregiver reviewed and approved this appointment outcome report for the Care Record.",
                payload=cuaf_appointment_payload,
                idempotency_key=cuaf_appointment_idempotency,
                result={"assertion_id": assertion_id, "source_evidence_id": cuaf_appointment_payload["source_evidence_id"]},
                context_status="retrieved_partial", execute_now=True,
            )
            if not governed_appointment_acceptance.get("execution") or governed_appointment_acceptance["execution"].status != "verified":
                raise RuntimeError("CUAF did not verify the accepted appointment outcome assertion")
        db.add(proposal)
        db.commit()
    except Exception as exc:
        db.rollback()
        logger.exception(
            "Appointment outcome review and care-record reassessment could not be committed"
        )
        raise HTTPException(
            status_code=503,
            detail="The appointment outcome review could not be saved with its care-record reassessment. Retry after refreshing.",
        ) from exc
    if reconciliation_receipt is not None:
        reconciliation_receipt["stages"]["reconciliation"] = "committed"
    db.refresh(proposal)
    if corrected_proposal is not None:
        db.refresh(corrected_proposal)
    return {
        "proposal": _appointment_proposal_json(proposal),
        "corrected_proposal": _appointment_proposal_json(corrected_proposal) if corrected_proposal else None,
        "decision": decision,
        "assertion_id": assertion_id,
        "written_to_lcr": bool(assertion_id),
        "reconciliation": reconciliation_receipt,
        "idempotent_replay": False,
    }


@router.get("/{record_id}")
def get_appointment_workspace(record_id: str, request: Request, db: Session = Depends(get_db)):
    person_id, caregiver_id = _scope(request, db)
    _require_appointment_permission(request, db, person_id, caregiver_id, "view_lcr", read_only=True)
    row = db.query(AppointmentWorkspaceRecord).filter(
        AppointmentWorkspaceRecord.id == record_id,
        AppointmentWorkspaceRecord.person_id == person_id,
    ).first()
    if row is None:
        raise HTTPException(status_code=404, detail="Appointment workspace not found")
    return _record_out(row, db)


@router.patch("/{record_id}")
def update_appointment_workspace(record_id: str, payload: AppointmentWorkspaceUpdate, request: Request, db: Session = Depends(get_db)):
    person_id, caregiver_id = _scope(request, db)
    _require_appointment_permission(request, db, person_id, caregiver_id, "add_evidence", read_only=False)
    validate_healthcare_interaction_payload(payload.payload)
    validate_healthcare_interaction_evidence_references(db, person_id, payload.payload)
    if len(json.dumps(payload.payload, ensure_ascii=False, default=str)) > 100_000:
        raise HTTPException(status_code=413, detail="Appointment workspace payload exceeds 100 KB")
    row = db.query(AppointmentWorkspaceRecord).filter(
        AppointmentWorkspaceRecord.id == record_id,
        AppointmentWorkspaceRecord.person_id == person_id,
    ).with_for_update().first()
    if row is None:
        raise HTTPException(status_code=404, detail="Appointment workspace not found")
    update_fingerprint = _request_fingerprint({
        "expected_version": payload.expected_version,
        "status": payload.status,
        "payload": payload.payload,
        "change_reason": payload.change_reason,
    })
    if payload.idempotency_key:
        prior_revision = db.query(AppointmentWorkspaceRevision).filter(
            AppointmentWorkspaceRevision.record_id == row.id,
            AppointmentWorkspaceRevision.changed_by_caregiver_id == caregiver_id,
            AppointmentWorkspaceRevision.idempotency_key == payload.idempotency_key,
        ).first()
        if prior_revision is not None:
            if prior_revision.idempotency_request_sha256 == update_fingerprint:
                return _record_out(row, db)
            raise HTTPException(status_code=409, detail="This save key was already used for different appointment information")

    pending_dependency_review = has_unresolved_care_dependency_reassessment(
        db,
        person_id=person_id,
        dependent_type="appointment_workspace_record",
        dependent_id=row.id,
    )
    if pending_dependency_review and payload.dependency_review_acknowledged is not True:
        raise HTTPException(
            status_code=409,
            detail="This appointment workspace was invalidated by a care correction. Review the corrected information and explicitly acknowledge that review before saving a new revision.",
        )
    if row.version_number != payload.expected_version:
        raise HTTPException(status_code=409, detail={
            "code": "appointment_workspace_version_conflict",
            "expected_version": payload.expected_version,
            "current_version": row.version_number,
            "message": "This workspace changed elsewhere. Reload before saving to avoid overwriting newer notes.",
        })
    if payload.status is not None and payload.status not in _ALLOWED_STATUS_TRANSITIONS.get(row.status, set()):
        raise HTTPException(status_code=409, detail={
            "code": "invalid_appointment_workspace_transition",
            "current_status": row.status,
            "requested_status": payload.status,
            "allowed_statuses": sorted(_ALLOWED_STATUS_TRANSITIONS.get(row.status, set())),
        })
    next_version = row.version_number + 1
    row.payload = payload.payload
    if payload.status is not None:
        row.status = payload.status
    row.version_number = next_version
    row.updated_by_caregiver_id = caregiver_id
    row.last_revision_reason = payload.change_reason
    revision = AppointmentWorkspaceRevision(
        id=str(uuid.uuid4()), record_id=row.id, person_id=person_id,
        revision_number=next_version, payload=payload.payload,
        change_reason=payload.change_reason, changed_by_caregiver_id=caregiver_id,
        idempotency_key=payload.idempotency_key,
        idempotency_request_sha256=update_fingerprint if payload.idempotency_key else None,
    )
    db.add(revision)
    try:
        _persist_workspace_dependency_links(
            db, person_id=person_id, caregiver_id=caregiver_id,
            workspace_id=row.id, appointment_id=row.appointment_id,
            payload=payload.payload,
        )
        _sync_appointment_document_links(
            db, person_id=person_id, caregiver_id=caregiver_id, appointment_id=row.appointment_id, payload=payload.payload,
        )
        sync_appointment_followups(
            db, person_id=person_id, caregiver_id=caregiver_id,
            workspace_id=row.id, payload=payload.payload, appointment_id=row.appointment_id,
            workspace_revision_id=revision.id, workspace_revision_number=next_version,
        )
        db.flush()
        if pending_dependency_review:
            record_care_dependency_reassessment_review(
                db,
                person_id=person_id,
                dependent_type="appointment_workspace_record",
                dependent_id=row.id,
                caregiver_id=caregiver_id,
                review_outcome="reviewed_corrected",
                review_rationale=payload.change_reason,
                refresh_prerequisite_revision_vector=True,
            )
        execute_care_continuity_reconciliation(
            db, person_id, workflow="appointment_workspace_saved",
            source_caregiver_id=caregiver_id,
            source_appointment_workspace_id=row.id,
            source_appointment_workspace_revision_id=revision.id,
        )
        db.flush()
        persisted_workspace = db.query(type(row).id).filter(
            type(row).id == row.id,
            type(row).person_id == person_id,
        ).first()
        persisted_revision = db.query(type(revision).id).filter(
            type(revision).id == revision.id,
        ).first()
        if persisted_workspace is None or persisted_revision is None:
            raise HTTPException(status_code=503, detail="The appointment workspace revision could not be verified.")
        governed_workspace_save = record_caregiver_authored_operation(
            db, person_id=person_id, caregiver_id=caregiver_id,
            channel="appointments", intent="save_appointment_workspace",
            operation="appointment.workspace.save",
            source_text="Caregiver explicitly saved an appointment workspace revision.",
            payload={
                "workspace_id": row.id,
                "revision_id": revision.id,
                "revision_number": revision.revision_number,
                "status": row.status,
            },
            idempotency_key="appointment-workspace-save:" + str(revision.id),
            result={"workspace_id": row.id, "revision_id": revision.id},
            context_status="not_required", execute_now=True,
        )
        if not governed_workspace_save.get("execution") or governed_workspace_save["execution"].status != "verified":
            raise HTTPException(status_code=503, detail="CUAF could not verify the appointment workspace save.")
        db.add(CuafAuditEvent(
            person_id=person_id, caregiver_id=caregiver_id,
            event_type="appointments.workspace_save",
            outcome="saved",
            policy_version=CUAF_POLICY_VERSION,
            details={
                "workspace_id": row.id,
                "revision_id": revision.id,
                "revision_number": revision.revision_number,
                "status": row.status,
                "authorization_basis": "caregiver_submitted_save_action",
            },
        ))
        db.commit()
        db.refresh(row)
    except IntegrityError as exc:
        db.rollback()
        if payload.idempotency_key:
            prior_revision = db.query(AppointmentWorkspaceRevision).filter(
                AppointmentWorkspaceRevision.record_id == record_id,
                AppointmentWorkspaceRevision.changed_by_caregiver_id == caregiver_id,
                AppointmentWorkspaceRevision.idempotency_key == payload.idempotency_key,
            ).first()
            if prior_revision is not None and prior_revision.idempotency_request_sha256 == update_fingerprint:
                current = db.query(AppointmentWorkspaceRecord).filter(
                    AppointmentWorkspaceRecord.id == record_id,
                    AppointmentWorkspaceRecord.person_id == person_id,
                ).first()
                if current is not None:
                    return _record_out(current, db)
            if prior_revision is not None:
                raise HTTPException(status_code=409, detail="This save key was already used for different appointment information") from exc
        raise HTTPException(status_code=503, detail="Appointment workspace update could not be persisted") from exc
    except HTTPException:
        db.rollback()
        raise
    except Exception as exc:
        db.rollback()
        raise HTTPException(status_code=503, detail="Appointment workspace update could not be persisted") from exc
    return _record_out(row, db)


@router.get("/{record_id}/revisions")
def list_appointment_workspace_revisions(record_id: str, request: Request, db: Session = Depends(get_db)):
    person_id, caregiver_id = _scope(request, db)
    _require_appointment_permission(request, db, person_id, caregiver_id, "view_lcr", read_only=True)
    row = db.query(AppointmentWorkspaceRecord.id).filter(
        AppointmentWorkspaceRecord.id == record_id,
        AppointmentWorkspaceRecord.person_id == person_id,
    ).first()
    if row is None:
        raise HTTPException(status_code=404, detail="Appointment workspace not found")
    revisions = db.query(AppointmentWorkspaceRevision).filter(
        AppointmentWorkspaceRevision.record_id == record_id,
        AppointmentWorkspaceRevision.person_id == person_id,
    ).order_by(AppointmentWorkspaceRevision.revision_number.asc()).all()
    return {"items": [{
        "id": item.id, "record_id": item.record_id, "revision_number": item.revision_number,
        "payload": item.payload, "change_reason": item.change_reason,
        "changed_at": item.changed_at, "changed_by_caregiver_id": item.changed_by_caregiver_id,
    } for item in revisions]}
