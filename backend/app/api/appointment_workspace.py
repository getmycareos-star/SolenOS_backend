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
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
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
from app.models.open_loop_intelligence import OpenLoopIntelligence
from app.api.task_context_expectations import (
    _snapshot as _task_context_snapshot,
    _combined_context_refs,
    _current_context_sources,
    _supporting_evidence_state,
    _supporting_evidence_state_bulk,
    evaluate_expectations,
    _responsibility_deviations,
)
from app.schemas.appointment_workspace import AppointmentWorkspaceCreate, AppointmentWorkspaceUpdate
from app.schemas.appointment_booking import BookingStatusChange, validate_booking_transition
from app.schemas.care_continuity import CareAssertionCreate
from app.services.care_continuity import (
    create_assertion,
    has_caregiver_visible_answerer,
    has_valid_caregiver_necessity,
    prioritize_caregiver_questions,
)
from app.services.care_continuity_execution import execute_care_continuity_reconciliation, record_care_dependency_reassessment_review, has_unresolved_care_dependency_reassessment, unresolved_care_dependency_ids, care_dependency_review_state
from app.services.assertion_currentness import load_current_assertion_ids
from app.services.appointment_followup_sync import sync_appointment_followups
from app.services.healthcare_interaction_contract import (
    validate_healthcare_interaction_payload,
    validate_healthcare_interaction_evidence_references,
)
from app.services.document_access import document_evidence_predicate
from app.services.lcr_context import build_lcr_context
from app.services.cide_decision_engine import load_current_cide_decision_context

logger = logging.getLogger(__name__)

APPOINTMENT_DEPENDENCY_GATED_LCR_SOURCES = {
    "events", "evidence", "document_extractions", "evidence_observations",
    "evidence_reviews", "evidence_freshness_assessments", "evidence_completeness_assessments",
    "appointments", "assertions", "appointment_workspaces",
    "decisions", "decision_outcomes", "action_outcomes", "claim_assessments",
    "significance_assessments", "open_loop_records", "open_loop_intelligence",
    "handoffs", "timeline", "daily_intelligence", "baselines",
    "appointment_workspace_revisions", "change_analyses",
    "evidence_freshness_assessments", "evidence_completeness_assessments",
    "contradictions", "uncertainty_assessments", "information_gaps",
    "open_questions", "facts",
}


def _appointment_assertion_integrity_projection(assertion: Any, canonical: dict | None) -> dict:
    """Carry canonical LCR currentness into appointment-facing assertion context."""
    canonical = canonical if isinstance(canonical, dict) else {}
    information_status = str(canonical.get("information_status") or "").casefold()
    dependency_status = str(canonical.get("dependency_currentness") or "unknown").casefold()
    lifecycle_status = str(getattr(assertion, "assertion_status", "") or "").casefold()
    terminal = {"rejected", "superseded", "retracted", "withdrawn", "historical"}
    if lifecycle_status in terminal or information_status.startswith("historical"):
        currentness = "historical"
    elif dependency_status == "blocked" or "blocked" in information_status:
        currentness = "blocked"
    elif dependency_status == "unknown" or "unknown" in information_status:
        currentness = "unknown"
    elif dependency_status == "current":
        currentness = "current"
    else:
        currentness = "unknown"
    interpretation_limit = canonical.get("interpretation_limit")
    if not interpretation_limit and currentness != "current":
        interpretation_limit = {
            "blocked": "This assertion depends on evidence that is blocked or no longer eligible; do not use it as current appointment support.",
            "unknown": "The currentness of this assertion could not be established; do not present it as a confirmed current state.",
            "historical": "This assertion is retained as history and must not be presented as current.",
        }[currentness]
    return {
        "dependency_currentness": dependency_status,
        "information_status": canonical.get("information_status") or "assertion_dependency_currentness_unknown",
        "currentness_status": currentness,
        "interpretation_limit": interpretation_limit,
    }


router = APIRouter(prefix="/appointment-workspaces", tags=["appointment-workspace"])

_ALLOWED_STATUS_TRANSITIONS = {
    "preparation": {"preparation", "during_visit", "outcome_pending", "follow_up_pending"},
    "during_visit": {"during_visit", "outcome_pending", "follow_up_pending"},
    "outcome_pending": {"outcome_pending", "follow_up_pending", "ready_for_review"},
    "follow_up_pending": {"follow_up_pending", "ready_for_review", "closed_with_outstanding_items"},
    "ready_for_review": {"ready_for_review", "follow_up_pending", "closed_with_outstanding_items"},
    "closed_with_outstanding_items": {"closed_with_outstanding_items", "follow_up_pending"},
}


def _current_lcr_source_ids(
    lcr_sources: dict[str, Any],
    source_name: str,
    dependency_gated_sources: set[str] | frozenset[str] = APPOINTMENT_DEPENDENCY_GATED_LCR_SOURCES,
) -> set[str]:
    source = lcr_sources.get(source_name)
    if not isinstance(source, dict) or source.get("status") not in {"available", "empty"}:
        return set()
    dependency_review = source.get("dependency_review")
    if source_name in dependency_gated_sources:
        if not isinstance(dependency_review, dict) or dependency_review.get("checked") is not True:
            return set()
        if dependency_review.get("status") not in {"clear", "review_required"}:
            return set()
        if dependency_review.get("person_wide_barrier") is True:
            return set()
    elif isinstance(dependency_review, dict):
        if dependency_review.get("checked") is not True:
            return set()
        if dependency_review.get("status") == "unavailable" or dependency_review.get("person_wide_barrier") is True:
            return set()
    return {
        str(item.get("id"))
        for item in (source.get("items") or [])
        if isinstance(item, dict) and item.get("id")
    }


def _document_retrieval_complete(source_status: str, has_more: bool | None) -> bool:
    """Only a successfully queried, fully paged document source is complete.

    Partial OCR, unprocessed uploads, restricted access, failed queries, and
    truncated result sets must remain visibly incomplete in the LCR projection.
    """
    return source_status in {"available", "empty"} and has_more is False


def _request_fingerprint(value: dict) -> str:
    canonical = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()



def _appointment_medication_change_kind(source_text: str) -> str | None:
    """Recognize an asserted medication change without treating negated advice as an action."""
    value = str(source_text or "").casefold()
    negated = re.search(
        r"\b(?:not|never)\s+(?:(?:been|yet)\s+)?(?:discontinued|discontinue|discontinuing|stopped|stop|stopping|held|hold|holding|suspended|suspend|suspending)\b"
        r"|\b(?:don't|doesn't|didn't|shouldn't|mustn't|can't|cannot|won't|wouldn't|couldn't)\s+(?:ever\s+)?(?:be\s+)?(?:discontinued|discontinue|discontinuing|stopped|stop|stopping|held|hold|holding|suspended|suspend|suspending)\b"
        r"|\b(?:isn't|aren't|wasn't|weren't|hasn't|haven't|hadn't)\s+(?:(?:been|ever)\s+)?(?:discontinued|discontinue|discontinuing|stopped|stop|stopping|held|hold|holding|suspended|suspend|suspending)\b"
        r"|\b(?:was|were|is|are)\s+not\s+(?:discontinued|stopped|held|suspended)\b"
        r"|\b(?:do|does|did|should|must|may|can|will|would|could)\s+not\s+(?:be\s+)?(?:discontinued|discontinue|stopped|stop|held|hold|suspended|suspend)\b"
        r"|\bnot\s+to\s+(?:be\s+)?(?:discontinued|discontinue|stopped|stop|held|hold|suspended|suspend)\b"
        r"|\bno\s+(?:need|plan|intention|instruction|discontinuation|stoppage|hold)\b"
        r"|\bwithout\s+(?:(?:the\s+medicine|medication)\s+being\s+)?(?:discontinuation|stopping|discontinuing|holding|suspending)\b",
        value,
    )
    instruction_change = re.search(
        r"\b(?:dose|dosage|strength|route|frequency|schedule|formulation)\b.{0,50}\b(?:changed|increased|decreased|reduced|lowered|raised|adjusted)\b"
        r"|\b(?:changed|increased|decreased|reduced|lowered|raised|adjusted)\b.{0,50}\b(?:dose|dosage|strength|route|frequency|schedule|formulation)\b"
        r"|\b(?:new dose|new strength|new formulation|new prescription|new medication)\b",
        value,
    )
    if negated:
        return "medication_instruction_change_reported" if instruction_change else None
    if re.search(r"\b(?:discontinued|discontinue|discontinuing|stopped|stop|stopping)\b", value):
        return "discontinuation_reported"
    if re.search(r"\b(?:restart|restarted|resume|resumed)\b", value):
        return "restart_or_resumption_reported"
    if re.search(r"\b(?:held|hold|suspended|suspend)\b", value):
        return "temporary_hold_reported"
    if instruction_change:
        return "medication_instruction_change_reported"
    return None


def _appointment_medication_name_tokens(value: object) -> tuple[str, ...]:
    """Normalize punctuation and Unicode variants while retaining strength tokens."""
    import unicodedata

    normalized = unicodedata.normalize("NFKC", str(value or "")).casefold()
    return tuple(re.findall(r"[a-z0-9]+", normalized))


def _match_appointment_medication_records(
    source_text: str, medication_records: list[dict]
) -> tuple[str, dict | None, list[dict]]:
    """Match complete normalized names; duplicate medication records remain ambiguous."""
    source_tokens = _appointment_medication_name_tokens(source_text)
    matched: dict[str, dict] = {}
    for item in medication_records:
        if not isinstance(item, dict) or not isinstance(item.get("name"), str):
            continue
        medication_id = str(item.get("medication_id") or "").strip()
        name_tokens = _appointment_medication_name_tokens(item.get("name"))
        if not medication_id or not name_tokens or len(name_tokens) > len(source_tokens):
            continue
        width = len(name_tokens)
        if any(source_tokens[i:i + width] == name_tokens for i in range(len(source_tokens) - width + 1)):
            matched.setdefault(medication_id, item)
    matches = list(matched.values())
    if len(matches) == 1:
        status = "unique_current_medication_match" if str(matches[0].get("status") or "").casefold() == "active" else "unique_existing_medication_record_match"
        return status, matches[0], matches
    if len(matches) > 1:
        return "ambiguous_existing_medication_record_match", None, matches
    return "no_exact_reviewed_medication_record_match", None, []



def _scope(request: Request, db: Session) -> tuple[str, str]:
    token = require_request_session_token(request)
    token_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
    session = db.query(AnonymousSession).filter(
        AnonymousSession.token_hash == token_hash,
        AnonymousSession.revoked_at.is_(None),
        AnonymousSession.expires_at > datetime.now(timezone.utc),
    ).first()
    if session is None:
        raise HTTPException(status_code=401, detail="Anonymous session is invalid or expired")
    # Endpoint handlers enforce their operation-specific permission below.
    # Do not pre-require view_lcr here: document-scoped members may read the
    # explicitly permitted document/appointment context through the handler's
    # read_only permission mapping, while all writes remain separately gated.
    return str(session.person_id), str(session.caregiver_id)




def _require_appointment_permission(
    request: Request,
    db: Session,
    person_id: str,
    caregiver_id: str,
    permission: str,
    *,
    read_only: bool = False,
) -> None:
    # Appointment workspaces contain care-planning and clinical-context data;
    # they are not document storage. A documents_only grant must never inherit
    # appointment read access. Enforce the exact operation permission instead.
    require_caregiver_permission(
        db, person_id, caregiver_id, permission,
        request_id=getattr(request.state, "request_id", None),
    )


def _iso(value):
    if value is None:
        return None
    return value.isoformat() if hasattr(value, "isoformat") else str(value)

def _persist_workspace_dependency_links(
    db: Session, *, person_id: str, caregiver_id: str,
    workspace_id: str, appointment_id: str | None, payload: dict,
) -> int:
    """Append explicit workspace-to-source lineage edges without promoting notes."""
    candidates = []
    if appointment_id:
        candidates.append(("appointment", str(appointment_id), "depends_on"))

    # Match the healthcare-interaction contract exactly. Arbitrary nested
    # metadata is not a source declaration and must not create a cross-person
    # evidence edge merely because a key happens to be named evidence_ids.
    evidence_ids: set[str] = set()
    raw_attached = payload.get("attachedEvidenceIds", payload.get("attached_evidence_ids", []))
    if isinstance(raw_attached, list):
        evidence_ids.update(
            value.strip() for value in raw_attached
            if isinstance(value, str) and value.strip()
        )
    interaction = payload.get("healthcareInteraction")
    if isinstance(interaction, dict):
        source_document_id = interaction.get("source_document_id")
        if isinstance(source_document_id, str) and source_document_id.strip():
            evidence_ids.add(source_document_id.strip())
        for collection in ("recommendations", "investigations", "referrals", "discharge_instructions", "questions"):
            items = interaction.get(collection)
            if not isinstance(items, list):
                continue
            for item in items:
                if not isinstance(item, dict):
                    continue
                item_source_document_id = item.get("source_document_id")
                if isinstance(item_source_document_id, str) and item_source_document_id.strip():
                    evidence_ids.add(item_source_document_id.strip())
                item_evidence_ids = item.get("evidence_ids")
                if isinstance(item_evidence_ids, list):
                    evidence_ids.update(
                        value.strip() for value in item_evidence_ids
                        if isinstance(value, str) and value.strip()
                    )
    candidates.extend(
        ("evidence", evidence_id, "uses_as_evidence")
        for evidence_id in sorted(evidence_ids)
    )
    added = 0
    for target_type, target_id, relationship_type in candidates:
        existing = db.query(CareRecordRelationship.id).filter(
            CareRecordRelationship.person_id == person_id,
            CareRecordRelationship.source_type == "appointment_workspace_record",
            CareRecordRelationship.source_id == workspace_id,
            CareRecordRelationship.relationship_type == relationship_type,
            CareRecordRelationship.target_type == target_type,
            CareRecordRelationship.target_id == target_id,
        ).first()
        if existing is not None:
            continue
        db.add(CareRecordRelationship(
            person_id=person_id,
            source_type="appointment_workspace_record",
            source_id=workspace_id,
            relationship_type=relationship_type,
            target_type=target_type,
            target_id=target_id,
            provenance=(
                "Appointment workspace explicitly references this appointment/evidence record. "
                "This is lineage only and does not promote caregiver notes to verified facts."
            ),
            created_by_caregiver_id=caregiver_id,
        ))
        added += 1
    return added


def _evidence_ids_from_row(row) -> list[str]:
    """Read only explicit evidence references; malformed values remain unlinked."""
    values = row.get("evidence_ids") if hasattr(row, "get") else None
    if values is None and hasattr(row, "get"):
        values = row.get("source_evidence_id")
    if isinstance(values, str):
        try:
            values = json.loads(values)
        except (TypeError, ValueError):
            values = [values] if values.strip() else []
    if isinstance(values, (list, tuple, set)):
        return list(dict.fromkeys(str(value) for value in values if isinstance(value, str) and value.strip()))
    return [str(values)] if isinstance(values, str) and values.strip() else []


def _sync_appointment_document_links(
    db: Session, *, person_id: str, caregiver_id: str, appointment_id: str | None, payload: dict
) -> None:
    """Attach already-persisted, same-person document evidence to the appointment."""
    raw_ids = payload.get("attachedEvidenceIds", payload.get("attached_evidence_ids"))
    if raw_ids is None:
        return
    if not isinstance(raw_ids, list) or len(raw_ids) > 25:
        raise HTTPException(status_code=422, detail="Appointment document references must be a list of at most 25 evidence IDs")
    evidence_ids = list(dict.fromkeys(
        value.strip() for value in raw_ids
        if isinstance(value, str) and value.strip()
    ))
    if len(evidence_ids) != len(raw_ids):
        raise HTTPException(status_code=422, detail="Appointment document references must contain only non-empty evidence IDs")
    if not evidence_ids:
        return
    require_caregiver_permission(db, person_id, caregiver_id, "view_documents")
    if appointment_id is None:
        raise HTTPException(status_code=422, detail="A document can only be linked to an existing appointment record")
    appointment = db.query(Appointment).filter(
        Appointment.id == appointment_id,
        Appointment.person_id == person_id,
    ).with_for_update().first()
    if appointment is None:
        raise HTTPException(status_code=404, detail="Appointment not found for this care record")
    rows = db.query(Evidence.id).filter(
        Evidence.person_id == person_id,
        Evidence.id.in_(evidence_ids),
        Evidence.type == "document",
        (Evidence.evidence_status.is_(None)) | (Evidence.evidence_status != "deleted_by_caregiver"),
    ).all()
    found = {str(row[0]) for row in rows}
    if found != set(evidence_ids):
        raise HTTPException(status_code=422, detail="Every attached document must already exist in this care record")
    appointment.evidence_ids = list(dict.fromkeys(
        [str(value) for value in (appointment.evidence_ids or [])] + evidence_ids
    ))


def _apply_dependency_reassessment_freshness(
    freshness: dict[str, Any],
    dependency_reassessment_status: str,
) -> dict[str, Any]:
    """Prevent a correction barrier from coexisting with a current snapshot claim."""
    result = dict(freshness)
    if dependency_reassessment_status == "review_required":
        if result.get("status") != "stale":
            result.update({
                "status": "stale",
                "reason": "care_dependency_reassessment_required",
                "interpretation_limit": (
                    "A care-record correction may affect this appointment preparation, "
                    "or its dependency history could not be checked. Keep this saved "
                    "version as history; review the changed care information and rebuild "
                    "the preparation before relying on it."
                ),
            })
        result["dependency_reassessment_status"] = "review_required_or_ledger_unavailable"
    return result


