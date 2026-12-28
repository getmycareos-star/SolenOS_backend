"""Dedicated, person-scoped Daily Care Qwen retrieval and LCR review flow.

Qwen outputs are stored as reviewable CaptureAnalysis candidates. Only an explicit
caregiver approval creates a source-attributed CareAssertion; original capture
events and proposal review history remain intact.
"""
from __future__ import annotations

import copy
import hashlib
import json
import logging
import re
from datetime import datetime, timezone
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field
from sqlalchemy import func, or_, text
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.services.caregiver_permissions import require_caregiver_permission
from app.services.daily_capture_status import daily_capture_extraction_status
from app.models.anonymous_session import AnonymousSession
from app.models.care import CareEvent, Evidence as EvidenceModel, Correction
from app.models.time_location import Appointment
from app.models.capture_analysis import CaptureAnalysis
from app.models.qwen_background_job import QwenBackgroundJob
from app.models.care_continuity import CareAssertion
from app.schemas.care_continuity import CareAssertionCreate
from app.services.care_continuity import create_assertion
from app.services.cuaf import record_caregiver_authored_operation
from app.services.qwen_gateway import qwen_chat
from app.services.caregiver_language_boundary import contains_internal_caregiver_language
from app.services.document_access import document_evidence_predicate
from app.services.lcr_context import build_lcr_context, _expanded_search_terms
from app.services.wellbeing_intelligence import build_wellbeing_assessment
from app.services.response_length_policy import resolve_response_length_policy, response_exceeds_hard_maximum, is_critical_safety_message
from app.services.care_continuity_execution import execute_care_continuity_reconciliation

logger = logging.getLogger(__name__)


def
…[1 chars truncated — re-run with head/grep/tail for full output]…
d.prepare_lcr_proposals:
        for item in parsed["proposals"][:8]:
            if not isinstance(item, dict):
                continue
            source_ids = list(dict.fromkeys(str(value) for value in item.get("source_ids", []) if str(value) in allowed_ids))
            proposed_value = str(item.get("proposed_value") or "").strip()[:4000]
            if not proposed_value or not source_ids:
                continue
            proposals.append({
                "title": str(item.get("title") or "Suggested care update")[:240],
                "field": str(item.get("field") or "daily_care_observation")[:120],
                "proposed_value": proposed_value,
                "source_ids": source_ids,
                "uncertainty": str(item.get("uncertainty") or "Not specified")[:1000],
                "reason": str(item.get("reason") or "")[:1000],
                "review_status": "pending_review",
            })

    analysis_id = None
    if proposals:
        analysis = CaptureAnalysis(
            person_id=person_id,
            caregiver_id=caregiver_id,
            source_event_id=next((sid for p in proposals for sid in p["source_ids"] if any(r["source_type"] == "care_event" and r["source_id"] == sid for r in selected)), None),
            source_evidence_id=next((sid for p in proposals for sid in p["source_ids"] if any(r["source_type"] == "evidence" and r["source_id"] == sid for r in selected)), None),
            source_text=payload.question,
            extraction_status="available",
            candidates={"kind": "daily_care_qwen_lcr_proposals", "proposals": proposals},
            review_history=[],
        )
        db.add(analysis)
        db.commit()
        db.refresh(analysis)
        analysis_id = str(analysis.id)

    return {
        "status": "completed",
        "answer": parsed["answer"][:12000],
        "source_records": [
            {"source_type": row["source_type"], "source_id": row["source_id"],
             "date": row.get("occurred_at") or row.get("recorded_at") or row.get("uploaded_at") or row.get("scheduled_at"),
             "title": row.get("title") or row.get("source_label") or row.get("source_type"),
             "currentness_status": row.get("currentness_status"),
             "information_status": row.get("information_status"),
             "interpretation_limit": row.get("interpretation_limit")}
            for row in selected
        ],
        "proposal_analysis_id": analysis_id,
        "proposals": proposals,
        "wellbeing_assessment": bundle.get("wellbeing_assessment"),
        "history_scope": history_scope,
        "review_required": True,
        "written_to_lcr": False,
        "notice": "Qwen's answer is assistance, not an LCR fact. Proposed changes remain pending until a caregiver reviews them.",
    }