def _record_out(record: AppointmentWorkspaceRecord, db: Session | None = None) -> dict:
    """Serialize a workspace and fail closed when its care context may have changed.

    Workspace revisions are immutable snapshots. A later person-scoped care-state
    revision does not prove that a referenced source changed, but it does mean the
    preparation cannot safely be represented as current without dependency-level
    recomputation. The conservative status prevents stale visit context from being
    silently presented as fresh.
    """
    freshness = {
        "status": "unknown",
        "checked_at": datetime.now(timezone.utc).isoformat(),
        "basis": "care_state_revision_watermark",
        "interpretation_limit": "The workspace is an immutable caregiver-authored snapshot. Currentness cannot be confirmed when the care-state revision history is unavailable.",
    }
    if db is not None:
        try:
            if record.updated_at is None:
                freshness["reason"] = "workspace_update_time_unavailable"
            else:
                appointment_unavailable = False
                if record.appointment_id:
                    appointment = db.query(Appointment).filter(
                        Appointment.id == record.appointment_id,
                        Appointment.person_id == record.person_id,
                    ).first()
                    if appointment is None:
                        appointment_unavailable = True
                        freshness.update({
                            "status": "unknown",
                            "reason": "linked_appointment_unavailable",
                            "interpretation_limit": "The linked appointment could not be revalidated. Treat this preparation as historical until the appointment record is available.",
                        })
                    else:
                        appointment_changed_at = appointment.updated_at or appointment.created_at
                        if appointment_changed_at:
                            changed, saved = appointment_changed_at, record.updated_at
                            if changed.tzinfo is None and saved.tzinfo is not None:
                                changed = changed.replace(tzinfo=saved.tzinfo)
                            elif saved.tzinfo is None and changed.tzinfo is not None:
                                saved = saved.replace(tzinfo=changed.tzinfo)
                            if changed > saved:
                                freshness.update({
                                    "status": "stale",
                                    "appointment_changed_at": _iso(appointment_changed_at),
                                    "reason": "appointment_changed_after_workspace_save",
                                    "interpretation_limit": "The linked appointment changed after this preparation was saved. Review the appointment details before relying on this snapshot.",
                                })
                if not appointment_unavailable and freshness["status"] != "stale":
                    if not inspect(db.get_bind()).has_table("care_state_revisions"):
                        freshness["reason"] = "care_state_revision_history_unavailable"
                    else:
                        with db.begin_nested():
                            latest = db.query(CareStateRevision.changed_at).filter(
                                CareStateRevision.person_id == record.person_id,
                                CareStateRevision.changed_at > record.updated_at,
                            ).order_by(CareStateRevision.changed_at.desc()).first()
                        if latest:
                            freshness.update({
                                "status": "stale",
                                "latest_care_change_at": _iso(latest[0]),
                                "reason": "care_record_changed_after_workspace_save",
                                "interpretation_limit": "At least one care-state record changed after this workspace was saved. The workspace remains available as historical context but must be reviewed before relying on it as current.",
                            })
                        else:
                            freshness.update({
                                "status": "current",
                                "latest_care_change_at": None,
                                "reason": None,
                                "interpretation_limit": "No later linked appointment update or person-scoped care-state revision was found. This watermark check does not replace exact source-dependency verification.",
                            })
        except Exception:
            logger.exception("Appointment workspace freshness check failed")
            freshness["reason"] = "care_state_freshness_check_failed"
    dependency_reassessment_status = (
        "not_checked" if db is None else
        "review_required" if has_unresolved_care_dependency_reassessment(
            db,
            person_id=record.person_id,
            dependent_type="appointment_workspace_record",
            dependent_id=record.id,
        ) else "no_pending_reassessment"
    )
    freshness = _apply_dependency_reassessment_freshness(
        freshness, dependency_reassessment_status,
    )
    return {
        "id": record.id,
        "appointment_id": record.appointment_id,
        "dependency_reassessment_status": dependency_reassessment_status,
        "status": record.status,
        "version_number": record.version_number,
        "payload": record.payload,
        "created_at": record.created_at,
        "updated_at": record.updated_at,
        "source_freshness": freshness,
    }


@router.get("")
def list_appointment_workspaces(request: Request, db: Session = Depends(get_db)):
    person_id, caregiver_id = _scope(request, db)
    _require_appointment_permission(request, db, person_id, caregiver_id, "view_lcr", read_only=True)
    rows = db.query(AppointmentWorkspaceRecord).filter(
        AppointmentWorkspaceRecord.person_id == person_id
    ).order_by(AppointmentWorkspaceRecord.updated_at.desc()).limit(50).all()
    return {"items": [_record_out(row, db) for row in rows], "limit": 50}


@router.post("", status_code=201)
def create_appointment_workspace(payload: AppointmentWorkspaceCreate, request: Request, db: Session = Depends(get_db)):
    person_id, caregiver_id = _scope(request, db)
    _require_appointment_permission(request, db, person_id, caregiver_id, "add_evidence", read_only=False)
    validate_healthcare_interaction_payload(payload.payload)
    validate_healthcare_interaction_evidence_references(db, person_id, payload.payload)
    if len(json.dumps(payload.payload, ensure_ascii=False, default=str)) > 100_000:
        raise HTTPException(status_code=413, detail="Appointment workspace payload exceeds 100 KB")
    if payload.appointment_id:
        appointment = db.query(Appointment).filter(
            Appointment.id == payload.appointment_id,
            Appointment.person_id == person_id,
        ).first()
        if appointment is None:
            raise HTTPException(status_code=404, detail="Appointment not found for this care record")
    request_fingerprint = _request_fingerprint({
        "appointment_id": payload.appointment_id,
        "status": payload.status,
        "payload": payload.payload,
        "change_reason": payload.change_reason,
        "dependency_review_acknowledged": payload.dependency_review_acknowledged,
    })
    if payload.idempotency_key:
        existing = db.query(AppointmentWorkspaceRecord).filter(
            AppointmentWorkspaceRecord.person_id == person_id,
            AppointmentWorkspaceRecord.created_by_caregiver_id == caregiver_id,
            AppointmentWorkspaceRecord.idempotency_key == payload.idempotency_key,
        ).first()
        if existing is not None:
            if existing.idempotency_request_sha256 == request_fingerprint:
                return _record_out(existing, db)
            raise HTTPException(status_code=409, detail="This save key was already used for different appointment information")

    row = AppointmentWorkspaceRecord(
        id=str(uuid.uuid4()),
        person_id=person_id,
        appointment_id=payload.appointment_id,
        created_by_caregiver_id=caregiver_id,
        updated_by_caregiver_id=caregiver_id,
        status=payload.status,
        version_number=1,
        payload=payload.payload,
        last_revision_reason=payload.change_reason,
        idempotency_key=payload.idempotency_key,
        idempotency_request_sha256=request_fingerprint if payload.idempotency_key else None,
    )
    revision = AppointmentWorkspaceRevision(
        id=str(uuid.uuid4()), record_id=row.id, person_id=person_id,
        revision_number=1, payload=payload.payload,
        change_reason=payload.change_reason, changed_by_caregiver_id=caregiver_id,
        idempotency_key=payload.idempotency_key,
        idempotency_request_sha256=request_fingerprint if payload.idempotency_key else None,
    )
    workspace_action_payload = {
        "workspace_id": row.id,
        "revision_id": revision.id,
        "revision_number": revision.revision_number,
        "status": row.status,
    }
    workspace_action_key = "appointment-workspace-save:" + str(revision.id)
    workspace_action_source = "Caregiver explicitly saved an appointment workspace revision."
    record_caregiver_authored_operation(
        db, person_id=person_id, caregiver_id=caregiver_id,
        channel="appointments", intent="save_appointment_workspace",
        operation="appointment.workspace.save",
        source_text=workspace_action_source,
        payload=workspace_action_payload,
        idempotency_key=workspace_action_key,
        context_status="not_required", execute_now=False,
    )
    db.add(row)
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
            workspace_revision_id=revision.id, workspace_revision_number=revision.revision_number,
        )
        db.flush()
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
            source_text=workspace_action_source,
            payload=workspace_action_payload,
            idempotency_key=workspace_action_key,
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
            existing = db.query(AppointmentWorkspaceRecord).filter(
                AppointmentWorkspaceRecord.person_id == person_id,
                AppointmentWorkspaceRecord.created_by_caregiver_id == caregiver_id,
                AppointmentWorkspaceRecord.idempotency_key == payload.idempotency_key,
            ).first()
            if existing is not None and existing.idempotency_request_sha256 == request_fingerprint:
                return _record_out(existing, db)
            if existing is not None:
                raise HTTPException(status_code=409, detail="This save key was already used for different appointment information") from exc
        raise HTTPException(status_code=503, detail="Appointment workspace could not be persisted") from exc
    except HTTPException:
        db.rollback()
        raise
    except Exception as exc:
        db.rollback()
        raise HTTPException(status_code=503, detail="Appointment workspace could not be persisted") from exc
    return _record_out(row, db)



@router.post("/ensure-upcoming", status_code=200)
def ensure_upcoming_appointment_workspace(request: Request, db: Session = Depends(get_db)):
    """Create the preparation workspace for the next already-scheduled visit.

    This is an internal continuity workspace, not an external booking. It is
    generated from an existing person-scoped appointment and requires no form.
    Repeated calls return the same workspace.
    """
    person_id, caregiver_id = _scope(request, db)
    _require_appointment_permission(
        request, db, person_id, caregiver_id, "view_lcr", read_only=True
    )
    now = datetime.now(timezone.utc)
    appointment = db.query(Appointment).filter(
        Appointment.person_id == person_id,
        Appointment.status.in_(["scheduled", "upcoming", "today", "rescheduled"]),
        Appointment.booking_status != "cancelled",
        Appointment.scheduled_at.is_not(None),
        Appointment.scheduled_at >= now,
    ).order_by(Appointment.scheduled_at.asc()).with_for_update().first()
    appointment_date_unknown = False
    appointment_date_only = False
    if appointment is None:
        appointment = db.query(Appointment).filter(
            Appointment.person_id == person_id,
            Appointment.status.in_(["scheduled", "upcoming", "today", "rescheduled"]),
            Appointment.booking_status != "cancelled",
            Appointment.time_precision == "date_only",
            Appointment.scheduled_date >= now.date(),
        ).order_by(Appointment.scheduled_date.asc(), Appointment.updated_at.desc()).with_for_update().first()
        appointment_date_only = appointment is not None
    if appointment is None:
        # Preserve an already-recorded appointment whose date is unknown.
        # This creates a preparation workspace only; it never invents a date.
        appointment = db.query(Appointment).filter(
            Appointment.person_id == person_id,
            Appointment.status.in_(["date_unknown", "scheduled", "upcoming", "rescheduled"]),
            Appointment.booking_status != "cancelled",
            Appointment.scheduled_at.is_(None),
            Appointment.scheduled_date.is_(None),
        ).order_by(Appointment.updated_at.desc(), Appointment.created_at.desc()).with_for_update().first()
        appointment_date_unknown = appointment is not None
    if appointment is None:
        return {
            "created": False,
            "reason": "no_appointment_information",
            "workspace": None,
        }

    existing = db.query(AppointmentWorkspaceRecord).filter(
        AppointmentWorkspaceRecord.person_id == person_id,
        AppointmentWorkspaceRecord.appointment_id == appointment.id,
    ).order_by(AppointmentWorkspaceRecord.created_at.asc()).first()
    if existing is not None:
        return {"created": False, "reason": "workspace_already_exists", "workspace": _record_out(existing, db)}

    # This creates an empty system-managed preparation workspace, not an LCR
    # evidence record or caregiver report. view_lcr is sufficient.
    payload = {
        "captureStage": "prepare",
        "caregiverReport": "",
        "generatedBy": "solenos_appointment_continuity",
        "generationReason": (
            "appointment_date_unknown" if appointment_date_unknown
            else "existing_date_only_appointment" if appointment_date_only
            else "existing_scheduled_appointment"
        ),
    }
    row = AppointmentWorkspaceRecord(
        id=str(uuid.uuid4()),
        person_id=person_id,
        appointment_id=appointment.id,
        created_by_caregiver_id=caregiver_id,
        updated_by_caregiver_id=caregiver_id,
        status="preparation",
        version_number=1,
        payload=payload,
        last_revision_reason=(
            "Automatically prepared for an existing appointment with no recorded date"
            if appointment_date_unknown
            else "Automatically prepared for a date-only appointment; time not recorded"
            if appointment_date_only
            else "Automatically prepared for an existing scheduled appointment"
        ),
        idempotency_key=f"auto-upcoming:{appointment.id}",
        idempotency_request_sha256=_request_fingerprint({
            "appointment_id": appointment.id,
            "status": "preparation",
            "payload": payload,
            "generation": "solenos_appointment_continuity",
            "appointment_date_state": (
                "unknown" if appointment_date_unknown
                else "date_only" if appointment_date_only
                else "exact"
            ),
        }),
    )
    revision = AppointmentWorkspaceRevision(
        id=str(uuid.uuid4()),
        record_id=row.id,
        person_id=person_id,
        revision_number=1,
        payload=payload,
        change_reason=(
            "Automatically prepared for an existing appointment with no recorded date"
            if appointment_date_unknown
            else "Automatically prepared for a date-only appointment; time not recorded"
            if appointment_date_only
            else "Automatically prepared for an existing scheduled appointment"
        ),
        changed_by_caregiver_id=caregiver_id,
        idempotency_key=f"auto-upcoming:{appointment.id}",
        idempotency_request_sha256=row.idempotency_request_sha256,
    )
    try:
        db.add(row)
        db.add(revision)
        db.commit()
        db.refresh(row)
    except IntegrityError:
        db.rollback()
        existing = db.query(AppointmentWorkspaceRecord).filter(
            AppointmentWorkspaceRecord.person_id == person_id,
            AppointmentWorkspaceRecord.appointment_id == appointment.id,
        ).order_by(AppointmentWorkspaceRecord.created_at.asc()).first()
        if existing is None:
            raise HTTPException(status_code=503, detail="Appointment preparation could not be saved")
        return {"created": False, "reason": "workspace_already_exists", "workspace": _record_out(existing, db)}
    except Exception as exc:
        db.rollback()
        logger.exception("Automatic appointment workspace creation failed")
        raise HTTPException(status_code=503, detail="Appointment preparation could not be saved") from exc

    return {
        "created": True,
        "reason": (
            "prepared_for_existing_appointment_date_unknown" if appointment_date_unknown
            else "prepared_for_existing_date_only_appointment" if appointment_date_only
            else "prepared_for_existing_appointment"
        ),
        "workspace": _record_out(row, db),
    }


def _apply_lcr_event_correction_lineage(event_items: list[dict], lcr_context: dict) -> list[dict]:
    """Carry canonical LCR correction state into the legacy appointment event list.

    A direct event query is retained for older UI consumers, but it is not
    allowed to imply currentness independently of the correction-aware LCR.
    Events absent from that projection are preserved as history with unknown
    currentness rather than silently treated as current.
    """
    sources = lcr_context.get("sources") if isinstance(lcr_context, dict) else {}
    sources = sources if isinstance(sources, dict) else {}
    event_source = sources.get("events") if isinstance(sources.get("events"), dict) else {}
    canonical_items = event_source.get("items") if isinstance(event_source.get("items"), list) else []
    canonical_by_id = {
        str(item.get("id")): item for item in canonical_items
        if isinstance(item, dict) and item.get("id")
    }
    for event in event_items:
        canonical = canonical_by_id.get(str(event.get("source_id") or ""))
        if canonical is None:
            event["correction_lineage_status"] = "failed"
            event["information_status"] = "event_currentness_unknown"
            event["interpretation_limit"] = (
                "The current Living Care Record projection did not confirm this event's correction history. "
                "Keep it as history; do not present it as the latest account."
            )
            continue
        event["correction_lineage_status"] = canonical.get("correction_lineage_status", "failed")
        event["information_status"] = canonical.get("information_status", "event_currentness_unknown")
        event["interpretation_limit"] = canonical.get(
            "interpretation_limit",
            "The event's currentness could not be established from the Living Care Record.",
        )
        event["corrections"] = canonical.get("superseded_by_corrections", [])
        event["pending_corrections"] = canonical.get("pending_corrections", [])
    return event_items


@router.get("/preparation-brief")
def get_appointment_preparation_brief(request: Request, window_days: int = 90, db: Session = Depends(get_db)):
    """Return a bounded, source-linked LCR preparation view without inferring clinical meaning."""
    if window_days < 1 or window_days > 365:
        raise HTTPException(status_code=422, detail="window_days must be between 1 and 365")
    person_id, caregiver_id = _scope(request, db)
    _require_appointment_permission(request, db, person_id, caregiver_id, "view_lcr", read_only=True)
    can_view_documents = True
    try:
        require_caregiver_permission(
            db, person_id, caregiver_id, "view_documents",
            request_id=getattr(request.state, "request_id", None),
        )
    except HTTPException as exc:
        if exc.status_code != 403:
            raise
        can_view_documents = False
    now = datetime.now(timezone.utc)
    cutoff = now - timedelta(days=window_days)
    try:
        # Shared read-only LCR projection is the authoritative source inventory.
        # The bounded legacy arrays below remain for existing caregiver UI clients.
        living_care_record_context = build_lcr_context(
            db, person_id, caregiver_id=caregiver_id,
            limit_per_source=100, include_all_history=True,
            can_view_documents=can_view_documents,
        )
    except Exception:
        logger.exception("Shared LCR retrieval failed for appointment preparation")
        living_care_record_context = {
            "person_id": person_id, "read_only": True,
            "retrieval_scan_complete": False, "retrieval_projection_complete": False,
            "schema_status": "failed", "missing_required_sources": [],
            "missing_optional_sources": [], "sources": {},
            "retrieval_error": "shared_lcr_retrieval_failed",
        }

    care_intelligence_decisions = load_current_cide_decision_context(db, person_id, limit=6)
    living_care_record_context["care_intelligence_decisions"] = care_intelligence_decisions

    lcr_sources = (
        living_care_record_context.get("sources", {})
        if isinstance(living_care_record_context, dict)
        and isinstance(living_care_record_context.get("sources"), dict)
        else {}
    )
    dependency_gated_lcr_sources = APPOINTMENT_DEPENDENCY_GATED_LCR_SOURCES

    def current_lcr_source_ids(source_name: str) -> set[str]:
        return _current_lcr_source_ids(
            lcr_sources, source_name, dependency_gated_lcr_sources,
        )

    # The legacy appointment-preparation payload is a projection of the same
    # shared LCR. Never let its direct table reads reintroduce a derived record
    # that the authoritative dependency review withheld.
    current_event_ids = current_lcr_source_ids("events")
    current_evidence_ids = current_lcr_source_ids("evidence")
    current_fact_ids = current_lcr_source_ids("facts")
    current_appointment_ids = current_lcr_source_ids("appointments")
    current_document_extraction_ids = current_lcr_source_ids("document_extractions")
    current_assertion_ids_from_lcr = current_lcr_source_ids("assertions")
    current_open_loop_ids = current_lcr_source_ids("open_loop_records")
    current_open_question_ids = current_lcr_source_ids("open_questions")
    current_contradiction_ids = current_lcr_source_ids("contradictions")
    current_open_loop_intelligence_ids = current_lcr_source_ids("open_loop_intelligence")
    current_claim_assessment_ids = current_lcr_source_ids("claim_assessments")
    current_freshness_assessment_ids = current_lcr_source_ids("evidence_freshness_assessments")
    current_completeness_assessment_ids = current_lcr_source_ids("evidence_completeness_assessments")
    appointment_dependency_review = (
        lcr_sources.get("appointments", {}).get("dependency_review", {})
        if isinstance(lcr_sources.get("appointments"), dict) else {}
    )
    decision_source = lcr_sources.get("decisions", {}) if isinstance(lcr_sources.get("decisions"), dict) else {}
    outcome_source = lcr_sources.get("decision_outcomes", {}) if isinstance(lcr_sources.get("decision_outcomes"), dict) else {}
    current_decision_ids = current_lcr_source_ids("decisions")
    current_decision_outcome_ids = current_lcr_source_ids("decision_outcomes")
    prior_decisions = [
        item for item in (decision_source.get("items") or [])
        if isinstance(item, dict) and str(item.get("id") or "") in current_decision_ids
    ]
    decision_outcomes = [
        item for item in (outcome_source.get("items") or [])
        if isinstance(item, dict) and str(item.get("id") or "") in current_decision_outcome_ids
    ]

    fact_has_more = None
    try:
        fact_columns = {column["name"] for column in inspect(db.get_bind()).get_columns("care_facts")}
        fact_select = [
            name for name in (
                "id", "fact_type", "fact_value", "epistemic_status", "effective_at",
                "recorded_at", "created_at", "updated_at", "superseded_by_fact_id",
                "created_by_caregiver_id", "evidence_ids", "source_evidence_id",
            ) if name in fact_columns
        ]
        if not {"id", "fact_type", "fact_value"}.issubset(fact_columns):
            raise RuntimeError("care_facts is missing required preparation fields")
        fact_rows = db.execute(text(
            "SELECT " + ", ".join(fact_select) + " FROM care_facts "
            "WHERE person_id = :person_id "
            "ORDER BY COALESCE(updated_at, created_at) DESC LIMIT 41"
        ), {"person_id": person_id}).mappings().all()
        fact_has_more = len(fact_rows) > 40
        fact_rows = [row for row in fact_rows[:40] if str(row["id"]) in current_fact_ids]
    except Exception:
        db.rollback()
        fact_rows = None

    fetched_appointments = db.query(Appointment).filter(
        Appointment.person_id == person_id,
    ).order_by(Appointment.scheduled_at.desc().nullslast(), Appointment.created_at.desc()).limit(31).all()
    appointments_has_more = len(fetched_appointments) > 30
    appointments = [row for row in fetched_appointments[:30] if str(row.id) in current_appointment_ids]
    previous_appointment_row = db.query(Appointment).filter(
        Appointment.person_id == person_id,
        Appointment.id.in_(sorted(current_appointment_ids) or ["__none__"]),
        Appointment.status.in_(["completed", "resolved", "historical"]),
        Appointment.scheduled_at.is_not(None),
        Appointment.scheduled_at <= now,
    ).order_by(Appointment.scheduled_at.desc()).first()
    if previous_appointment_row is None:
        previous_appointment_row = db.query(Appointment).filter(
            Appointment.person_id == person_id,
            Appointment.id.in_(sorted(current_appointment_ids) or ["__none__"]),
            Appointment.status.in_(["completed", "resolved", "historical"]),
            Appointment.time_precision == "date_only",
            Appointment.scheduled_date.is_not(None),
            Appointment.scheduled_date <= now.date(),
        ).order_by(Appointment.scheduled_date.desc()).first()
    # Compare from the actual recorded completion time when available.
    # A scheduled date is only a fallback; it is not proof the visit happened
    # at that time.
    previous_exact_boundary = (
        (previous_appointment_row.completed_at or previous_appointment_row.scheduled_at)
        if previous_appointment_row else None
    )
    change_window_start = previous_exact_boundary or cutoff
    change_window_basis = (
        "since_previous_recorded_appointment"
        if previous_exact_boundary is not None
        else "bounded_recent_fallback"
    )
    correction_event_ids: set[str] = set()
    correction_lookup_complete = True
    try:
        if not inspect(db.get_bind()).has_table("corrections"):
            correction_lookup_complete = False
        else:
            correction_event_ids = {
                str(row[0])
                for row in db.query(Correction.target_id).filter(
                    Correction.person_id == person_id,
                    Correction.target_type == "care_event",
                    or_(
                        Correction.created_at >= change_window_start,
                        Correction.processed_at >= change_window_start,
                        Correction.processing_started_at >= change_window_start,
                    ),
                ).all()
            }
    except SQLAlchemyError:
        logger.exception("Recent appointment correction lookup failed")
        correction_lookup_complete = False

    event_change_predicates = [
        CareEvent.occurred_at >= change_window_start,
        CareEvent.recorded_at >= change_window_start,
        CareEvent.updated_at >= change_window_start,
    ]
    if correction_event_ids:
        event_change_predicates.append(CareEvent.id.in_(correction_event_ids))
    fetched_events = db.query(CareEvent).filter(
        CareEvent.person_id == person_id,
        CareEvent.id.in_(sorted(current_event_ids) or ["__none__"]),
        or_(*event_change_predicates),
    ).order_by(
        CareEvent.updated_at.desc().nullslast(),
        CareEvent.occurred_at.desc().nullslast(),
        CareEvent.recorded_at.desc().nullslast(),
    ).limit(101).all()
    events_has_more = len(fetched_events) > 30
    events = fetched_events[:30]
    if not correction_lookup_complete:
        living_care_record_context["retrieval_projection_complete"] = False
        failed_sources = list(living_care_record_context.get("failed_sources") or [])
        living_care_record_context["failed_sources"] = list(dict.fromkeys([
            *failed_sources, "event_correction_lookup",
        ]))
        event_source = living_care_record_context.get("sources", {}).get("events")
        if isinstance(event_source, dict):
            event_source.update({
                "status": "partial",
                "correction_lineage_status": "partial",
                "interpretation_limit": (
                    "Recent event corrections could not be checked. Currentness of appointment history is unknown."
                ),
            })
    # History is displayed newest-first, but preparation must target the nearest
    # upcoming scheduled visit rather than the furthest future appointment.
    next_appointment_row = db.query(Appointment).filter(
        Appointment.person_id == person_id,
            Appointment.id.in_(sorted(current_appointment_ids) or ["__none__"]),
        Appointment.status.in_(["scheduled", "upcoming", "today", "rescheduled"]),
        Appointment.booking_status != "cancelled",
        Appointment.scheduled_at.is_not(None),
        Appointment.scheduled_at >= now,
    ).order_by(Appointment.scheduled_at.asc()).first()
    if next_appointment_row is None:
        # A date-only appointment remains a real scheduled commitment; do not
        # demote it to "date unknown" or fabricate a midnight timestamp.
        next_appointment_row = db.query(Appointment).filter(
            Appointment.person_id == person_id,
            Appointment.id.in_(sorted(current_appointment_ids) or ["__none__"]),
            Appointment.status.in_(["scheduled", "upcoming", "today", "rescheduled"]),
            Appointment.booking_status != "cancelled",
        Appointment.booking_status != "cancelled",
            Appointment.time_precision == "date_only",
            Appointment.scheduled_date >= now.date(),
        ).order_by(Appointment.scheduled_date.asc(), Appointment.updated_at.desc()).first()
    if next_appointment_row is None:
        next_appointment_row = db.query(Appointment).filter(
            Appointment.person_id == person_id,
            Appointment.id.in_(sorted(current_appointment_ids) or ["__none__"]),
            Appointment.status.in_(["date_unknown", "scheduled", "upcoming", "rescheduled"]),
            Appointment.booking_status != "cancelled",
            Appointment.scheduled_at.is_(None),
            Appointment.scheduled_date.is_(None),
        ).order_by(Appointment.updated_at.desc(), Appointment.created_at.desc()).first()
    if next_appointment_row is None:
        # A past date is not proof that the visit happened. Surface it for
        # caregiver confirmation instead of silently treating it as completed.
        next_appointment_row = db.query(Appointment).filter(
            Appointment.person_id == person_id,
            Appointment.id.in_(sorted(current_appointment_ids) or ["__none__"]),
            Appointment.status == "overdue",
            Appointment.booking_status != "cancelled",
            Appointment.scheduled_at.is_not(None),
            Appointment.scheduled_at <= now,
        ).order_by(Appointment.scheduled_at.desc()).first()
    if next_appointment_row is None:
        next_appointment_row = db.query(Appointment).filter(
            Appointment.person_id == person_id,
            Appointment.id.in_(sorted(current_appointment_ids) or ["__none__"]),
            Appointment.status.in_(["scheduled", "upcoming", "today", "rescheduled", "overdue"]),
            Appointment.booking_status != "cancelled",
            Appointment.time_precision == "date_only",
            Appointment.scheduled_date < now.date(),
        ).order_by(Appointment.scheduled_date.desc(), Appointment.updated_at.desc()).first()
    if next_appointment_row is None:
        # Keep cancelled records available for a caregiver to record a
        # reschedule, without presenting them as active appointments.
        next_appointment_row = db.query(Appointment).filter(
            Appointment.person_id == person_id,
            Appointment.id.in_(sorted(current_appointment_ids) or ["__none__"]),
            or_(Appointment.status.in_(["cancelled", "canceled"]), Appointment.booking_status == "cancelled"),
        ).order_by(Appointment.updated_at.desc(), Appointment.created_at.desc()).first()
    next_appointment = ({
        "source_table": "appointments",
        "source_id": str(next_appointment_row.id),
        "revision": int(next_appointment_row.revision or 1),
        "title": next_appointment_row.title,
        "scheduled_at": _iso(next_appointment_row.scheduled_at),
        "scheduled_date": next_appointment_row.scheduled_date.isoformat() if next_appointment_row.scheduled_date else None,
        "time_precision": next_appointment_row.time_precision,
        "scheduled_at_timezone": next_appointment_row.scheduled_at_timezone,
        "provider": next_appointment_row.provider,
        "healthcare_org": next_appointment_row.healthcare_org,
        "location": next_appointment_row.location,
        "status": next_appointment_row.status,
        "booking_status": next_appointment_row.booking_status or "unverified_legacy",
        "booking_confirmation_evidence_id": next_appointment_row.booking_confirmation_evidence_id,
        "booking_status_changed_at": _iso(next_appointment_row.booking_status_changed_at),
        "booking_status_reason": next_appointment_row.booking_status_reason,
        "preparation_notes": next_appointment_row.preparation_notes,
        "evidence_ids": next_appointment_row.evidence_ids or [],
    } if next_appointment_row is not None else None)

    # Open loops are the existing system-owned continuity queue. Include every
    # unresolved item for this person, regardless of which authorised caregiver
    # originally recorded it; never turn a missing owner into caregiver work.
    open_loop_source_status = "empty"
    open_loops_has_more = None
    open_loops = []
    try:
        fetched_open_loops = db.query(OpenLoopRecord).filter(
            OpenLoopRecord.person_id == person_id,
            OpenLoopRecord.id.in_(sorted(current_open_loop_ids) or ["__none__"]),
            OpenLoopRecord.status.notin_(["closed", "cancelled"]),
        ).order_by(
            case(
                (OpenLoopRecord.priority.in_(["critical", "urgent"]), 0),
                (OpenLoopRecord.priority == "high", 1),
                (OpenLoopRecord.priority == "normal", 2),
                (OpenLoopRecord.priority == "low", 3),
                else_=4,
            ),
            OpenLoopRecord.updated_at.desc(),
        ).limit(41).all()
        open_loops_has_more = len(fetched_open_loops) > 40
        open_loop_models = fetched_open_loops[:40]
        for loop in open_loop_models:
            open_loops.append({
                "source_table": "open_loop_records",
                "source_id": str(loop.id),
                "title": loop.title,
                "description": loop.description,
                "status": loop.status,
                "priority": loop.priority,
                "owner_label": loop.owner_label,
                "owner_role": loop.owner_role,
                "deadline_at": _iso(loop.deadline_at),
                "deadline_source": loop.deadline_source,
                "source_type": loop.source_type,
                "source_reference": loop.source_id,
                "appointment_id": next((item.get("appointment_id") for item in (loop.evidence or []) if isinstance(item, dict) and item.get("appointment_id")), None),
                "source_workspace_id": next((item.get("record_id") for item in (loop.evidence or []) if isinstance(item, dict) and item.get("record_type") == "appointment_workspace"), None),
                "evidence": loop.evidence or [],
                "updated_at": _iso(loop.updated_at),
                "interpretation_limit": "This is an unresolved tracked item. A recorded owner or deadline is not proof that the person accepted the task or that it was completed.",
            })
        open_loop_source_status = "available" if open_loops else "empty"
        try:
            loop_ids = [str(loop.id) for loop in open_loop_models]
            intelligence_rows = db.query(OpenLoopIntelligence).filter(
                OpenLoopIntelligence.person_id == person_id,
                OpenLoopIntelligence.id.in_(sorted(current_open_loop_intelligence_ids) or ["__none__"]),
                OpenLoopIntelligence.loop_id.in_(loop_ids or ["__none__"]),
            ).all()
            intelligence_by_loop = {row.loop_id: row for row in intelligence_rows}
            supporting_by_loop = _supporting_evidence_state_bulk(
                db, person_id,
                {loop_id: (plan.expectations or []) for loop_id, plan in intelligence_by_loop.items()},
            )
            loop_models_by_id = {str(loop.id): loop for loop in open_loop_models}
            occurrence_rows = db.query(OpenLoopOccurrence).filter(
                OpenLoopOccurrence.person_id == person_id,
                OpenLoopOccurrence.loop_id.in_(loop_ids or ["__none__"]),
            ).all()
            occurrences_by_loop: dict[str, list[OpenLoopOccurrence]] = {}
            for occurrence in occurrence_rows:
                occurrences_by_loop.setdefault(occurrence.loop_id, []).append(occurrence)
            for item in open_loops:
                loop = loop_models_by_id[item["source_id"]]
                plan = intelligence_by_loop.get(item["source_id"])
                context_refs = _combined_context_refs(
                    db, person_id, loop, (plan.context_refs or []) if plan else [],
                    occurrences=occurrences_by_loop.get(loop.id, []),
                )
                context_sources = _current_context_sources(db, person_id, context_refs)
                supporting_sources = supporting_by_loop.get(item["source_id"], []) if plan else []
                evaluation = evaluate_expectations(plan, supporting_sources) if plan else {
                    "state": "not_defined", "completion_is_proven": False,
                    "rule": "The intended outcome and its success conditions have not yet been defined.",
                }
                item["task_context"] = {
                    "configured": plan is not None,
                    "plan": _task_context_snapshot(plan) if plan else None,
                    "context_refs": context_refs,
                    "context_sources": context_sources,
                    "supporting_sources": supporting_sources,
                    "evaluation": evaluation,
                    "deviations": _responsibility_deviations(
                        loop, plan, context_sources, supporting_sources, evaluation, datetime.now(timezone.utc),
                    ),
                }
    
        except Exception:
            db.rollback()
            logger.exception("Appointment brief could not project task outcome context")
            for item in open_loops:
                item["task_context"] = {
                    "configured": False,
                    "projection_status": "unavailable",
                    "context_refs": [],
                    "context_sources": [],
                    "supporting_sources": [],
                    "evaluation": {"state": "unavailable", "completion_is_proven": False},
                    "deviations": [],
                }
    except Exception:
        db.rollback()
        open_loops = []
        open_loop_source_status = "failed"

    # Source-attributed observations and outcomes are part of the LCR even
    # when they have not been promoted to caregiver-reviewed assertions.
    assertions_has_more = None
    current_assertion_ids, assertion_currentness_established = load_current_assertion_ids(db, person_id)
    try:
        if not assertion_currentness_established:
            assertion_rows = None
            assertion_source_status = "unavailable"
        else:
            fetched_assertions = db.query(CareAssertion).filter(
                CareAssertion.person_id == person_id,
                CareAssertion.id.in_(sorted(current_assertion_ids.intersection(current_assertion_ids_from_lcr))),
                CareAssertion.assertion_status.in_(["reported", "review_required", "accepted", "caregiver_reviewed"]),
            ).order_by(CareAssertion.recorded_at.desc()).limit(41).all()
            assertions_has_more = len(fetched_assertions) > 40
            assertion_rows = fetched_assertions[:40]
            assertion_source_status = "available" if assertion_rows else "empty"
    except Exception:
        db.rollback()
        assertion_rows = None
        assertion_source_status = "failed"

    # Person's Voice must not disappear merely because many newer generic
    # assertions occupy the recent-record window. Preserve the latest active
    # expression/observation/interpretation per field and source kind.
    person_voice_source_status = "empty"
    person_voice_has_more = False
    person_voice_returned_count = 0
    try:
        if not assertion_currentness_established:
            person_voice_source_status = "unavailable"
            person_voice_rows = []
        else:
            fetched_person_voice = (
                db.query(CareAssertion)
                .filter(
                    CareAssertion.person_id == person_id,
                    CareAssertion.id.in_(sorted(current_assertion_ids.intersection(current_assertion_ids_from_lcr))),
                    CareAssertion.field.like("persons_voice.%"),
                    CareAssertion.assertion_status.in_(["reported", "review_required", "accepted", "caregiver_reviewed"]),
                )
                .order_by(CareAssertion.recorded_at.desc())
                .limit(101)
                .all()
            )
            person_voice_has_more = len(fetched_person_voice) > 100
            person_voice_rows = []
            for row in fetched_person_voice[:100]:
                context = row.source_context if isinstance(row.source_context, dict) else {}
                if context.get("kind") == "persons_voice":
                    person_voice_rows.append(row)
            person_voice_returned_count = len(person_voice_rows)
            person_voice_source_status = "available" if person_voice_rows else "empty"
            if person_voice_rows:
                combined_assertions = {str(row.id): row for row in (assertion_rows or [])}
                for row in person_voice_rows:
                    combined_assertions.setdefault(str(row.id), row)
                assertion_rows = sorted(
                    combined_assertions.values(),
                    key=lambda row: str(row.recorded_at or ""),
                    reverse=True,
                )
                if assertion_source_status == "empty":
                    assertion_source_status = "available"
                if assertions_has_more is not None:
                    assertions_has_more = bool(assertions_has_more or person_voice_has_more)
    except Exception:
        db.rollback()
        person_voice_source_status = "failed"
        person_voice_has_more = None

    # Document text is included only after it has been extracted from a
    # persisted, person-scoped upload. Raw upload metadata alone is not treated
    # as readable clinical content.
    documents = []
    document_source_status = "empty"
    documents_has_more = None
    try:
        require_caregiver_permission(db, person_id, caregiver_id, "view_documents")
        fetched_extraction_rows = (
            db.query(CaptureAnalysis)
            .filter(
                CaptureAnalysis.person_id == person_id,
                CaptureAnalysis.id.in_(sorted(current_document_extraction_ids) or ["__none__"]),
            )
            .order_by(CaptureAnalysis.created_at.desc())
            .limit(51)
            .all()
        )
        documents_has_more = len(fetched_extraction_rows) > 50
        extraction_rows = fetched_extraction_rows[:50]
        extraction_evidence_ids = [
            str(row.source_evidence_id) for row in extraction_rows if row.source_evidence_id
        ]
        uploads_by_evidence_id = {
            str(row.evidence_id): row
            for row in db.query(EvidenceUpload).filter(
                EvidenceUpload.evidence_id.in_(extraction_evidence_ids)
            ).all()
        } if extraction_evidence_ids else {}
        for extraction in extraction_rows:
            metadata = extraction.candidates if isinstance(extraction.candidates, dict) else {}
            if metadata.get("kind") != "document_extraction_v1":
                continue
            source_evidence = None
            if extraction.source_evidence_id:
                source_evidence = db.query(Evidence).filter(
                    Evidence.id == extraction.source_evidence_id,
                    Evidence.person_id == person_id,
                    Evidence.id.in_(sorted(current_evidence_ids) or ["__none__"]),
                    Evidence.type == "document",
                ).first()
            if source_evidence is None:
                continue
            upload = uploads_by_evidence_id.get(str(source_evidence.id))
            source_text = extraction.source_text or ""
            source_text_digest = hashlib.sha256(source_text.strip().encode("utf-8")).hexdigest()
            effective_extraction_status = str(extraction.extraction_status or "unknown")
            verified_page_count = None
            unprocessed_pages = []
            persisted_unreadable_pages = metadata.get("unreadable_page_numbers") or []
            unreadable_pages = sorted(
                set(_unreadable_page_numbers(source_text))
                | {
                    page for page in persisted_unreadable_pages
                    if isinstance(page, int) and not isinstance(page, bool) and page > 0
                }
            )
            if upload is None:
                effective_extraction_status = "original_upload_missing"
            elif metadata.get("kind") != "document_extraction_v1":
                effective_extraction_status = "unsupported_extraction_record"
            elif metadata.get("binary_sha256") != upload.sha256:
                effective_extraction_status = "extraction_binary_checksum_mismatch"
            elif metadata.get("source_text_sha256") != source_text_digest:
                effective_extraction_status = "extraction_text_checksum_mismatch"
            elif extraction.extraction_status == "available" and not source_text.strip():
                effective_extraction_status = "extraction_text_empty"
            else:
                verified_page_count = _verified_pdf_page_count(metadata, upload)
                if _is_paginated_pdf(metadata) and verified_page_count is None:
                    effective_extraction_status = "pdf_page_count_unverified"
                else:
                    unprocessed_pages = _persisted_unprocessed_pages(
                        extraction, metadata, verified_page_count
                    )
                    if unprocessed_pages or unreadable_pages:
                        effective_extraction_status = "partial"
            text_is_integrity_checked = upload is not None and (
                metadata.get("binary_sha256") == upload.sha256
                and metadata.get("source_text_sha256") == source_text_digest
            )
            page_count_verified = not _is_paginated_pdf(metadata) or verified_page_count is not None
            page_gaps = []
            if unreadable_pages:
                page_gaps.append("Unreadable pages: " + ", ".join(str(page) for page in unreadable_pages) + ".")
            if unprocessed_pages:
                page_gaps.append("Pages not yet processed: " + ", ".join(str(page) for page in unprocessed_pages) + ".")
            interpretation_limit = (
                "Only part of this document could be read. "
                + " ".join(page_gaps)
                + " Extracted text is source material, not an accepted Care Record fact."
                if effective_extraction_status == "partial"
                else "The original PDF page total could not be verified. Treat this text as incomplete and unreviewed."
                if effective_extraction_status == "pdf_page_count_unverified"
                else "Extracted document text is source material, not an accepted Care Record fact or clinical verification."
            )
            documents.append({
                "source_table": "capture_analyses",
                "source_id": str(extraction.id),
                "source_evidence_id": str(source_evidence.id),
                "filename": metadata.get("filename"),
                "extraction_method": metadata.get("extraction_method"),
                "extraction_status": effective_extraction_status,
                "page_count": verified_page_count or metadata.get("page_count"),
                "page_count_verified": page_count_verified,
                "processed_page_numbers": metadata.get("processed_page_numbers") or [],
                "unreadable_page_numbers": unreadable_pages,
                "unprocessed_page_numbers": unprocessed_pages,
                "retryable_page_numbers": metadata.get("retryable_page_numbers") or [],
                "retry_exhausted_page_numbers": metadata.get("retry_exhausted_page_numbers") or [],
                "extracted_text": source_text[:4000] if text_is_integrity_checked else None,
                "source_text_sha256": source_text_digest,
                "recorded_at": _iso(extraction.created_at),
                "uploaded_at": _iso(source_evidence.ingested_at),
                "uploaded_by_caregiver_id": source_evidence.uploaded_by_caregiver_id,
                "epistemic_status": source_evidence.epistemic_status or "unknown",
                "interpretation_limit": interpretation_limit,
            })
        # Include original uploaded files even when extraction has not started
        # or failed. Their metadata is useful context, but never substitute it
        # for extracted text or a confirmed care fact.
        extracted_evidence_ids = {
            str(item.get("source_evidence_id"))
            for item in documents if item.get("source_evidence_id")
        }
        uploaded_rows = (
            db.query(
                Evidence,
                EvidenceUpload.filename,
                EvidenceUpload.sha256,
                EvidenceUpload.created_at,
            )
            .join(EvidenceUpload, EvidenceUpload.evidence_id == Evidence.id)
            .filter(
                Evidence.person_id == person_id,
                Evidence.type == "document",
                (Evidence.evidence_status.is_(None)) | (Evidence.evidence_status != "deleted_by_caregiver"),
            )
            .order_by(EvidenceUpload.created_at.desc())
            .limit(51)
            .all()
        )
        uploads_has_more = len(uploaded_rows) > 50
        for source_evidence, upload_filename, upload_sha256, upload_created_at in uploaded_rows[:50]:
            evidence_id = str(source_evidence.id)
            if evidence_id in extracted_evidence_ids:
                continue
            documents.append({
                "source_table": "evidence_uploads",
                "source_id": evidence_id,
                "source_evidence_id": evidence_id,
                "filename": upload_filename,
                "extraction_method": None,
                "extraction_status": "not_started",
                "extracted_text": None,
                "source_text_sha256": upload_sha256,
                "recorded_at": _iso(upload_created_at),
                "uploaded_at": _iso(source_evidence.uploaded_at),
                "uploaded_by_caregiver_id": source_evidence.uploaded_by_caregiver_id,
                "epistemic_status": source_evidence.epistemic_status or "unknown",
                "interpretation_limit": "The original file is saved, but extracted text is not available. File metadata is not treated as clinical content or a confirmed care fact.",
            })
        documents_has_more = bool(documents_has_more or uploads_has_more)
        document_source_status = (
            "partial" if any(item.get("extraction_status") != "available" for item in documents)
            else "available" if documents
            else "empty"
        )
    except HTTPException as exc:
        if exc.status_code == 403:
            documents = []
            documents_has_more = False
            document_source_status = "restricted"
        else:
            db.rollback()
            documents = []
            document_source_status = "failed"
    except Exception:
        db.rollback()
        documents = []
        document_source_status = "failed"

    facts = []
    if fact_rows is not None:
        for row in fact_rows:
            facts.append({
                "source_table": "care_facts",
                "source_id": str(row["id"]),
                "fact_type": row["fact_type"],
                "value": row["fact_value"],
                "epistemic_status": (row["epistemic_status"] or "unknown") if "epistemic_status" in row else "unknown",
                "effective_at": _iso(row["effective_at"]) if "effective_at" in row else None,
                # Preserve source recording time separately from creation time.
                # A superseded fact remains visible as history but is never
                # presented as the current account.
                "recorded_at": _iso(row["recorded_at"] or row["created_at"])
                    if "recorded_at" in row or "created_at" in row else None,
                "updated_at": _iso(row["updated_at"]) if "updated_at" in row else None,
                "created_by_caregiver_id": (
                    str(row["created_by_caregiver_id"])
                    if "created_by_caregiver_id" in row and row["created_by_caregiver_id"] else None
                ),
                "superseded_by_fact_id": (
                    str(row["superseded_by_fact_id"])
                    if "superseded_by_fact_id" in row and row["superseded_by_fact_id"] else None
                ),
                "currentness_status": (
                    "superseded" if "superseded_by_fact_id" in row and row["superseded_by_fact_id"]
                    else "not_assessed"
                ),
                "evidence_ids": _evidence_ids_from_row(row),
            })

    event_items = [{
        "source_table": "care_events",
        "source_id": str(item.id),
        "event_type": item.event_type,
        "title": item.title,
        "description": item.description,
        "status": item.status,
        "occurred_at": item.occurred_at.isoformat() if item.occurred_at else None,
        "occurred_at_precision": item.occurred_at_precision or ("unknown" if item.occurred_at is None else "legacy_unverified"),
        "occurred_at_timezone": item.occurred_at_timezone,
        "recorded_at": item.recorded_at.isoformat() if item.recorded_at else None,
        "recorded_by_role": "caregiver" if item.created_by_caregiver_id else "not_recorded",
        "recorded_by_caregiver_id": str(item.created_by_caregiver_id) if item.created_by_caregiver_id else None,
        "time_provenance": item.time_provenance,
        "evidence_ids": item.evidence_ids or [],
    } for item in events]
    event_items = _apply_lcr_event_correction_lineage(
        event_items, living_care_record_context,
    )
    if any(
        item.get("correction_lineage_status") != "checked"
        for item in event_items
    ):
        living_care_record_context["retrieval_projection_complete"] = False
        failed_sources = list(living_care_record_context.get("failed_sources") or [])
        living_care_record_context["failed_sources"] = list(dict.fromkeys([
            *failed_sources, "event_correction_lineage",
        ]))
        event_source = living_care_record_context.get("sources", {}).get("events")
        if isinstance(event_source, dict):
            event_source.update({
                "status": "partial",
                "correction_lineage_status": "partial",
                "interpretation_limit": (
                    "At least one appointment event could not be matched to the correction-aware "
                    "Living Care Record projection. Its currentness is unknown."
                ),
            })
    appointment_items = [{
        "source_table": "appointments",
        "source_id": str(item.id),
        "revision": int(item.revision or 1),
        "title": item.title,
        "scheduled_at": item.scheduled_at.isoformat() if item.scheduled_at else None,
        "scheduled_date": item.scheduled_date.isoformat() if item.scheduled_date else None,
        "time_precision": item.time_precision,
        "scheduled_at_timezone": item.scheduled_at_timezone,
        "provider": item.provider,
        "healthcare_org": item.healthcare_org,
        "location": item.location,
        "status": item.status,
        "preparation_notes": item.preparation_notes,
        "evidence_ids": item.evidence_ids or [],
    } for item in appointments]
    canonical_assertion_source = (
        living_care_record_context.get("sources", {}).get("assertions", {})
        if isinstance(living_care_record_context, dict) else {}
    )
    canonical_assertion_by_id = {
        str(row.get("id")): row
        for row in (canonical_assertion_source.get("items") or [])
        if isinstance(row, dict) and row.get("id")
    } if isinstance(canonical_assertion_source, dict) else {}
    assertion_items = []
    for item in (assertion_rows or []):
        integrity_projection = _appointment_assertion_integrity_projection(
            item, canonical_assertion_by_id.get(str(item.id))
        )
        source_context = item.source_context if isinstance(item.source_context, dict) else {}
        is_person_voice = source_context.get("kind") == "persons_voice"
        person_voice_source_kind = str(source_context.get("source_kind") or "") if is_person_voice else ""
        person_voice_context = None
        if is_person_voice:
            person_voice_context = {
                "category": source_context.get("category"),
                "source_kind": person_voice_source_kind or None,
                "attribution_status": {
                    "direct_expression": "caregiver_recorded_person_expression",
                    "historical_person_statement": "historical_person_statement_not_current",
                    "ai_interpretation": "ai_interpretation_unconfirmed_inference",
                    "caregiver_observation": "caregiver_observation_not_person_expression",
                    "caregiver_interpretation": "caregiver_interpretation_not_person_expression",
                    "third_party_report": "third_party_report_not_direct_capture",
                    "professional_documented_assessment": "caregiver_report_of_professional_documentation",
                }.get(person_voice_source_kind, "person_voice_source_kind_unknown"),
                "contributor_label": source_context.get("contributor_label"),
                "communication_method": source_context.get("communication_method"),
                "communication_certainty": source_context.get("communication_certainty"),
                "support_used": source_context.get("support_used"),
                "record_kind": str(source_context.get("record_kind") or "")[:80] or None,
                "decision_under_consideration": str(source_context.get("decision_under_consideration") or "")[:1000] or None,
                "decision_context": str(source_context.get("decision_context") or "")[:1200] or None,
                "participation": str(source_context.get("participation") or "")[:48] or None,
                "person_expression": (
                    str(source_context.get("person_expression") or "")[:1000] or None
                    if person_voice_source_kind == "direct_expression" else None
                ),
                "support_provided": str(source_context.get("support_provided") or source_context.get("support_used") or "")[:500] or None,
                "outcome": str(source_context.get("outcome") or "")[:48] or None,
                "relationship_to_wishes": str(source_context.get("relationship_to_wishes") or "")[:48] or None,
                "rationale": str(source_context.get("rationale") or "")[:1000] or None,
                "unresolved_questions": str(source_context.get("unresolved_questions") or "")[:1000] or None,
                "assent_inferred": False,
                "decision_record_version": str(source_context.get("decision_record_version") or "")[:80] or None,
                "currentness": "not_established",
                "wording_status": "not_verified_verbatim",
            }
        if is_person_voice and person_voice_source_kind == "direct_expression":
            interpretation_limit = (
                "Caregiver-recorded report that the person directly expressed this. "
                "The wording is not verified verbatim and the person's current wish or preference is not established."
            )
        elif is_person_voice and person_voice_source_kind == "caregiver_observation":
            interpretation_limit = (
                "Caregiver observation about the person; it is not the person's own expressed preference or wish."
            )
        elif is_person_voice and person_voice_source_kind == "caregiver_interpretation":
            interpretation_limit = (
                "Caregiver interpretation; it must not be presented as the person's expressed wish or confirmed meaning."
            )
        elif is_person_voice and person_voice_source_kind == "third_party_report":
            interpretation_limit = (
                "Third-party report about the person's perspective; it is not direct capture from the person."
            )
        elif is_person_voice and person_voice_source_kind == "professional_documented_assessment":
            interpretation_limit = (
                "Caregiver-reported information from professional documentation; it is not direct capture of the professional or the person."
            )
        else:
            interpretation_limit = (
                "Caregiver-attributed report; review status is preserved and this is not independent clinical verification."
                if item.assertion_status in {"reported", "review_required"}
                else "Caregiver-reviewed source report; this is not independent clinical verification."
            )
        assertion_items.append({
            "source_table": "care_assertions",
            "source_id": str(item.id),
            "field": item.field,
            "asserted_value": item.asserted_value,
            "assertion_kind": item.assertion_kind,
            "epistemic_state": item.epistemic_state or "reported",
            "assertion_status": item.assertion_status,
            "source_label": item.source_label,
            "source_text": item.source_text,
            "source_context_kind": source_context.get("kind"),
            "person_voice_context": person_voice_context,
            "event_time_text": item.event_time_text,
            "observed_at": _iso(item.observed_at),
            "recorded_at": _iso(item.recorded_at),
            "source_proposal_id": item.source_proposal_id,
            "source_conversation_id": item.source_conversation_id,
            "source_message_id": item.source_message_id,
            "evidence_ids": item.evidence_ids or [],
            "dependency_currentness": integrity_projection["dependency_currentness"],
            "information_status": integrity_projection["information_status"],
            "currentness_status": integrity_projection["currentness_status"],
            "interpretation_limit": integrity_projection["interpretation_limit"] or interpretation_limit,
        })
    try:
        question_rows = db.query(OpenQuestion).filter(
            OpenQuestion.person_id == person_id,
            OpenQuestion.id.in_(sorted(current_open_question_ids) or ["__none__"]),
            OpenQuestion.status.in_(["open", "unresolved"]),
            OpenQuestion.necessity == "necessary",
        ).order_by(OpenQuestion.asked_at.desc()).all()
        question_source_status = "available" if question_rows else "empty"
    except Exception:
        db.rollback()
        question_rows = None
        question_source_status = "failed"
    if question_rows is not None:
        eligible_questions = [
            item for item in question_rows
            if has_caregiver_visible_answerer(item)
            and has_valid_caregiver_necessity(item, db, person_id)
        ]
        question_candidates, question_rows, question_additional_count = prioritize_caregiver_questions(
            eligible_questions, ordinary_limit=2
        )
        question_source_status = "available" if question_rows else "empty"
    question_items = [{
        "source_id": str(item.id),
        "question": item.question,
        "subject_type": item.subject_type,
        "subject_id": item.subject_id,
        "intended_answerer_role": item.intended_answerer_role,
        "intended_answerer_label": item.intended_answerer_label,
        "necessity": item.necessity,
        "necessity_rationale": item.necessity_rationale,
        "priority": item.priority.value if hasattr(item.priority, "value") else str(item.priority),
        "status": item.status,
        "evidence_ids": item.evidence_ids or [],
        "context": item.context or [],
        "asked_at": _iso(item.asked_at),
    } for item in (question_rows or [])]
    # Appointment-related clarification questions are surfaced separately so
    # the caregiver can see a need to arrange/confirm a visit without filling
    # out an appointment form. They remain questions, not booked appointments.
    appointment_need_items = [
        {
            **item,
            "interpretation_limit": "This is an unresolved appointment-related question from the care record. It does not mean a visit has been booked or confirmed.",
        }
        for item in question_items
        if item.get("subject_type") == "appointment"
        and item.get("status") in {"open", "unresolved"}
    ]
    contradictions_has_more = None
    try:
        fetched_contradictions = db.query(Contradiction).filter(
            Contradiction.person_id == person_id,
            Contradiction.id.in_(sorted(current_contradiction_ids) or ["__none__"]),
            Contradiction.resolution_status.in_(["unresolved", "qualified"]),
        ).order_by(Contradiction.created_at.desc()).limit(31).all()
        contradictions_has_more = len(fetched_contradictions) > 30
        contradiction_rows = fetched_contradictions[:30]
        contradiction_source_status = "available" if contradiction_rows else "empty"
    except Exception:
        db.rollback()
        contradiction_rows = None
        contradiction_source_status = "failed"
    contradiction_items = [{
        "source_id": str(item.id),
        "field": item.field,
        "description": item.description,
        "resolution_status": item.resolution_status,
        "resolution_notes": item.resolution_notes,
        "resolution_scope": item.resolution_scope,
        "unresolved_remainder": item.unresolved_remainder,
        "effective_from": _iso(item.effective_from),
        "effective_to": _iso(item.effective_to),
        "source_assertion_ids": item.source_assertion_ids or [],
        "evidence_ids": item.evidence_ids or [],
        "created_at": _iso(item.created_at),
    } for item in (contradiction_rows or [])]

    # Attach provenance only for evidence IDs explicitly linked to this person's
    # preparation records. Author/uploader/reporter and event time stay separate.
    referenced_evidence_ids = set()
    for row in facts:
        referenced_evidence_ids.update(row.get("evidence_ids", []))
    for row in event_items + appointment_items + assertion_items + question_items + contradiction_items:
        referenced_evidence_ids.update(
            str(value) for value in row.get("evidence_ids", []) if isinstance(value, str)
        )
    evidence_sources = {}
    evidence_rows = []
    if referenced_evidence_ids:
        evidence_query = db.query(Evidence).filter(
            Evidence.person_id == person_id,
            Evidence.id.in_(sorted(referenced_evidence_ids.intersection(current_evidence_ids))),
        )
        if not can_view_documents:
            evidence_query = evidence_query.filter(
                ~document_evidence_predicate(Evidence)
            )
        evidence_rows = evidence_query.all()
        evidence_sources = {
            row.id: {
                "evidence_id": row.id,
                "type": row.type,
                "evidence_kind": row.evidence_kind,
                "epistemic_status": row.epistemic_status or "unknown",
                "source_type": row.source_type,
                "source_text": (row.source_text or "")[:1200],
                "original_author": row.original_author,
                "reported_by_label": row.reported_by_label,
                "uploaded_by_caregiver_id": row.uploaded_by_caregiver_id,
                "reported_by_caregiver_id": row.reported_by_caregiver_id,
                "collected_by_caregiver_id": row.collected_by_caregiver_id,
                "occurred_at": _iso(row.occurred_at),
                "occurred_at_timezone": row.occurred_at_timezone,
                "collected_at": _iso(row.collected_at),
                "ingested_at": _iso(row.ingested_at),
                "original_source_reference": row.original_source_reference,
                "parent_evidence_id": row.parent_evidence_id,
                "source_text_sha256": row.source_text_sha256,
            }
            for row in evidence_rows
        }
    freshness_assessments = []
    freshness_by_evidence: dict[str, list[dict]] = {}
    freshness_has_more = False
    freshness_schema_available = (
        inspect(db.get_bind()).has_table("evidence_freshness_assessments")
        and inspect(db.get_bind()).has_table("evidence_freshness_policies")
    )
    if referenced_evidence_ids and freshness_schema_available:
        freshness_rows = (
            db.query(EvidenceFreshnessAssessment, EvidenceFreshnessPolicy)
            .join(EvidenceFreshnessPolicy, EvidenceFreshnessPolicy.id == EvidenceFreshnessAssessment.policy_id)
            .filter(
                EvidenceFreshnessAssessment.person_id == person_id,
                EvidenceFreshnessAssessment.id.in_(sorted(current_freshness_assessment_ids) or ["__none__"]),
                EvidenceFreshnessAssessment.evidence_id.in_(sorted(referenced_evidence_ids)),
            )
            .order_by(EvidenceFreshnessAssessment.assessed_at.desc())
            .limit(101)
            .all()
        )
        freshness_has_more = len(freshness_rows) > 100
        freshness_rows = freshness_rows[:100]
        seen_policy_evidence_pairs = set()
        for assessment, policy in freshness_rows:
            pair = (str(assessment.evidence_id), str(assessment.policy_id))
            if pair in seen_policy_evidence_pairs:
                continue
            seen_policy_evidence_pairs.add(pair)
            item = {
                "assessment_id": str(assessment.id),
                "evidence_id": str(assessment.evidence_id),
                "policy_id": str(policy.id),
                "domain_key": policy.domain_key,
                "policy_version": assessment.policy_version,
                "freshness_status": assessment.freshness_status,
                "source_time": _iso(assessment.source_time),
                "source_time_kind": assessment.source_time_kind,
                "assessed_at": _iso(assessment.assessed_at),
                "age_days": assessment.age_days,
                "rationale": assessment.rationale,
                "interpretation_limit": "This is a policy application, not a truth judgment or clinical currentness guarantee.",
            }
            freshness_assessments.append(item)
            freshness_by_evidence.setdefault(str(assessment.evidence_id), []).append(item)

    for evidence_id, source in evidence_sources.items():
        source["freshness_assessments"] = freshness_by_evidence.get(str(evidence_id), [])

    # Source review, claim assessment and completeness are distinct persisted
    # records. Retrieve them only inside this person's preparation scope and
    # preserve the limits of each assessment instead of collapsing them into
    # a single "verified" flag.
    evidence_review_records = []
    evidence_reviews_by_evidence: dict[str, list[dict]] = {}
    review_has_more = False
    evidence_review_schema_available = inspect(db.get_bind()).has_table("evidence_review_records")
    evidence_review_status = "empty" if evidence_review_schema_available else "unavailable"
    if referenced_evidence_ids and evidence_review_schema_available:
        try:
            review_rows = (
                db.query(EvidenceReviewRecord)
                .filter(
                    EvidenceReviewRecord.person_id == person_id,
                    EvidenceReviewRecord.evidence_id.in_(sorted(referenced_evidence_ids)),
                )
                .order_by(EvidenceReviewRecord.created_at.desc())
                .limit(101)
                .all()
            )
            review_has_more = len(review_rows) > 100
            seen_review_pairs = set()
            for review in review_rows[:100]:
                pair = (str(review.evidence_id), str(review.review_type))
                if pair in seen_review_pairs:
                    continue
                seen_review_pairs.add(pair)
                item = {
                    "review_id": str(review.id),
                    "evidence_id": str(review.evidence_id),
                    "review_type": review.review_type,
                    "outcome": review.outcome,
                    "rationale": review.rationale,
                    "criteria": review.criteria or [],
                    "policy_version": review.policy_version,
                    "reviewed_by_caregiver_id": str(review.reviewed_by_caregiver_id) if review.reviewed_by_caregiver_id else None,
                    "created_at": _iso(review.created_at),
                    "interpretation_limit": "This is a recorded source review, not independent confirmation of a care fact or clinical instruction.",
                }
                evidence_review_records.append(item)
                evidence_reviews_by_evidence.setdefault(str(review.evidence_id), []).append(item)
            evidence_review_status = "available" if evidence_review_records else "empty"
        except Exception:
            db.rollback()
            evidence_review_records = []
            evidence_reviews_by_evidence = {}
            evidence_review_status = "failed"

    claim_assessments = []
    claim_assessments_by_claim: dict[str, dict] = {}
    claim_has_more = False
    claim_assessment_schema_available = inspect(db.get_bind()).has_table("evidence_claim_assessments")
    claim_assessment_status = "empty" if claim_assessment_schema_available else "unavailable"
    assertion_ids = [str(row["source_id"]) for row in assertion_items]
    if assertion_ids and claim_assessment_schema_available:
        try:
            claim_rows = (
                db.query(EvidenceClaimAssessment)
                .filter(
                    EvidenceClaimAssessment.person_id == person_id,
                    EvidenceClaimAssessment.id.in_(sorted(current_claim_assessment_ids) or ["__none__"]),
                    EvidenceClaimAssessment.claim_id.in_(assertion_ids),
                )
                .order_by(EvidenceClaimAssessment.created_at.desc(), EvidenceClaimAssessment.claim_version.desc())
                .limit(101)
                .all()
            )
            claim_has_more = len(claim_rows) > 100
            for assessment in claim_rows[:100]:
                claim_id = str(assessment.claim_id)
                if claim_id in claim_assessments_by_claim:
                    continue
                item = {
                    "assessment_id": str(assessment.id),
                    "claim_id": claim_id,
                    "claim_version": assessment.claim_version,
                    "status": assessment.status,
                    "rationale": assessment.rationale,
                    "policy_version": assessment.policy_version,
                    "evidence_links": assessment.evidence_links or [],
                    "reviewed_by_caregiver_id": str(assessment.reviewed_by_caregiver_id),
                    "supersedes_assessment_id": str(assessment.supersedes_assessment_id) if assessment.supersedes_assessment_id else None,
                    "superseded_by_claim_id": str(assessment.superseded_by_claim_id) if assessment.superseded_by_claim_id else None,
                    "created_at": _iso(assessment.created_at),
                    "interpretation_limit": "Claim assessment status is not an independent clinical verification; retain its evidence links and rationale.",
                }
                claim_assessments.append(item)
                claim_assessments_by_claim[claim_id] = item
            claim_assessment_status = "available" if claim_assessments else "empty"
        except Exception:
            db.rollback()
            claim_assessments = []
            claim_assessments_by_claim = {}
            claim_assessment_status = "failed"

    completeness_assessments = []
    completeness_by_evidence: dict[str, list[dict]] = {}
    completeness_has_more = False
    completeness_schema_available = inspect(db.get_bind()).has_table("evidence_completeness_assessments")
    completeness_status = "empty" if completeness_schema_available else "unavailable"
    if referenced_evidence_ids and completeness_schema_available:
        try:
            completeness_rows = (
                db.query(EvidenceCompletenessAssessment)
                .filter(
                    EvidenceCompletenessAssessment.person_id == person_id,
                    EvidenceCompletenessAssessment.id.in_(sorted(current_completeness_assessment_ids) or ["__none__"]),
                )
                .order_by(EvidenceCompletenessAssessment.assessed_at.desc())
                .limit(501)
                .all()
            )
            completeness_has_more = len(completeness_rows) > 500
            seen_completeness_scopes = set()
            for assessment in completeness_rows[:500]:
                scope_key = (
                    str(assessment.subject_type),
                    str(assessment.subject_id),
                    str(assessment.policy_id),
                )
                if scope_key in seen_completeness_scopes:
                    continue
                seen_completeness_scopes.add(scope_key)
                linked_ids = [str(value) for value in (assessment.evidence_ids or [])]
                if str(assessment.subject_id) not in referenced_evidence_ids and not referenced_evidence_ids.intersection(linked_ids):
                    continue
                item = {
                    "assessment_id": str(assessment.id),
                    "policy_id": str(assessment.policy_id),
                    "policy_version": assessment.policy_version,
                    "subject_type": assessment.subject_type,
                    "subject_id": str(assessment.subject_id),
                    "assessment_status": assessment.assessment_status,
                    "required_fields": assessment.required_fields or [],
                    "satisfied_fields": assessment.satisfied_fields or [],
                    "missing_fields": assessment.missing_fields or [],
                    "field_evidence": assessment.field_evidence_json,
                    "evidence_ids": linked_ids,
                    "rationale": assessment.rationale,
                    "assessment_basis": assessment.assessment_basis,
                    "semantic_sufficiency": assessment.semantic_sufficiency,
                    "assessed_at": _iso(assessment.assessed_at),
                    "interpretation_limit": "Completeness describes recorded field coverage only; it does not prove semantic sufficiency or care safety.",
                }
                completeness_assessments.append(item)
                for evidence_id in set(linked_ids + ([str(assessment.subject_id)] if assessment.subject_type == "evidence" else [])):
                    if evidence_id in referenced_evidence_ids:
                        completeness_by_evidence.setdefault(evidence_id, []).append(item)
            completeness_status = "available" if completeness_assessments else "empty"
        except Exception:
            db.rollback()
            completeness_assessments = []
            completeness_by_evidence = {}
            completeness_status = "failed"

    for evidence_id, source in evidence_sources.items():
        source["evidence_reviews"] = evidence_reviews_by_evidence.get(str(evidence_id), [])
        source["completeness_assessments"] = completeness_by_evidence.get(str(evidence_id), [])

    for row in assertion_items:
        row["claim_assessments"] = (
            [claim_assessments_by_claim[row["source_id"]]]
            if row["source_id"] in claim_assessments_by_claim else []
        )

    for row in facts + event_items + appointment_items + assertion_items + question_items + contradiction_items:
        row["freshness_assessments"] = [
            assessment
            for evidence_id in row.get("evidence_ids", [])
            for assessment in freshness_by_evidence.get(str(evidence_id), [])
        ]
        row["evidence_sources"] = [
            evidence_sources[evidence_id]
            for evidence_id in row.get("evidence_ids", [])
            if evidence_id in evidence_sources
        ]
        row["evidence_reference_status"] = (
            "linked_sources_available" if row["evidence_sources"]
            else "referenced_sources_unavailable" if row.get("evidence_ids")
            else "no_evidence_linked"
        )

    from app.services.evidence_lineage import load_evidence_lineage_scope, summarize_evidence_lineage
    lineage_scope = load_evidence_lineage_scope(db, person_id, referenced_evidence_ids)
    lineage_relationships = (
        lineage_scope.get("relationships")
        if isinstance(lineage_scope.get("relationships"), list) else []
    )
    lineage_relationship_ids = {
        str(getattr(row, "id", "") or "").strip()
        for row in lineage_relationships
        if str(getattr(row, "id", "") or "").strip()
    }
    lineage_dependency_review = care_dependency_review_state(
        db,
        person_id=person_id,
        dependent_type="evidence_source_relationship",
        dependent_ids=lineage_relationship_ids,
    )
    pending_lineage_relationship_ids = lineage_dependency_review["blocked_ids"]
    lineage_relationships = [
        row for row in lineage_relationships
        if str(getattr(row, "id", "") or "") not in pending_lineage_relationship_ids
    ]
    evidence_lineage = summarize_evidence_lineage(
        lineage_scope["evidence_rows"],
        lineage_relationships,
        referenced_evidence_ids,
    )
    evidence_lineage["scope_truncated"] = bool(lineage_scope["truncated"])
    evidence_lineage["lineage_nodes_examined"] = len(lineage_scope["evidence_rows"])
    evidence_lineage["relationship_records_examined"] = len(lineage_relationships)
    evidence_lineage["dependency_review_required_relationship_count"] = len(pending_lineage_relationship_ids)
    evidence_lineage["dependency_review_checked"] = lineage_dependency_review["checked"] is True
    evidence_lineage["review_required"] = bool(
        evidence_lineage.get("review_required")
        or pending_lineage_relationship_ids
        or lineage_dependency_review["checked"] is not True
    )
    evidence_lineage["status"] = (
        "unavailable" if lineage_dependency_review["checked"] is not True
        else "review_required" if pending_lineage_relationship_ids
        else "partial" if lineage_scope["truncated"]
        else "assessed" if evidence_lineage.get("groups")
        else "empty"
    )
    if lineage_dependency_review["checked"] is not True:
        evidence_lineage["interpretation_limit"] = (
            str(evidence_lineage.get("interpretation_limit") or "")
            + " Correction-review status for source relationships could not be checked; lineage is withheld."
        ).strip()
    elif pending_lineage_relationship_ids:
        evidence_lineage["interpretation_limit"] = (
            str(evidence_lineage.get("interpretation_limit") or "")
            + " One or more source relationships are withheld pending correction review; do not use them to establish shared origin or independence."
        ).strip()
    if lineage_scope["truncated"]:
        evidence_lineage["interpretation_limit"] += (
            " Provenance retrieval reached a safety bound; unreturned lineage is unknown, not absent."
        )

    source_completeness = {
        "care_facts": {
            "returned_count": len(facts),
            "has_more": fact_has_more,
            "retrieval_complete": fact_rows is not None and fact_has_more is False,
            "record_limit": 40,
        },
        "care_events": {
            "returned_count": len(event_items),
            "has_more": events_has_more,
            "retrieval_complete": not events_has_more,
            "record_limit": 30,
            "window_days": window_days,
        },
        "appointments": {
            "returned_count": len(appointment_items),
            "has_more": appointments_has_more,
            "retrieval_complete": not appointments_has_more,
            "record_limit": 30,
        },
        "open_loops": {
            "returned_count": len(open_loops),
            "has_more": open_loops_has_more,
            "retrieval_complete": open_loop_source_status in {"available", "empty"} and not open_loops_has_more,
            "status": open_loop_source_status,
            "record_limit": 40,
        },
        "decisions": {
            "returned_count": len(prior_decisions),
            "has_more": decision_source.get("has_more"),
            "retrieval_complete": decision_source.get("status") in {"available", "empty"} and decision_source.get("candidate_scan_complete") is True and decision_source.get("has_more") is False,
            "status": decision_source.get("status", "unavailable"),
            "record_limit": decision_source.get("limit", 40),
        },
        "care_intelligence_decisions": {
            "returned_count": len(care_intelligence_decisions.get("decisions", [])),
            "status": care_intelligence_decisions.get("status", "unavailable"),
            "source_scan_truncated": care_intelligence_decisions.get("source_scan_truncated") is True,
            "retrieval_complete": care_intelligence_decisions.get("status") in {"available", "no_current_decisions"}
                and care_intelligence_decisions.get("source_scan_truncated") is not True,
            "record_limit": 8,
        },
        "decision_outcomes": {
            "returned_count": len(decision_outcomes),
            "has_more": outcome_source.get("has_more"),
            "retrieval_complete": outcome_source.get("status") in {"available", "empty"} and outcome_source.get("candidate_scan_complete") is True and outcome_source.get("has_more") is False,
            "status": outcome_source.get("status", "unavailable"),
            "record_limit": outcome_source.get("limit", 40),
        },
        "care_assertions": {
            "returned_count": len(assertion_items),
            "has_more": assertions_has_more,
            "retrieval_complete": assertion_rows is not None and assertions_has_more is False,
            "record_limit": 40,
        },
        "person_voice": {
            "returned_count": person_voice_returned_count,
            "has_more": person_voice_has_more,
            "retrieval_complete": person_voice_source_status in {"available", "empty"} and person_voice_has_more is False,
            "status": person_voice_source_status,
            "record_limit": 100,
            "interpretation_limit": "Latest active entries are retained by field and source kind alongside the recent assertion window; the complete history remains in the Living Care Record.",
        },
        "documents": {
            "returned_count": len(documents),
            "has_more": documents_has_more,
            "retrieval_complete": _document_retrieval_complete(document_source_status, documents_has_more),
            "record_limit": 50,
            "interpretation_limit": "The bound applies to recent extraction records before filtering for document extractions.",
        },
        "open_questions": {
            "candidate_count": len(question_candidates) if question_rows is not None else None,
            "returned_count": len(question_items),
            "additional_ordinary_count": question_additional_count if question_rows is not None else None,
            "has_more": bool(question_additional_count) if question_rows is not None else None,
            "retrieval_complete": question_rows is not None,
            "display_limited": bool(question_additional_count) if question_rows is not None else False,
        },
        "contradictions": {
            "returned_count": len(contradiction_items),
            "has_more": contradictions_has_more,
            "retrieval_complete": contradiction_rows is not None and contradictions_has_more is False,
            "record_limit": 30,
        },
        "evidence_freshness_assessments": {
            "returned_count": len(freshness_assessments),
            "has_more": freshness_has_more,
            "retrieval_complete": freshness_schema_available and not freshness_has_more,
            "record_limit": 100,
        },
        "evidence_review_records": {
            "returned_count": len(evidence_review_records),
            "has_more": review_has_more,
            "retrieval_complete": evidence_review_status in {"available", "empty"} and not review_has_more,
            "status": evidence_review_status,
            "record_limit": 100,
        },
        "evidence_claim_assessments": {
            "returned_count": len(claim_assessments),
            "has_more": claim_has_more,
            "retrieval_complete": claim_assessment_status in {"available", "empty"} and not claim_has_more,
            "status": claim_assessment_status,
            "record_limit": 100,
        },
        "evidence_completeness_assessments": {
            "returned_count": len(completeness_assessments),
            "has_more": completeness_has_more,
            "retrieval_complete": completeness_status in {"available", "empty"} and not completeness_has_more,
            "status": completeness_status,
            "record_limit": 500,
        },
        "evidence_lineage": {
            "returned_count": len(evidence_lineage.get("groups", [])),
            "has_more": bool(lineage_scope.get("truncated")),
            "retrieval_complete": (
                lineage_scope.get("truncated") is False
                and lineage_dependency_review["checked"] is True
                and not pending_lineage_relationship_ids
                and evidence_lineage.get("status") not in {"failed", "unavailable"}
            ),
            "status": evidence_lineage.get("status"),
            "review_required_relationship_count": len(pending_lineage_relationship_ids),
            "dependency_review_checked": lineage_dependency_review["checked"] is True,
            "interpretation_limit": evidence_lineage.get("interpretation_limit"),
        },
    }
    appointment_related_open_loops = [
        item for item in open_loops
        if item.get("source_type") == "appointment_workspace_follow_up" or item.get("appointment_id")
    ]
    # Caregiver-recorded visit events are existing care history, not a new
    # appointment booking. Surface them as visit evidence when no appointment
    # row has been separately created.
    appointment_recorded_events = [
        item for item in event_items
        if str(item.get("event_type", "")).casefold() in {"appointment", "clinic_visit"}
        and str(item.get("information_status") or "").casefold() not in {
            "historical_event", "event_correction_pending", "event_currentness_unknown",
            "unprocessed_capture",
        }
    ]
    # The shared projection is not the only retrieval dependency. Legacy
    # person-scoped sources below are queried independently; any failed source
    # must affect the overall retrieval status instead of being presented as
    # an empty care record.
    source_retrieval_failures = []
    if fact_rows is None:
        source_retrieval_failures.append("care_facts")
    if open_loop_source_status == "failed":
        source_retrieval_failures.append("open_loops")
    if assertion_source_status == "failed":
        source_retrieval_failures.append("care_assertions")
    if person_voice_source_status == "failed":
        source_retrieval_failures.append("person_voice")
    if question_source_status == "failed":
        source_retrieval_failures.append("open_questions")
    if contradiction_source_status == "failed":
        source_retrieval_failures.append("contradictions")
    if document_source_status == "failed":
        source_retrieval_failures.append("documents")
    if evidence_review_status == "failed":
        source_retrieval_failures.append("evidence_review_records")
    if claim_assessment_status == "failed":
        source_retrieval_failures.append("evidence_claim_assessments")
    if completeness_status == "failed":
        source_retrieval_failures.append("evidence_completeness_assessments")
    if decision_source.get("status") == "failed":
        source_retrieval_failures.append("decisions")
    if outcome_source.get("status") == "failed":
        source_retrieval_failures.append("decision_outcomes")

    source_retrieval_partial = any(
        item.get("retrieval_complete") is False or item.get("has_more") is True
        for item in source_completeness.values()
        if isinstance(item, dict)
    )
    context_retrieval_failed = bool(
        living_care_record_context.get("retrieval_error")
        or living_care_record_context.get("schema_status") == "failed"
        or living_care_record_context.get("failed_sources")
        or source_retrieval_failures
    )
    context_retrieval_partial = bool(
        living_care_record_context.get("schema_status") != "complete"
        or living_care_record_context.get("missing_required_sources")
        or living_care_record_context.get("missing_optional_sources")
        or living_care_record_context.get("retrieval_projection_complete") is not True
        or source_retrieval_partial
    )
    # Appointment status and LCR retrieval health are separate dimensions.
    # A failed broad LCR projection must not erase a directly persisted,
    # person-scoped appointment follow-up already found from the authoritative
    # Open Loop store. Preserve known appointment facts; report retrieval health
    # independently in lcr_retrieval_status below.
    if next_appointment_row is not None and str(next_appointment_row.status).casefold() in {"cancelled", "canceled"}:
        appointment_context_code = "cancelled"
    elif next_appointment_row is not None and str(next_appointment_row.status).casefold() == "overdue":
        appointment_context_code = "overdue"
    elif next_appointment_row is not None and str(next_appointment_row.status).casefold() == "rescheduled":
        appointment_context_code = "rescheduled"
    elif next_appointment_row is not None and next_appointment_row.scheduled_at is None:
        appointment_context_code = "date_unknown"
    elif next_appointment_row is not None:
        appointment_context_code = "scheduled"
    elif any(str(item.get("status", "")).casefold() in {"cancelled", "canceled"} for item in appointment_items):
        appointment_context_code = "cancelled"
    elif any(str(item.get("status", "")).casefold() == "rescheduled" for item in appointment_items):
        appointment_context_code = "rescheduled"
    elif any(str(item.get("status", "")).casefold() in {"completed", "resolved", "historical"} for item in appointment_items):
        appointment_context_code = "occurred"
    elif appointment_need_items or appointment_related_open_loops:
        appointment_context_code = "follow_up_needed"
    elif isinstance(appointment_dependency_review, dict) and appointment_dependency_review.get("status") == "review_required":
        appointment_context_code = "appointment_needs_review"
    elif context_retrieval_failed:
        appointment_context_code = "retrieval_failed"
    elif appointment_items:
        appointment_context_code = "no_upcoming_appointment"
    elif appointment_recorded_events:
        appointment_context_code = "visit_recorded"
    else:
        appointment_context_code = "no_appointment_information"

    appointment_context_status = {
        "code": appointment_context_code,
        "has_appointment_information": bool(appointment_items or appointment_need_items or appointment_related_open_loops or appointment_recorded_events or (isinstance(appointment_dependency_review, dict) and appointment_dependency_review.get("withheld_record_count", 0))),
        "dependency_review_required": isinstance(appointment_dependency_review, dict) and appointment_dependency_review.get("status") == "review_required",
        "withheld_appointment_count": int(appointment_dependency_review.get("withheld_record_count", 0) or 0) if isinstance(appointment_dependency_review, dict) else 0,
        "date_known": (
            None if next_appointment_row is None
            else next_appointment_row.scheduled_at is not None
        ),
        "next_appointment_id": str(next_appointment_row.id) if next_appointment_row is not None else None,
        "interpretation_limit": (
            "A missing date remains unknown. No date, provider, attendance or booking confirmation is inferred."
        ),
    }
    lcr_retrieval_status = {
        "status": "failed" if context_retrieval_failed else "partial" if context_retrieval_partial else "complete",
        "schema_status": living_care_record_context.get("schema_status"),
        "scan_complete": living_care_record_context.get("retrieval_scan_complete") is True,
        "projection_complete": living_care_record_context.get("retrieval_projection_complete") is True,
        "evidence_lineage_status": evidence_lineage.get("status"),
        "evidence_lineage_review_required": evidence_lineage.get("review_required") is True,
        "evidence_lineage_dependency_review_checked": lineage_dependency_review["checked"] is True,
        "evidence_lineage_review_required_relationship_count": len(pending_lineage_relationship_ids),
        "failed_sources": list(dict.fromkeys(
            list(living_care_record_context.get("failed_sources", []) or [])
            + source_retrieval_failures
        )),
        "source_limits": [
            {
                "source_type": name,
                "status": source.get("status"),
                "dependency_review_status": (
                    source.get("dependency_review", {}).get("status")
                    if isinstance(source.get("dependency_review"), dict) else None
                ),
                "withheld_record_count": (
                    source.get("dependency_review", {}).get("withheld_record_count")
                    if isinstance(source.get("dependency_review"), dict) else None
                ),
                "interpretation_limit": source.get("interpretation_limit"),
            }
            for name, source in living_care_record_context.get("sources", {}).items()
            if isinstance(source, dict)
            and (
                source.get("status") in {"failed", "partial", "unsearchable", "unavailable_dependency_review"}
                or (
                    isinstance(source.get("dependency_review"), dict)
                    and source.get("dependency_review", {}).get("status") == "review_required"
                )
            )
            and source.get("interpretation_limit")
        ][:20],
        "dependency_review_limits": [
            {
                "source_type": name,
                "status": source["dependency_review"].get("status"),
                "withheld_record_count": source["dependency_review"].get("withheld_record_count"),
                "person_wide_barrier": source["dependency_review"].get("person_wide_barrier"),
            }
            for name, source in living_care_record_context.get("sources", {}).items()
            if isinstance(source, dict)
            and isinstance(source.get("dependency_review"), dict)
            and source["dependency_review"].get("status") == "review_required"
        ][:20],
        "missing_required_sources": living_care_record_context.get("missing_required_sources", []),
        "missing_optional_sources": living_care_record_context.get("missing_optional_sources", []),
        "retrieval_error": (
            living_care_record_context.get("retrieval_error")
            or ("appointment_preparation_source_retrieval_failed" if source_retrieval_failures else None)
        ),
    }

    return {
        "person_scope_verified": True,
        "person_id": person_id,
        "snapshot_at": now.isoformat(),
        "window_days": window_days,
        "read_only": True,
        "updates_lcr": False,
        "facts": facts,
        "events": event_items,
        "appointments": appointment_items,
        "next_appointment": next_appointment,
        "previous_appointment": ({
            "source_id": str(previous_appointment_row.id),
            "title": previous_appointment_row.title,
            "scheduled_at": _iso(previous_appointment_row.scheduled_at),
            "scheduled_date": previous_appointment_row.scheduled_date.isoformat() if previous_appointment_row.scheduled_date else None,
            "time_precision": previous_appointment_row.time_precision,
            "scheduled_at_timezone": previous_appointment_row.scheduled_at_timezone,
            "provider": previous_appointment_row.provider,
            "status": previous_appointment_row.status,
        } if previous_appointment_row is not None else None),
        "change_window": {
            "starts_at": _iso(change_window_start),
            "basis": change_window_basis,
            "interpretation_limit": "Recent changes start at the most recent recorded completed appointment when its date is known; otherwise the requested bounded recent window is used.",
        },
        "appointment_context_status": appointment_context_status,
        "appointment_related_open_loops": appointment_related_open_loops,
        "appointment_recorded_events": appointment_recorded_events,
        "lcr_retrieval_status": lcr_retrieval_status,
        "open_loops": open_loops,
        "prior_decisions": prior_decisions,
        "decision_outcomes": decision_outcomes,
        "care_intelligence_decisions": care_intelligence_decisions,
        "assertions": assertion_items,
        "open_questions": question_items,
        "appointment_needs": appointment_need_items,
        "contradictions": contradiction_items,
        "documents": documents,
        "source_completeness": source_completeness,
        "living_care_record_context": living_care_record_context,
        "evidence_lineage": evidence_lineage,
        "freshness_assessments": freshness_assessments,
        "evidence_review_records": evidence_review_records,
        "claim_assessments": claim_assessments,
        "completeness_assessments": completeness_assessments,
        "freshness_assessment_scope": {
            "status": (
                "unavailable_schema" if not freshness_schema_available
                else "latest_per_policy_for_linked_evidence" if referenced_evidence_ids
                else "not_applicable_no_linked_evidence"
            ),
            "bounded": True,
            "limit": 100,
            "history_complete": False,
            "interpretation_limit": "Full assessment history is available through the evidence-freshness history endpoint; this preparation view shows only the latest result per policy and linked evidence.",
        },
        "source_coverage": {
            # Keep this contract stable for the caregiver UI and downstream
            # consumers: empty means queried successfully with no matching rows;
            # unavailable means this source is not integrated or its schema is
            # absent; failed means the query itself could not be completed.
            "care_facts": (
                "failed" if fact_rows is None
                else "review_required" if not facts and isinstance(lcr_sources.get("facts"), dict)
                and lcr_sources.get("facts", {}).get("dependency_review", {}).get("status") == "review_required"
                else "available" if facts else "empty"
            ),
            "care_events": "available" if event_items else "empty",
            "appointments": (
                "review_required"
                if not appointment_items and isinstance(appointment_dependency_review, dict)
                and appointment_dependency_review.get("status") == "review_required"
                else "available" if appointment_items else "empty"
            ),
            "open_loops": open_loop_source_status,
            "decisions": decision_source.get("status", "unavailable"),
            "decision_outcomes": outcome_source.get("status", "unavailable"),
            "care_assertions": assertion_source_status,
            "person_voice": person_voice_source_status,
            "open_questions": question_source_status,
            "contradictions": contradiction_source_status,
            "evidence_freshness_assessments": (
                "unavailable" if not freshness_schema_available
                else "available" if freshness_assessments else "empty"
            ),
            "evidence_review_records": evidence_review_status,
            "evidence_claim_assessments": claim_assessment_status,
            "evidence_completeness_assessments": completeness_status,
            "medications_and_allergies": "unavailable",
            "documents": document_source_status,
            "community": "not_authorized",
        },
        "limitations": [
            "This is a source-linked preparation view, not a clinical assessment.",
            "Caregiver reports remain reports; no diagnosis, cause, medication instruction, or clinician finding is inferred.",
            "Missing or unavailable sources are not evidence that the information does not exist.",
        ],
    }