def _find_existing_daily_care_proposal_assertion(
    db: Session,
    *,
    person_id: str,
    field: str,
    asserted_value: str,
    source_ids: list[str],
    event_ids: list[str],
) -> CareAssertion | None:
    """Reuse an accepted proposal for the same source set instead of duplicating its LCR assertion.

    A row lock on CaptureAnalysis protects retries of one analysis only. Qwen can
    produce the same proposal in a later analysis, so PostgreSQL serializes the
    cross-analysis identity using a transaction-scoped advisory lock.
    """
    source_identity = sorted(set(str(value) for value in source_ids))
    lock_material = json.dumps(
        [person_id, field, asserted_value, source_identity],
        ensure_ascii=False,
        separators=(",", ":"),
    )
    lock_key = int.from_bytes(
        hashlib.sha256(lock_material.encode("utf-8")).digest()[:8],
        byteorder="big",
        signed=True,
    )
    if db.get_bind().dialect.name == "postgresql":
        db.execute(
            text("SELECT pg_advisory_xact_lock(:lock_key)"),
            {"lock_key": lock_key},
        )

    query = db.query(CareAssertion).filter(
        CareAssertion.person_id == person_id,
        CareAssertion.field == field,
        CareAssertion.asserted_value == asserted_value,
        CareAssertion.assertion_kind == "caregiver_reviewed_daily_care",
        CareAssertion.assertion_status.in_(("accepted", "caregiver_reviewed")),
    )
    if event_ids:
        query = query.filter(CareAssertion.source_event_id.in_(event_ids))
    for existing in query.order_by(CareAssertion.recorded_at.desc()).all():
        try:
            source_record = json.loads(existing.source_text or "{}")
        except (TypeError, ValueError, json.JSONDecodeError):
            continue
        original_proposal = source_record.get("original_proposal") if isinstance(source_record, dict) else None
        prior_source_ids = original_proposal.get("source_ids") if isinstance(original_proposal, dict) else None
        if not isinstance(prior_source_ids, list):
            continue
        if sorted(set(str(value) for value in prior_source_ids)) == source_identity:
            return existing
    return None