@router.patch("/appointments/{appointment_id}/booking-status")
def change_appointment_booking_status(
    appointment_id: str,
    payload: BookingStatusChange,
    request: Request,
    db: Session = Depends(get_db),
):
    """Persist an evidence-backed booking lifecycle transition for one appointment.

    This endpoint never books with a provider. It records caregiver-reported
    actions and requires source evidence before a booking can become confirmed.
    The appointment revision trigger captures the before/after state atomically.
    """
    person_id, caregiver_id = _scope(request, db)
    _require_appointment_permission(request, db, person_id, caregiver_id, "correct_records", read_only=False)
    session_token = require_request_session_token(request)
    session_token_hash = hashlib.sha256(session_token.encode("utf-8")).hexdigest()
    authenticated_session_id = db.query(AnonymousSession.id).filter(
        AnonymousSession.token_hash == session_token_hash,
        AnonymousSession.person_id == person_id,
        AnonymousSession.caregiver_id == caregiver_id,
        AnonymousSession.revoked_at.is_(None),
        AnonymousSession.expires_at > datetime.now(timezone.utc),
    ).scalar()
    if not authenticated_session_id:
        raise HTTPException(status_code=401, detail="A verified caregiver session is required")

    appointment = db.query(Appointment).filter(
        Appointment.id == appointment_id,
        Appointment.person_id == person_id,
    ).with_for_update().first()
    if appointment is None:
        raise HTTPException(status_code=404, detail="Appointment not found")

    current_revision = int(appointment.revision or 1)
    fingerprint_payload = {
        "appointment_id": appointment_id,
        "expected_revision": payload.expected_revision,
        "status": payload.status,
        "reason": payload.reason,
        "evidence": payload.evidence.model_dump(mode="json") if payload.evidence else None,
        "scheduled_at": payload.scheduled_at.isoformat() if payload.scheduled_at else None,
        "scheduled_date": payload.scheduled_date.isoformat() if payload.scheduled_date else None,
        "scheduled_at_timezone": payload.scheduled_at_timezone,
    }
    request_fingerprint = _request_fingerprint(fingerprint_payload)
    evidence_key = None
    if payload.idempotency_key:
        evidence_key = "appointment-booking:" + appointment_id + ":" + caregiver_id + ":" + hashlib.sha256(payload.idempotency_key.encode("utf-8")).hexdigest()[:32]
        prior_evidence = db.query(Evidence).filter(
            Evidence.person_id == person_id,
            Evidence.ingestion_key == evidence_key,
        ).first()
        if prior_evidence is not None:
            if prior_evidence.ingestion_request_sha256 != request_fingerprint:
                raise HTTPException(status_code=409, detail="This idempotency key was already used for different booking information")
            evidence_is_linked = str(prior_evidence.id) in {
                str(item) for item in (appointment.evidence_ids or []) if item
            }
            confirmation_matches = (
                payload.status == "confirmed"
                and appointment.booking_confirmation_evidence_id == prior_evidence.id
            ) or (
                payload.status != "confirmed"
                and appointment.booking_confirmation_evidence_id is None
            )
            if appointment.booking_status != payload.status or not evidence_is_linked or not confirmation_matches:
                raise HTTPException(status_code=409, detail="The original booking operation is no longer the current appointment state")
            return {
                "appointment_id": appointment_id,
                "booking_status": appointment.booking_status,
                "booking_confirmation_evidence_id": appointment.booking_confirmation_evidence_id,
                "booking_status_evidence_id": prior_evidence.id,
                "revision": current_revision,
                "idempotent_replay": True,
            }

    if payload.expected_revision != current_revision:
        raise HTTPException(status_code=409, detail={
            "code": "appointment_revision_conflict",
            "expected_revision": payload.expected_revision,
            "current_revision": current_revision,
            "message": "This appointment changed elsewhere. Reload it before recording a booking update.",
        })

    current_status = str(appointment.booking_status or "unverified_legacy")
    try:
        validate_booking_transition(current_status, payload)
    except ValueError as exc:
        raise HTTPException(status_code=409, detail={
            "code": "invalid_appointment_booking_transition",
            "current_status": current_status,
            "requested_status": payload.status,
            "message": str(exc),
        }) from exc

    timezone_name = payload.scheduled_at_timezone or appointment.scheduled_at_timezone
    if payload.scheduled_at is not None:
        if not timezone_name:
            raise HTTPException(
                status_code=422,
                detail="An exact rescheduled appointment time requires the clinic's IANA time zone.",
            )
        try:
            ZoneInfo(timezone_name)
        except (ZoneInfoNotFoundError, ValueError):
            raise HTTPException(
                status_code=422,
                detail="The appointment time zone must be a valid IANA time zone.",
            )

    booking_action_payload = {
        "appointment_id": appointment_id,
        "previous_booking_status": current_status,
        "new_booking_status": payload.status,
        "expected_revision": payload.expected_revision,
        "request_fingerprint": request_fingerprint,
        "scheduled_at": payload.scheduled_at.isoformat() if payload.scheduled_at else None,
        "scheduled_date": payload.scheduled_date.isoformat() if payload.scheduled_date else None,
        "scheduled_at_timezone": payload.scheduled_at_timezone,
        "confirmation_method": payload.evidence.confirmation_method if payload.evidence else None,
        "provider_reference_present": bool(payload.evidence and payload.evidence.provider_reference),
    }
    booking_operation = (
        "appointment.cancel" if payload.status == "cancelled" else "appointment.update"
    )
    booking_operation_key = (
        "appointment-booking-status:" + appointment_id + ":" + caregiver_id + ":" + request_fingerprint[:20]
    )
    record_caregiver_authored_operation(
        db, person_id=person_id, caregiver_id=caregiver_id,
        channel="appointments", intent="update_appointment_lifecycle",
        operation=booking_operation,
        source_text="Caregiver explicitly recorded an appointment booking-state change.",
        payload=booking_action_payload,
        idempotency_key=booking_operation_key,
        context_status="retrieved_complete", execute_now=False,
    )

    now = datetime.now(timezone.utc)
    # The PostgreSQL appointment revision trigger derives actor attribution
    # from transaction-local settings. Never accept this identity from payload.
    if db.get_bind().dialect.name == "postgresql":
        db.info["scal_person_id"] = person_id
        db.info["scal_caregiver_id"] = caregiver_id
        db.execute(text("""
            SELECT
                set_config('app.current_person_id', :person_id, true),
                set_config('app.current_caregiver_id', :caregiver_id, true),
                set_config('app.current_session_id', :session_id, true),
                set_config('app.current_actor_type', 'caregiver', true),
                set_config('app.audit_reason', :audit_reason, true),
                set_config('app.audit_source_type', 'caregiver_api', true),
                set_config('app.audit_source_id', :audit_source_id, true)
        """), {
            "person_id": person_id,
            "caregiver_id": caregiver_id,
            "session_id": str(authenticated_session_id),
            "audit_reason": payload.reason or ("caregiver recorded booking status: " + payload.status),
            "audit_source_id": str(getattr(request.state, "request_id", None) or appointment_id),
        })
    confirmation_evidence_id = None
    status_evidence_text = (
        (
            "Caregiver-reported provider booking confirmation. "
            f"Confirmation method: {payload.evidence.confirmation_method}. "
            f"Provider contact: {payload.evidence.provider_contact_name or 'not recorded'}. "
            f"Provider role: {payload.evidence.provider_contact_role or 'not recorded'}. "
            f"Provider reference: {payload.evidence.provider_reference or 'not recorded'}. "
            f"Caregiver notes: {payload.evidence.confirmation_notes or 'not recorded'}."
        )
        if payload.status == "confirmed"
        else (
            f"Caregiver recorded appointment booking status as '{payload.status}'. "
            f"Reason: {payload.reason or 'not recorded'}. "
            "This report does not establish that a provider confirmed an appointment."
        )
    )
    status_evidence = Evidence(
        person_id=person_id,
        type="note",
        evidence_kind="caregiver_report",
        epistemic_status="caregiver_reported",
        source_text=status_evidence_text,
        uploaded_by_caregiver_id=caregiver_id,
        reported_by_caregiver_id=caregiver_id,
        collected_by_caregiver_id=caregiver_id,
        reported_by_label="Caregiver",
        source_type=(
            "appointment_booking_confirmation"
            if payload.status == "confirmed"
            else "appointment_booking_status_report"
        ),
        origin_channel="appointment_workspace",
        collection_method=(
            payload.evidence.confirmation_method if payload.evidence else "caregiver_status_entry"
        ),
        occurred_at=payload.evidence.confirmed_at if payload.evidence else None,
        collected_at=now,
        reported_at=now,
        time_provenance=(
            "caregiver_reported" if payload.evidence else "server_recorded_at"
        ),
        original_source_reference=(
            payload.evidence.provider_reference if payload.evidence else None
        ),
        ingestion_key=evidence_key or ("appointment-booking:" + appointment_id + ":" + str(uuid.uuid4())),
        ingestion_request_sha256=request_fingerprint,
    )
    db.add(status_evidence)
    db.flush()
    status_evidence_id = str(status_evidence.id)
    appointment.evidence_ids = list(dict.fromkeys([
        *(str(item) for item in (appointment.evidence_ids or []) if item),
        status_evidence_id,
    ]))
    if payload.status == "confirmed":
        confirmation_evidence_id = status_evidence_id
        appointment.booking_confirmation_evidence_id = confirmation_evidence_id
    else:
        appointment.booking_confirmation_evidence_id = None

    if payload.scheduled_at is not None:
        appointment.scheduled_at = payload.scheduled_at
        appointment.scheduled_date = None
        appointment.scheduled_at_timezone = timezone_name
    elif payload.scheduled_date is not None:
        appointment.scheduled_date = payload.scheduled_date
        appointment.scheduled_at = None
        appointment.scheduled_at_timezone = None
    appointment.booking_status = payload.status
    appointment.booking_status_reason = payload.reason
    appointment.booking_status_changed_at = now

    try:
        db.flush()
        db.refresh(appointment)
        governed_booking = record_caregiver_authored_operation(
            db, person_id=person_id, caregiver_id=caregiver_id,
            channel="appointments", intent="update_appointment_lifecycle",
            operation=booking_operation,
            source_text="Caregiver explicitly recorded an appointment booking-state change.",
            payload=booking_action_payload,
            idempotency_key=booking_operation_key,
            result={
                "appointment_id": appointment_id,
                "booking_status": appointment.booking_status,
                "booking_status_evidence_id": status_evidence_id,
            },
            context_status="retrieved_complete", execute_now=True,
        )
        if not governed_booking.get("execution") or governed_booking["execution"].status != "verified":
            db.rollback()
            raise HTTPException(status_code=503, detail="CUAF could not verify the appointment booking-state change.")

        db.add(CuafAuditEvent(
            person_id=person_id,
            caregiver_id=caregiver_id,
            event_type="appointments.booking_status_changed",
            outcome="saved",
            policy_version=CUAF_POLICY_VERSION,
            details={
                "appointment_id": appointment_id,
                "from_status": current_status,
                "to_status": payload.status,
                "revision": int(appointment.revision or current_revision),
                "confirmation_evidence_id": confirmation_evidence_id,
                "booking_status_evidence_id": status_evidence_id,
                "reason": payload.reason,
                "actor_identity_source": "authenticated_session",
            },
        ))
        db.commit()
        db.refresh(appointment)
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(status_code=409, detail="The booking update conflicted with another saved operation. Reload the appointment.") from exc
    except Exception as exc:
        db.rollback()
        logger.exception("Appointment booking status update failed")
        raise HTTPException(status_code=503, detail="The booking update could not be saved. No confirmation should be assumed.") from exc

    return {
        "appointment_id": appointment_id,
        "booking_status": appointment.booking_status,
        "booking_confirmation_evidence_id": appointment.booking_confirmation_evidence_id,
        "booking_status_evidence_id": status_evidence_id,
        "scheduled_at": _iso(appointment.scheduled_at),
        "scheduled_date": _iso(appointment.scheduled_date),
        "revision": int(appointment.revision or current_revision),
        "idempotent_replay": False,
    }


@router.get("/{record_id}/outcome-draft")
def get_appointment_outcome_draft(record_id: str, request: Request, db: Session = Depends(get_db)):
    """Organize persisted appointment notes into a person-scoped, read-only outcome."""
    person_id, caregiver_id = _scope(request, db)
    _require_appointment_permission(request, db, person_id, caregiver_id, "view_lcr", read_only=True)
    row = db.query(AppointmentWorkspaceRecord).filter(
        AppointmentWorkspaceRecord.id == record_id,
        AppointmentWorkspaceRecord.person_id == person_id,
    ).first()
    if row is None:
        raise HTTPException(status_code=404, detail="Appointment workspace not found")

    payload = row.payload if isinstance(row.payload, dict) else {}
    fields = {
        "caregiver_report": (("caregiverReport", "caregiver_report"), "What the caregiver reported"),
        "professional_information": (("clinicianFindings", "clinician_findings"), "What the caregiver recorded about the professional's words"),
        "decisions": (("decisions",), "Decisions recorded by the caregiver"),
        "instructions": (("instructions",), "Instructions recorded by the caregiver"),
        "unanswered_questions": (("unanswered", "unanswered_questions"), "Questions still unanswered"),
        "medication_information": (("medicationReconciliation", "medication_reconciliation"), "Medication information and questions"),
        "pending_results": (("pendingResults", "pending_results"), "Results still expected"),
        "family_summary": (("familySummary", "family_summary"), "Information for the family"),
    }
    sections = {key: [] for key in fields}
    missing_information = []
    for key, (field_names, label) in fields.items():
        value = next((payload.get(field) for field in field_names if isinstance(payload.get(field), str) and payload.get(field).strip()), None)
        if isinstance(value, str) and value.strip():
            sections[key].append({
                "label": label, "text": value.strip(),
                "source_type": "caregiver_recorded",
                "source_record_id": row.id, "source_version": row.version_number,
                "epistemic_status": "caregiver_reported",
                "independently_verified": False,
            })
        else:
            missing_information.append(label)

    follow_ups = []
    raw_follow_ups = payload.get("followUps", payload.get("follow_ups"))
    if isinstance(raw_follow_ups, list):
        for item in raw_follow_ups:
            if not isinstance(item, dict):
                continue
            action = item.get("action")
            if isinstance(action, str) and action.strip():
                follow_ups.append({
                    "text": action.strip(),
                    "owner": item.get("owner") if isinstance(item.get("owner"), str) and item.get("owner").strip() else None,
                    "due": item.get("due") if isinstance(item.get("due"), str) and item.get("due").strip() else None,
                    "status": item.get("status") if isinstance(item.get("status"), str) and item.get("status").strip() else "not_recorded",
                    "source_type": "caregiver_recorded",
                    "source_record_id": row.id,
                    "epistemic_status": "caregiver_reported",
                })
    sections["follow_ups"] = follow_ups

    # Structured encounter details remain caregiver-reported. This projection
    # makes investigations, referrals and discharge instructions visible in
    # the same read-only outcome without promoting them to clinical facts.
    raw_interaction = payload.get("healthcareInteraction")
    healthcare_interaction = None
    if isinstance(raw_interaction, dict):
        list_fields = ("recommendations", "investigations", "referrals", "discharge_instructions", "questions")
        healthcare_interaction = {
            key: raw_interaction.get(key, [])
            for key in list_fields
            if isinstance(raw_interaction.get(key, []), list)
        }
        healthcare_interaction.update({
            key: raw_interaction.get(key)
            for key in ("type", "occurred_at", "provider", "facility", "reason", "summary", "admission_reason", "admitted_at", "discharged_at", "discharge_destination")
            if isinstance(raw_interaction.get(key), str)
        })
        healthcare_interaction.update({
            "source_type": "caregiver_recorded",
            "source_record_id": row.id,
            "source_record_version": row.version_number,
            "epistemic_status": "caregiver_reported",
            "independently_verified": False,
        })
    has_information = any(sections[key] for key in fields) or bool(follow_ups) or bool(healthcare_interaction)
    return {
        "record_id": row.id, "appointment_id": row.appointment_id,
        "healthcare_interaction": healthcare_interaction,
        "record_version": row.version_number, "workspace_status": row.status,
        "attendance_status": payload.get("attendanceStatus") or "not_recorded",
        "actual_visit_date": payload.get("actualVisitDate") or None,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "status": "ready_for_review" if has_information else "no_outcome_information",
        "read_only": True, "updates_lcr": False,
        "sections": sections, "missing_information": missing_information,
        "limitations": [
            "This view organizes only information already recorded in this appointment workspace.",
            "Statements about a professional remain caregiver-reported unless an original professional record is separately reviewed.",
            "Generating or viewing this draft does not change the Living Care Record.",
        ],
    }