@router.post("/proposals/{analysis_id}/{proposal_index}/review")
def review_daily_care_lcr_proposal(
    analysis_id: str,
    proposal_index: int,
    payload: ProposalReview,
    request: Request,
    db: Session = Depends(get_db),
):
    person_id, caregiver_id = _identity(request, db)
    require_caregiver_permission(db, person_id, caregiver_id, "correct_records")
    analysis = db.query(CaptureAnalysis).filter(
        CaptureAnalysis.id == analysis_id,
        CaptureAnalysis.person_id == person_id,
    ).with_for_update().first()
    if analysis is None or not isinstance(analysis.candidates, dict) or analysis.candidates.get("kind") != "daily_care_qwen_lcr_proposals":
        raise HTTPException(status_code=404, detail="Daily Care proposal not found")
    # Detach JSON-backed candidates before mutation; SQLAlchemy does not track
    # in-place edits to nested JSON structures reliably.
    updated_candidates = copy.deepcopy(analysis.candidates)
    proposals = updated_candidates.get("proposals")
    if not isinstance(proposals, list) or proposal_index < 0 or proposal_index >= len(proposals):
        raise HTTPException(status_code=404, detail="Proposal not found")
    proposal = proposals[proposal_index]
    if payload.decision in {"accept", "correct"} and payload.understanding_confirmed is not True:
        raise HTTPException(status_code=409, detail="Review and confirm the Daily Care interpretation before accepting or correcting this proposal.")
    if proposal.get("review_status") not in {"pending_review", "corrected_pending_approval"}:
        if proposal.get("review_decision") != payload.decision:
            raise HTTPException(status_code=409, detail="This proposal already has a different final review decision")
        accepted_assertion = None
        if payload.decision == "accept" and proposal.get("accepted_assertion_id"):
            accepted_assertion = db.query(CareAssertion).filter(
                CareAssertion.id == proposal.get("accepted_assertion_id"),
                CareAssertion.person_id == person_id,
            ).first()
        active_assertion = (
            accepted_assertion is not None
            and accepted_assertion.assertion_status not in {"rejected", "superseded", "retracted", "withdrawn"}
        )
        return {
            "analysis_id": analysis_id,
            "change_intelligence_status": "not_recomputed",
            "proposal": proposal,
            "decision": payload.decision,
            "assertion_id": accepted_assertion.id if active_assertion else None,
            "review_history_count": len(analysis.review_history or []),
            "written_to_lcr": bool(active_assertion),
            "idempotent_replay": True,
        }

    original = dict(proposal)
    reused_existing_assertion = False
    evidence_ids: list[str] = []
    if payload.decision == "reject":
        proposal["review_status"] = "rejected_by_caregiver"
    elif payload.decision == "correct":
        corrected = (payload.corrected_value or "").strip()
        if not corrected:
            raise HTTPException(status_code=422, detail="A corrected value is required")
        proposal["proposed_value"] = corrected
        proposal["review_status"] = "corrected_pending_approval"
    else:
        # Accept only a pending or caregiver-corrected value. Source references
        # are revalidated against this session's person before any LCR write.
        source_ids = list(dict.fromkeys(str(value) for value in proposal.get("source_ids", [])))
        event_ids = sorted({
            str(row[0])
            for row in db.query(CareEvent.id).filter(
                CareEvent.person_id == person_id,
                CareEvent.id.in_(source_ids),
            ).all()
        }) if source_ids else []
        evidence_rows = db.query(EvidenceModel).filter(
            EvidenceModel.person_id == person_id,
            EvidenceModel.id.in_(source_ids),
            EvidenceModel.evidence_status.is_(None) | (EvidenceModel.evidence_status != "deleted_by_caregiver"),
        ).all() if source_ids else []
        evidence_ids = sorted(str(row.id) for row in evidence_rows)
        resolved_source_ids = set(event_ids) | set(evidence_ids)
        if not source_ids or set(source_ids) != resolved_source_ids:
            raise HTTPException(
                status_code=409,
                detail="Every proposal source must be available in this care record before it can be accepted",
            )
        if any(row.type == "document" for row in evidence_rows):
            require_caregiver_permission(db, person_id, caregiver_id, "view_documents")
        field = str(proposal.get("field") or "daily_care_observation")[:120]
        asserted_value = str(proposal.get("proposed_value") or "")[:4000]
        cuaf_daily_proposal_payload = {
            "subject_id": person_id,
            "subject_type": "person",
            "assertion_kind": "caregiver_reviewed_daily_care",
            "asserted_value": asserted_value,
            "analysis_id": analysis_id,
            "proposal_index": proposal_index,
            "source_ids": sorted(source_ids),
            "evidence_ids": sorted(evidence_ids),
            "field": field,
            "asserted_value_sha256": hashlib.sha256(asserted_value.encode("utf-8")).hexdigest(),
            "original_proposal_sha256": hashlib.sha256(json.dumps(original, sort_keys=True, ensure_ascii=False, default=str).encode("utf-8")).hexdigest(),
        }
        cuaf_daily_proposal_key = (
            "daily-care-intelligence-accept:" + str(analysis_id) + ":"
            + str(proposal_index) + ":"
            + hashlib.sha256(asserted_value.encode("utf-8")).hexdigest()[:16]
        )
        record_caregiver_authored_operation(
            db, person_id=person_id, caregiver_id=caregiver_id,
            channel="daily_care", intent="approve_daily_care_intelligence_proposal",
            operation="lcr.assertion.create",
            source_text="Caregiver reviewed and approved this Daily Care interpretation for the Care Record.",
            payload=cuaf_daily_proposal_payload,
            idempotency_key=cuaf_daily_proposal_key,
            context_status="retrieved_partial", execute_now=False,
        )
        assertion = _find_existing_daily_care_proposal_assertion(
            db,
            person_id=person_id,
            field=field,
            asserted_value=asserted_value,
            source_ids=source_ids,
            event_ids=event_ids,
        )
        if assertion is not None:
            reused_existing_assertion = True
        else:
            assertion = create_assertion(
                db,
                CareAssertionCreate(
                    person_id=person_id,
                    subject_type="person",
                    subject_id=person_id,
                    field=field,
                    assertion_kind="caregiver_reviewed_daily_care",
                    epistemic_state="inferred",
                    asserted_value=asserted_value,
                    source_event_id=event_ids[0] if event_ids else None,
                    source_label="Caregiver-reviewed Daily Care Qwen proposal",
                    source_text=json.dumps({"title": proposal.get("title"), "reason": proposal.get("reason"),
                                            "uncertainty": proposal.get("uncertainty"), "proposal_analysis_id": analysis_id,
                                            "proposal_index": proposal_index, "original_proposal": original}, ensure_ascii=False),
                    evidence_ids=evidence_ids,
                    created_by_caregiver_id=caregiver_id,
                    updated_by_caregiver_id=caregiver_id,
                ),
                commit=False,
            )
            assertion.assertion_status = "caregiver_reviewed"
        proposal["review_status"] = "accepted_by_caregiver"
        proposal["accepted_at"] = datetime.now(timezone.utc).isoformat()
        proposal["accepted_by_caregiver_id"] = caregiver_id
        proposal["accepted_assertion_id"] = str(assertion.id)

    proposal["review_decision"] = payload.decision
    review_event = {
        "proposal_index": proposal_index,
        "decision": payload.decision,
        "reason": payload.reason,
        "reviewed_at": datetime.now(timezone.utc).isoformat(),
        "reviewed_by_caregiver_id": caregiver_id,
        "original_proposal": original,
        "reviewed_proposal": dict(proposal),
        "reused_existing_assertion": reused_existing_assertion,
    }
    history = list(analysis.review_history or [])
    history.append(review_event)
    analysis.candidates = updated_candidates
    analysis.review_history = history
    db.add(analysis)
    change_intelligence_status = "not_required"
    execution = None
    if payload.decision == "accept":
        # Keep the caregiver-approved assertion, proposal review, source lineage,
        # shared question lifecycle and reconciliation in one transaction. A
        # failed reconciliation must not leave an accepted LCR write behind.
        try:
            db.flush()
            assertion_id = str(proposal.get("accepted_assertion_id") or "")
            if not assertion_id:
                raise RuntimeError("Accepted Daily Care proposal has no persisted assertion reference")
            persisted_assertion = db.query(CareAssertion.id).filter(
                CareAssertion.id == assertion_id,
                CareAssertion.person_id == person_id,
            ).first()
            if persisted_assertion is None:
                raise RuntimeError("Accepted Daily Care proposal assertion was not retained")
            governed_daily_proposal = record_caregiver_authored_operation(
                db, person_id=person_id, caregiver_id=caregiver_id,
                channel="daily_care", intent="approve_daily_care_intelligence_proposal",
                operation="lcr.assertion.create",
                source_text="Caregiver reviewed and approved this Daily Care interpretation for the Care Record.",
                payload=cuaf_daily_proposal_payload,
                idempotency_key=cuaf_daily_proposal_key,
                result={"assertion_id": assertion_id, "source_ids": sorted(source_ids)},
                context_status="retrieved_partial", execute_now=True,
            )
            if not governed_daily_proposal.get("execution") or governed_daily_proposal["execution"].status != "verified":
                raise RuntimeError("CUAF did not verify the approved Daily Care proposal assertion")
            execution = execute_care_continuity_reconciliation(
                db,
                person_id,
                workflow="daily_care_proposal_review",
                source_assertion_id=assertion_id,
                source_evidence_ids=evidence_ids,
            )
            db.commit()
            db.refresh(analysis)
            change_intelligence_status = "available"
        except Exception as exc:
            db.rollback()
            logger.exception("Daily Care proposal reconciliation failed for analysis %s", analysis_id)
            raise HTTPException(
                status_code=503,
                detail="The Daily Care review could not be committed with care-record reconciliation. Retry the review.",
            ) from exc
    else:
        db.commit()
        db.refresh(analysis)

    return {
        "analysis_id": analysis_id,
        "change_intelligence_status": change_intelligence_status,
        "care_continuity_execution": execution,
        "proposal": proposal,
        "decision": payload.decision,
        "review_history_count": len(history),
        "assertion_id": proposal.get("accepted_assertion_id") if payload.decision == "accept" else None,
        "written_to_lcr": payload.decision == "accept",
        "idempotent_replay": False,
        "reused_existing_assertion": reused_existing_assertion,
        "message": (
            (
                (
                    "This proposal matched an existing caregiver-reviewed care-record entry from the same source. No duplicate entry was created."
                    if reused_existing_assertion else
                    "Caregiver-approved proposal saved as a source-attributed LCR assertion. Original proposal and review history were preserved."
                )
                if change_intelligence_status == "available"
                else (
                    "The existing care-record entry was reused, but change and pattern assessments could not be refreshed. Retry reassessment; do not submit the proposal again."
                    if reused_existing_assertion else
                    "The assertion was saved, but change and pattern assessments could not be refreshed. Retry reassessment; do not submit the proposal again."
                )
            )
            if payload.decision == "accept" else
            "Review decision saved. No LCR assertion was created."
        ),
    }