class AppointmentOutcomeReview(BaseModel):
    decision: str
    understanding_confirmed: bool = False
    corrected_text: Optional[str] = Field(default=None, min_length=1, max_length=4000)
    correction_context: Optional[str] = Field(default=None, max_length=4000)


def _appointment_proposal_json(proposal: AIOutputLCRProposal) -> dict:
    return {
        "id": proposal.id,
        "status": proposal.status,
        "proposal_type": proposal.proposal_type,
        "proposed_change": proposal.proposed_change_json or {},
        "candidate_index": proposal.candidate_index,
        "proposal_version": proposal.proposal_version,
        "created_at": _iso(proposal.created_at),
    }


def _appointment_proposal_id(record_id: str, revision: int, candidate_index: int, version: int) -> str:
    return str(uuid.uuid5(
        uuid.NAMESPACE_URL,
        f"solenos:appointment-workspace:{record_id}:revision:{revision}:candidate:{candidate_index}:version:{version}",
    ))


def _appointment_source_text(revision_payload: dict, pointer: dict) -> Optional[str]:
    field_name = pointer.get("field_name")
    if not isinstance(field_name, str):
        return None
    value = revision_payload.get(field_name)
    if isinstance(value, str):
        return value.strip() or None
    return None


def _parse_appointment_event_time(value: Optional[str]):
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else None


@router.post("/{record_id}/outcome-proposals")
def create_appointment_outcome_proposals(record_id: str, request: Request, db: Session = Depends(get_db)):
    """Create idempotent, review-required LCR candidates from an immutable workspace revision."""
    person_id, caregiver_id = _scope(request, db)
    _require_appointment_permission(request, db, person_id, caregiver_id, "view_lcr", read_only=True)
    _require_appointment_permission(request, db, person_id, caregiver_id, "add_evidence", read_only=False)
    row = db.query(AppointmentWorkspaceRecord).filter(
        AppointmentWorkspaceRecord.id == record_id,
        AppointmentWorkspaceRecord.person_id == person_id,
    ).with_for_update().first()
    if row is None:
        raise HTTPException(status_code=404, detail="Appointment workspace not found")
    revision = db.query(AppointmentWorkspaceRevision).filter(
        AppointmentWorkspaceRevision.record_id == row.id,
        AppointmentWorkspaceRevision.person_id == person_id,
        AppointmentWorkspaceRevision.revision_number == row.version_number,
    ).first()
    if revision is None:
        raise HTTPException(status_code=409, detail="The current appointment revision is unavailable for review")

    payload = revision.payload if isinstance(revision.payload, dict) else {}
    field_candidates = (
        (("caregiverReport", "caregiver_report"), "caregiver_report", "Caregiver report"),
        (("clinicianFindings", "clinician_findings"), "professional_information", "Professional information recorded by caregiver"),
        (("decisions",), "decision", "Decision recorded by caregiver"),
        (("instructions",), "instruction", "Instruction recorded by caregiver"),
        (("medicationReconciliation", "medication_reconciliation"), "medication_information", "Medication information recorded by caregiver"),
        (("pendingResults", "pending_results"), "pending_result", "Pending result recorded by caregiver"),
    )
    candidates = []
    index = 0
    for field_names, assertion_field, label in field_candidates:
        field_name = next((name for name in field_names if isinstance(payload.get(name), str) and payload.get(name).strip()), None)
        if field_name is None:
            continue
        value = payload[field_name]
        candidates.append({
            "candidate_index": index,
            "field": assertion_field,
            "label": label,
            "source_pointer": {"field_name": field_name},
            "source_quote": value.strip(),
        })
        index += 1

    # Medication reconciliation notes are compared only with the person's
    # current, caregiver-reviewed medication projection. A unique exact name
    # match can create a professional clarification after caregiver acceptance;
    # it never changes the medication assertion itself.
    active_medication_matches = []
    if any(candidate.get("field") == "medication_information" for candidate in candidates):
        try:
            from app.api.care_continuity import current_medication_records
            active_medication_matches = current_medication_records(request, db, include_inactive=True).get("medications", [])
        except Exception:
            logger.exception("Current medication projection unavailable during appointment reconciliation")
            active_medication_matches = []
    for candidate in candidates:
        if candidate.get("field") != "medication_information":
            continue
        quote = str(candidate.get("source_quote") or "")
        candidate["reported_change_kind"] = _appointment_medication_change_kind(quote)
        candidate["change_language_detected"] = candidate["reported_change_kind"] is not None
        candidate["reported_change_fields"] = [
            field for field, pattern in (
                ("dose", r"\b(?:dose|dosage)\b"),
                ("strength", r"\bstrength\b"),
                ("route", r"\broute\b"),
                ("frequency", r"\bfrequency\b"),
                ("schedule", r"\bschedule\b"),
                ("formulation", r"\bformulation\b"),
            )
            if re.search(pattern, quote, re.I)
        ]
        if not candidate["change_language_detected"]:
            candidate["medication_match_status"] = "no_change_language"
            continue
        match_status, match, matches = _match_appointment_medication_records(
            quote, active_medication_matches
        )
        candidate["medication_match_status"] = match_status
        if match is not None:
            candidate["matched_lcr_medication_status"] = str(match.get("status") or "unknown")
            candidate["matched_lcr_medication_id"] = str(match.get("medication_id") or "")
            candidate["matched_lcr_medication_name"] = str(match.get("name") or "")
            candidate["matched_lcr_medication_status_assertion_id"] = (
                (match.get("assertion_refs") or {}).get("status")
                if isinstance(match.get("assertion_refs"), dict) else None
            )

    created = []
    for candidate in candidates:
        proposal_id = _appointment_proposal_id(row.id, row.version_number, candidate["candidate_index"], 1)
        proposal = db.query(AIOutputLCRProposal).filter(
            AIOutputLCRProposal.id == proposal_id,
            AIOutputLCRProposal.person_id == person_id,
        ).first()
        if proposal is None:
            proposal = AIOutputLCRProposal(
                id=proposal_id,
                person_id=person_id,
                caregiver_id=caregiver_id,
                proposal_type="appointment_workspace_outcome",
                proposed_change_json={
                    "asserted_value": candidate["source_quote"],
                    "source_quote": candidate["source_quote"],
                    "source_record_id": row.id,
                    "source_record_version": row.version_number,
                    "source_pointer": candidate["source_pointer"],
                    "field": candidate["field"],
                    "label": candidate["label"],
                    "event_time_text": payload.get("actualVisitDate") if isinstance(payload.get("actualVisitDate"), str) else payload.get("actual_visit_date") if isinstance(payload.get("actual_visit_date"), str) else None,
                    "epistemic_status": "caregiver_reported",
                    "independently_verified": False,
                    "medication_match_status": candidate.get("medication_match_status"),
                    "matched_lcr_medication_id": candidate.get("matched_lcr_medication_id"),
                    "matched_lcr_medication_name": candidate.get("matched_lcr_medication_name"),
                    "matched_lcr_medication_status": candidate.get("matched_lcr_medication_status"),
                    "matched_lcr_medication_status_assertion_id": candidate.get("matched_lcr_medication_status_assertion_id"),
                    "change_language_detected": candidate.get("change_language_detected", False),
                    "reported_change_kind": candidate.get("reported_change_kind"),
                    "reported_change_fields": candidate.get("reported_change_fields", []),
                },
                source_event_ids_json=[],
                source_evidence_ids_json=[],
                rationale="Extracted from a persisted appointment workspace revision. Caregiver review is required before adding a source-attributed assertion to the LCR.",
                uncertainty_json={"semantic_grounding": "exact_workspace_field", "clinical_verification": "not_performed"},
                source_conversation_id=None,
                source_message_id=None,
                candidate_index=candidate["candidate_index"],
                proposal_version=1,
                status="pending_authorization",
            )
            db.add(proposal)
            db.flush()
        created.append(_appointment_proposal_json(proposal))

    db.commit()
    return {
        "record_id": row.id,
        "source_record_version": row.version_number,
        "items": created,
        "count": len(created),
        "written_to_lcr": False,
        "review_required": True,
        "limitations": [
            "Candidates quote only persisted caregiver-entered workspace fields.",
            "Professional statements remain caregiver-reported unless an original professional source is separately reviewed.",
            "Acceptance creates a caregiver-reviewed assertion, not a clinically verified fact.",
            "Follow-up actions and unanswered questions are not converted into care assertions.",
        ],
    }


@router.get("/{record_id}/outcome-proposals")
def list_appointment_outcome_proposals(record_id: str, request: Request, db: Session = Depends(get_db)):
    person_id, caregiver_id = _scope(request, db)
    _require_appointment_permission(request, db, person_id, caregiver_id, "view_lcr", read_only=True)
    row = db.query(AppointmentWorkspaceRecord.id).filter(
        AppointmentWorkspaceRecord.id == record_id,
        AppointmentWorkspaceRecord.person_id == person_id,
    ).first()
    if row is None:
        raise HTTPException(status_code=404, detail="Appointment workspace not found")
    scoped_proposals = db.query(AIOutputLCRProposal).filter(
        AIOutputLCRProposal.person_id == person_id,
        AIOutputLCRProposal.proposal_type == "appointment_workspace_outcome",
    ).order_by(AIOutputLCRProposal.created_at.desc()).limit(500).all()
    proposals = [
        item for item in scoped_proposals
        if (item.proposed_change_json or {}).get("source_record_id") == record_id
    ][:100]
    proposals.sort(key=lambda item: (item.candidate_index, item.proposal_version))
    return {"items": [_appointment_proposal_json(item) for item in proposals], "append_only_decisions": True}


@router.post("/{record_id}/outcome-proposals/{proposal_id}/review")
def review_appointment_outcome_proposal(
    record_id: str,
    proposal_id: str,
    payload: AppointmentOutcomeReview,
    request: Request,
    db: Session = Depends(get_db),
):
    person_id, caregiver_id = _scope(request, db)
    _require_appointment_permission(request, db, person_id, caregiver_id, "view_lcr", read_only=True)
    _require_appointment_permission(request, db, person_id, caregiver_id, "add_evidence", read_only=False)
    decision = (payload.decision or "").strip().lower()
    if decision not in {"accept", "correct", "reject"}:
        raise HTTPException(status_code=422, detail="Decision must be accept, correct, or reject")
    if decision in {"accept", "correct"} and payload.understanding_confirmed is not True:
        raise HTTPException(status_code=409, detail="Review and confirm the appointment outcome interpretation before accepting or correcting it.")

    record = db.query(AppointmentWorkspaceRecord).filter(
        AppointmentWorkspaceRecord.id == record_id,
        AppointmentWorkspaceRecord.person_id == person_id,
    ).first()
    if record is None:
        raise HTTPException(status_code=404, detail="Appointment workspace not found")
    workspace_freshness = _record_out(record, db).get("source_freshness", {})
    if workspace_freshness.get("status") != "current":
        raise HTTPException(
            status_code=409,
            detail="This appointment workspace is stale or cannot be revalidated. Update the workspace and generate a new outcome review.",
        )
    proposal = db.query(AIOutputLCRProposal).filter(
        AIOutputLCRProposal.id == proposal_id,
        AIOutputLCRProposal.person_id == person_id,
        AIOutputLCRProposal.proposal_type == "appointment_workspace_outcome",
    ).with_for_update().first()
    if proposal is None or (proposal.proposed_change_json or {}).get("source_record_id") != record_id:
        raise HTTPException(status_code=404, detail="Appointment outcome proposal not found")

    original = dict(proposal.proposed_change_json or {})
    revision_number = original.get("source_record_version")
    revision = db.query(AppointmentWorkspaceRevision).filter(
        AppointmentWorkspaceRevision.record_id == record_id,
        AppointmentWorkspaceRevision.person_id == person_id,
        AppointmentWorkspaceRevision.revision_number == revision_number,
    ).first()
    if revision is None:
        raise HTTPException(status_code=409, detail="The original appointment workspace revision is unavailable")
    if (
        record.version_number is None
        or revision_number is None
        or int(record.version_number) != int(revision_number)
    ):
        raise HTTPException(
            status_code=409,
            detail="This appointment outcome was generated from a superseded workspace revision. Generate a new review from the current workspace.",
        )
    source_quote = original.get("source_quote")
    actual_source = _appointment_source_text(
        revision.payload if isinstance(revision.payload, dict) else {},
        original.get("source_pointer") if isinstance(original.get("source_pointer"), dict) else {},
    )
    if not isinstance(source_quote, str) or not actual_source or source_quote != actual_source:
        raise HTTPException(status_code=409, detail="The proposal no longer matches its persisted appointment source revision")
    try:
        record_care_dependency_reassessment_review(
            db,
            person_id=person_id,
            dependent_type="appointment_workspace_record",
            dependent_id=record_id,
            caregiver_id=caregiver_id,
            review_outcome={
                "accept": "reviewed_current",
                "correct": "reviewed_corrected",
                "reject": "reviewed_rejected",
            }[decision],
        )
    except Exception as exc:
        raise HTTPException(
            status_code=409,
            detail="This appointment outcome depends on care information that changed. Refresh the workspace and generate a new outcome review.",
        ) from exc
    if decision in {"accept", "correct"}:
        db.add(CuafAuditEvent(
            person_id=person_id, caregiver_id=caregiver_id,
            event_type="appointments.outcome_understanding",
            outcome="confirmed",
            policy_version=CUAF_POLICY_VERSION,
            details={
                "workspace_id": record_id,
                "workspace_revision_id": revision.id,
                "proposal_id": proposal.id,
                "source_quote_sha256": hashlib.sha256(source_quote.encode("utf-8")).hexdigest(),
                "decision": decision,
            },
        ))

    terminal = {"accept": "accepted", "correct": "corrected", "reject": "rejected"}[decision]
    if proposal.status != "pending_authorization":
        if proposal.status != terminal:
            raise HTTPException(status_code=409, detail="This appointment outcome proposal already has a different review decision")
        existing_assertion = db.query(CareAssertion).filter(
            CareAssertion.source_proposal_id == proposal.id,
            CareAssertion.person_id == person_id,
        ).first()
        active_assertion = (
            existing_assertion is not None
            and existing_assertion.assertion_status not in {"rejected", "superseded", "retracted", "withdrawn"}
        )
        corrected_proposal = None
        if decision == "correct":
            next_id = _appointment_proposal_id(record_id, int(revision_number), int(proposal.candidate_index), int(proposal.proposal_version) + 1)
            corrected_proposal = db.query(AIOutputLCRProposal).filter(
                AIOutputLCRProposal.id == next_id,
                AIOutputLCRProposal.person_id == person_id,
                AIOutputLCRProposal.proposal_type == "appointment_workspace_outcome",
            ).first()
            if corrected_proposal is None:
                raise HTTPException(status_code=409, detail="The saved correction proposal is unavailable")
            corrected_change = corrected_proposal.proposed_change_json or {}
            if (
                corrected_change.get("asserted_value") != (payload.corrected_text or "").strip()
                or corrected_change.get("correction_context") != (payload.correction_context or "").strip()
            ):
                raise HTTPException(status_code=409, detail="This proposal already has a different correction decision")
        return {
            "proposal": _appointment_proposal_json(proposal),
            "corrected_proposal": _appointment_proposal_json(corrected_proposal) if corrected_proposal else None,
            "decision": decision,
            "assertion_id": existing_assertion.id if active_assertion else None,
            "written_to_lcr": bool(active_assertion),
            "idempotent_replay": True,
        }

    now = datetime.now(timezone.utc)
    assertion_id = None
    corrected_proposal = None
    if decision == "reject":
        proposal.status = "rejected"
        db.add(AIOutputLCRDecision(
            id=str(uuid.uuid4()), proposal_id=proposal.id, person_id=person_id,
            reviewer_caregiver_id=caregiver_id, decision="rejected",
            rationale="Caregiver rejected this appointment outcome candidate; no LCR assertion was created.",
            created_at=now,
        ))
    elif decision == "correct":
        corrected_text = (payload.corrected_text or "").strip()
        correction_context = (payload.correction_context or "").strip()
        if not corrected_text or not correction_context or corrected_text not in correction_context:
            raise HTTPException(status_code=422, detail="Correction text must be explicitly included in the caregiver's correction context")
        next_version = int(proposal.proposal_version or 1) + 1
        next_id = _appointment_proposal_id(record_id, int(revision_number), int(proposal.candidate_index), next_version)
        corrected_proposal = db.query(AIOutputLCRProposal).filter(
            AIOutputLCRProposal.id == next_id,
            AIOutputLCRProposal.person_id == person_id,
        ).first()
        if corrected_proposal is None:
            corrected_proposal = AIOutputLCRProposal(
                id=next_id,
                person_id=person_id,
                caregiver_id=caregiver_id,
                proposal_type="appointment_workspace_outcome",
                proposed_change_json={
                    **original,
                    "asserted_value": corrected_text,
                    "correction_context": correction_context,
                    "supersedes_proposal_id": proposal.id,
                    "epistemic_status": "caregiver_reported",
                    "independently_verified": False,
                },
                source_event_ids_json=list(proposal.source_event_ids_json or []),
                source_evidence_ids_json=list(proposal.source_evidence_ids_json or []),
                rationale="Caregiver correction preserved as a separate pending proposal; the original candidate and source revision remain unchanged.",
                uncertainty_json={**(proposal.uncertainty_json or {}), "correction_grounding": "explicit_caregiver_context", "clinical_verification": "not_performed"},
                source_conversation_id=None,
                source_message_id=None,
                candidate_index=proposal.candidate_index,
                proposal_version=next_version,
                status="pending_authorization",
            )
            db.add(corrected_proposal)
        proposal.status = "corrected"
        db.add(AIOutputLCRDecision(
            id=str(uuid.uuid4()), proposal_id=proposal.id, person_id=person_id,
            reviewer_caregiver_id=caregiver_id, decision="corrected",
            rationale=corrected_text,
            clarification_request=correction_context,
            created_at=now,
        ))
    else:
        accepted_value = (original.get("asserted_value") or "").strip()
        correction_context = (original.get("correction_context") or "").strip()
        if not accepted_value or (
            accepted_value != source_quote
            and (not correction_context or accepted_value not in correction_context)
        ):
            raise HTTPException(status_code=422, detail="Accepted text is not grounded in the persisted appointment source or caregiver correction context")
        assertion = db.query(CareAssertion).filter(
            CareAssertion.source_proposal_id == proposal.id,
            CareAssertion.person_id == person_id,
        ).first()
        expected_source_text = source_quote + (("\nCaregiver correction context: " + correction_context) if correction_context else "")
        if assertion is None:
            # The immutable appointment revision is promoted into a same-record
            # evidence object before the accepted assertion is written. This
            # gives the shared LCR reconciler a verifiable evidence ID rather
            # than treating proposal text alone as source evidence.
            evidence_key = f"appointment-outcome:{proposal.id}"[:128]
            source_evidence = db.query(Evidence).filter(
                Evidence.person_id == person_id,
                Evidence.ingestion_key == evidence_key,
            ).first()
            if source_evidence is None:
                source_evidence = Evidence(
                    person_id=person_id,
                    type="note",
                    evidence_kind="caregiver_report",
                    epistemic_status="caregiver_reported",
                    source_text=expected_source_text,
                    uploaded_by_caregiver_id=caregiver_id,
                    reported_by_caregiver_id=caregiver_id,
                    collected_by_caregiver_id=caregiver_id,
                    reported_by_label="Caregiver",
                    source_type="appointment_workspace_review",
                    origin_channel="appointment_workspace",
                    collection_method="caregiver_review",
                    ingestion_key=evidence_key,
                    ingestion_request_sha256=_request_fingerprint({
                        "proposal_id": proposal.id,
                        "source_text": expected_source_text,
                    }),
                )
                db.add(source_evidence)
                db.flush()
            assertion = create_assertion(
                db,
                CareAssertionCreate(
                    person_id=person_id,
                    subject_type="person",
                    subject_id=person_id,
                    field=str(original.get("field") or "appointment_observation"),
                    assertion_kind="time_bound_observation",
                    asserted_value=accepted_value,
                    source_label="Caregiver-reviewed appointment workspace",
                    source_text=expected_source_text,
                    source_proposal_id=proposal.id,
                    source_conversation_id=None,
                    source_message_id=None,
                    event_time_text=original.get("event_time_text"),
                    evidence_ids=[source_evidence.id],
                    review_after_days=30,
                    observed_at=_parse_appointment_event_time(original.get("event_time_text")),
                    created_by_caregiver_id=caregiver_id,
                    updated_by_caregiver_id=caregiver_id,
                ),
                commit=False,
            )
            assertion.assertion_status = "caregiver_reviewed"
        else:
            if (
                assertion.asserted_value != accepted_value
                or assertion.source_text != expected_source_text
                or assertion.source_proposal_id != proposal.id
            ):
                raise HTTPException(status_code=409, detail="An existing care-record assertion differs from this appointment proposal; it was not overwritten")
        source_evidence_id = next((str(value) for value in (assertion.evidence_ids or []) if value), None)
        source_evidence = db.query(Evidence).filter(
            Evidence.id == source_evidence_id,
            Evidence.person_id == person_id,
        ).first() if source_evidence_id else None
        if source_evidence is None:
            raise HTTPException(status_code=409, detail="The appointment outcome source evidence is unavailable.")
        cuaf_appointment_payload = {
            "subject_id": str(assertion.subject_id),
            "subject_type": str(assertion.subject_type),
            "assertion_kind": str(assertion.assertion_kind),
            "asserted_value": accepted_value,
            "workspace_id": record_id,
            "workspace_revision_id": revision.id,
            "proposal_id": proposal.id,
            "source_evidence_id": source_evidence.id,
            "source_quote_sha256": hashlib.sha256(source_quote.encode("utf-8")).hexdigest(),
            "asserted_value_sha256": hashlib.sha256(accepted_value.encode("utf-8")).hexdigest(),
            "field": str(original.get("field") or "appointment_observation"),
            "epistemic_status": "reported",
        }
        cuaf_appointment_idempotency = (
            "appointment-outcome-accept:" + str(proposal.id) + ":"
            + hashlib.sha256(accepted_value.encode("utf-8")).hexdigest()[:16]
        )
        record_caregiver_authored_operation(
            db, person_id=person_id, caregiver_id=caregiver_id,
            channel="appointments", intent="approve_appointment_outcome_report",
            operation="lcr.assertion.create",
            source_text="Caregiver reviewed and approved this appointment outcome report for the Care Record.",
            payload=cuaf_appointment_payload,
            idempotency_key=cuaf_appointment_idempotency,
            context_status="retrieved_partial", execute_now=False,
        )
        # The caregiver has explicitly reviewed this appointment report.
        # Keep it as a reported observation; proposal lineage does not make the
        # accepted report an AI inference or an independently verified fact.
        assertion.epistemic_state = "reported"

        # A caregiver-approved appointment report can raise a linked
        # professional clarification, but it never changes medication status.
        if (
            original.get("field") == "medication_information"
            and original.get("change_language_detected") is True
            and original.get("medication_match_status") in {
                "unique_current_medication_match",
                "unique_existing_medication_record_match",
            }
            and original.get("matched_lcr_medication_id")
        ):
            medication_id = str(original["matched_lcr_medication_id"])
            status_assertion_id = str(original.get("matched_lcr_medication_status_assertion_id") or "")
            status_claim = db.query(CareAssertion).filter(
                CareAssertion.id == status_assertion_id,
                CareAssertion.person_id == person_id,
                CareAssertion.subject_type.in_(("medication", "medications")),
                CareAssertion.subject_id == medication_id,
                CareAssertion.field.in_(("status", "medication_status")),
                CareAssertion.assertion_kind == "current_state",
                CareAssertion.assertion_status.in_(("accepted", "caregiver_reviewed")),
                CareAssertion.asserted_value.ilike(str(original.get("matched_lcr_medication_status") or "active")),
            ).with_for_update().first() if status_assertion_id else None
            source_evidence = db.query(Evidence).filter(
                Evidence.person_id == person_id,
                Evidence.ingestion_key == f"appointment-outcome:{proposal.id}"[:128],
            ).first()
            if status_claim is not None and source_evidence is not None:
                question_context = [{
                    "source_kind": "appointment_workspace",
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
