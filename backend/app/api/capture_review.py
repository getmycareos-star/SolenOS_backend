import copy
import hashlib
import logging
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy import func
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.models.anonymous_session import AnonymousSession
from app.models.capture_analysis import CaptureAnalysis
from app.models.care import CareEvent, Caregiver, Evidence as EvidenceModel
from app.models.care_continuity import CareAssertion, EvidenceObservation
from app.schemas.capture_review import CaptureCandidateReview, CaptureSourceAttributionReview, DailyCaptureDuplicateCheck
from app.schemas.care_continuity import CareAssertionCreate
from app.services.care_continuity import create_assertion
from app.services.cuaf import record_caregiver_authored_operation
from app.services.care_continuity_execution import execute_care_continuity_reconciliation
from app.services.lcr_context import build_lcr_context
from app.services.epistemic_contract import assertion_is_current_for_intelligence
from app.services.caregiver_permissions import require_caregiver_permission
from app.services.daily_capture_duplicates import extract_original_daily_note, find_daily_care_duplicate_candidates

router = APIRouter(tags=["capture review"])
logger = logging.getLogger(__name__)


def _session_scope(request: Request, db: Session) -> tuple[str, str]:
    person_id = getattr(request.state, "scoped_person_id", None)
    caregiver_id = getattr(request.state, "scoped_caregiver_id", None)
    if person_id and caregiver_id:
        require_caregiver_permission(db, str(person_id), str(caregiver_id), "view_lcr")
        return str(person_id), str(caregiver_id)

    scheme, _, token = request.headers.get("authorization", "").partition(" ")
    if scheme.lower() != "bearer" or not token.strip():
        raise HTTPException(status_code=401, detail="A valid SolenOS care session is required")
    token_hash = hashlib.sha256(token.strip().encode("utf-8")).hexdigest()
    session = db.query(AnonymousSession).filter(
        AnonymousSession.token_hash == token_hash,
        AnonymousSession.revoked_at.is_(None),
        AnonymousSession.expires_at > datetime.now(timezone.utc),
    ).first()
    if session is None:
        raise HTTPException(status_code=401, detail="Care session is invalid or expired")
    require_caregiver_permission(db, str(session.person_id), str(session.caregiver_id), "view_lcr")
    return str(session.person_id), str(session.caregiver_id)


@router.get("/capture/analyses/{analysis_id}")
def get_capture_analysis(
    analysis_id: str,
    request: Request,
    db: Session = Depends(get_db),
):
    """Return only the authenticated caregiver's persisted extraction and review state."""
    person_id, caregiver_id = _session_scope(request, db)
    require_caregiver_permission(db, person_id, caregiver_id, "view_lcr")
    analysis = db.query(CaptureAnalysis).filter(
        CaptureAnalysis.id == analysis_id,
        CaptureAnalysis.person_id == person_id,
    ).first()
    if analysis is None:
        raise HTTPException(status_code=404, detail="Capture analysis not found")
    candidates = analysis.candidates if isinstance(analysis.candidates, dict) else {}
    source_event = db.query(CareEvent).filter(
        CareEvent.id == analysis.source_event_id,
        CareEvent.person_id == person_id,
    ).first() if analysis.source_event_id else None
    source_evidence = db.query(EvidenceModel).filter(
        EvidenceModel.id == analysis.source_evidence_id,
        EvidenceModel.person_id == person_id,
        EvidenceModel.evidence_status.is_(None) | (EvidenceModel.evidence_status != "deleted_by_caregiver"),
    ).first() if analysis.source_evidence_id else None
    source_metadata = {
        "recorded_by_you": str(analysis.caregiver_id) == caregiver_id,
        "recorded_at": source_event.recorded_at.isoformat() if source_event and source_event.recorded_at else None,
        "event_time": source_event.occurred_at.isoformat() if source_event and source_event.occurred_at else None,
        "event_time_precision": source_event.occurred_at_precision if source_event else None,
        "event_time_timezone": source_event.occurred_at_timezone if source_event else None,
        "time_provenance": source_event.time_provenance if source_event else None,
        "reported_by_label": source_evidence.reported_by_label if source_evidence else None,
        "reported_by_current_caregiver": bool(
            source_evidence and source_evidence.reported_by_caregiver_id
            and str(source_evidence.reported_by_caregiver_id) == caregiver_id
        ),
        "source_text_sha256": (source_evidence.source_text_sha256 or hashlib.sha256((source_evidence.source_text or "").encode("utf-8")).hexdigest()) if source_evidence else None,
    }
    observations = candidates.get("observations")
    observations = observations if isinstance(observations, list) else []
    reviewable = any(
        isinstance(item, dict)
        and item.get("review_status", "pending_review") in {
            "pending_review", "corrected_pending_approval", "corrected_by_caregiver",
        }
        for item in observations
    )
    return {
        "analysis_id": str(analysis.id),
        "source": source_metadata,
        "extraction_status": analysis.extraction_status,
        "candidates": candidates,
        "execution_status": analysis.execution_status or {},
        "review_required": reviewable,
        "written_to_lcr": any(
            isinstance(item, dict) and item.get("review_status") == "accepted_by_caregiver"
            for item in observations
        ),
    }


@router.post("/capture/analyses/{analysis_id}/review")
def review_capture_candidate(
    analysis_id: str,
    payload: CaptureCandidateReview,
    request: Request,
    db: Session = Depends(get_db),
):
    person_id, caregiver_id = _session_scope(request, db)
    require_caregiver_permission(db, person_id, caregiver_id, "correct_records")
    analysis = (
        db.query(CaptureAnalysis)
        .filter(
            CaptureAnalysis.id == analysis_id,
            CaptureAnalysis.person_id == person_id,
        )
        .with_for_update()
        .first()
    )
    if analysis is None:
        # Do not disclose whether another care record or caregiver owns this analysis.
        raise HTTPException(status_code=404, detail="Capture analysis not found")
    if analysis.extraction_status != "available" or not isinstance(analysis.candidates, dict):
        logger.warning(
            "Capture analysis review unavailable: analysis_id=%s extraction_status=%s candidates_type=%s",
            analysis.id,
            analysis.extraction_status,
            type(analysis.candidates).__name__,
        )
        raise HTTPException(status_code=409, detail="No reviewable extraction candidates are available")

    candidates_payload = copy.deepcopy(analysis.candidates)
    observations = candidates_payload.get("observations")
    if not isinstance(observations, list) or payload.candidate_index >= len(observations):
        raise HTTPException(status_code=404, detail="Candidate not found")
    candidate = observations[payload.candidate_index]
    if not isinstance(candidate, dict):
        raise HTTPException(status_code=422, detail="Candidate data is invalid")

    # Every decision must be bound to the exact source quotation, subject,
    # and extracted observation shown to the caregiver. There is no legacy
    # snapshot-free review path.
    if (
        (candidate.get("source_quote") or "") != payload.expected_source_quote
        or (candidate.get("subject") or "") != payload.expected_subject
        or (candidate.get("observation") or "") != payload.expected_observation
        or (candidate.get("corrected_subject") or "") != (payload.expected_corrected_subject or "")
        or (candidate.get("corrected_observation") or "") != (payload.expected_corrected_observation or "")
    ):
        raise HTTPException(
            status_code=409,
            detail="This Daily Care suggestion changed after it was displayed. Refresh the saved care entry before deciding.",
        )

    if payload.decision in {"accept", "correct"} and payload.understanding_confirmed is not True:
        raise HTTPException(status_code=409, detail="Review and confirm the extracted Daily Care interpretation before accepting or correcting it.")
    prior_status = candidate.get("review_status", "pending_review")
    reviewable_statuses = {"pending_review", "corrected_pending_approval", "corrected_by_caregiver"}
    if prior_status not in reviewable_statuses:
        raise HTTPException(status_code=409, detail="This candidate already has a final review decision")

    original_candidate = copy.deepcopy(candidate)
    reviewed_at = datetime.now(timezone.utc).isoformat()
    assertion_id = None

    if payload.decision == "correct":
        # Keep model/original candidate fields immutable. Caregiver edits are
        # stored in separate fields and become authoritative only on acceptance.
        if payload.corrected_subject is not None:
            candidate["corrected_subject"] = payload.corrected_subject.strip()
        if payload.corrected_observation is not None:
            candidate["corrected_observation"] = payload.corrected_observation.strip()
        candidate["review_status"] = "corrected_pending_approval"
    elif payload.decision == "reject":
        candidate["review_status"] = "rejected_by_caregiver"
    else:
        # Only Daily Care observations may enter the LCR through this workflow.
        # Revalidate both source references against the authenticated care record.
        if not analysis.source_event_id:
            raise HTTPException(status_code=409, detail="The candidate has no persisted Daily Care source event")
        source_event = db.query(CareEvent).filter(
            CareEvent.id == analysis.source_event_id,
            CareEvent.person_id == person_id,
            CareEvent.event_type.in_({
                "structured_daily_capture", "quick_daily_checkin", "daily_care_entry",
            }),
        ).with_for_update().first()
        if source_event is None or str(source_event.created_by_caregiver_id) != str(analysis.caregiver_id):
            raise HTTPException(status_code=409, detail="The original Daily Care source could not be verified")

        if not analysis.source_evidence_id or analysis.source_evidence_id not in (source_event.evidence_ids or []):
            raise HTTPException(status_code=409, detail="The candidate is missing its original Daily Care evidence link")
        source_evidence = db.query(EvidenceModel).filter(
            EvidenceModel.id == analysis.source_evidence_id,
            EvidenceModel.person_id == person_id,
            EvidenceModel.reported_by_caregiver_id == analysis.caregiver_id,
            EvidenceModel.evidence_status.is_(None) | (EvidenceModel.evidence_status != "deleted_by_caregiver"),
        ).first()
        if source_evidence is None:
            raise HTTPException(status_code=409, detail="The Daily Care source evidence could not be verified")

        source_quote = candidate.get("source_quote")
        if (
            not isinstance(source_quote, str)
            or not source_quote.strip()
            or source_quote not in (source_evidence.source_text or "")
            or source_quote not in (source_event.description or "")
        ):
            raise HTTPException(
                status_code=409,
                detail="The candidate quotation does not match the preserved Daily Care source event and evidence; no LCR assertion was created",
            )

        subject = str(candidate.get("corrected_subject", candidate.get("subject")) or "").strip()
        observation = str(candidate.get("corrected_observation", candidate.get("observation")) or "").strip()
        if not observation:
            raise HTTPException(status_code=422, detail="The reviewed observation is empty")

        # Re-check provenance at the point of promotion, not only when Qwen
        # generated the candidate. The immutable source quote must still occur
        # verbatim in the persisted capture text. Uncorrected model wording must
        # be contained in that quote. A caregiver correction may differ, but is
        # recorded as a separate human-authored statement in the assertion trace.
        source_quote = candidate.get("source_quote")
        persisted_source = analysis.source_text or ""
        if (
            not isinstance(source_quote, str)
            or not source_quote.strip()
            or source_quote not in persisted_source
        ):
            raise HTTPException(
                status_code=409,
                detail="The candidate's original source passage could not be verified; no LCR assertion was created",
            )
        was_corrected = prior_status in {"corrected_pending_approval", "corrected_by_caregiver"}
        original_observation = str(candidate.get("observation") or "").strip()
        if not was_corrected and original_observation not in source_quote:
            raise HTTPException(
                status_code=409,
                detail="The extracted observation is not supported by its preserved source passage; no LCR assertion was created",
            )
        if was_corrected and observation != original_observation:
            candidate["accepted_correction"] = {
                "original_observation": original_observation,
                "caregiver_approved_observation": observation,
                "source_quote": source_quote,
                "correction_author": caregiver_id,
                "correction_approved_at": reviewed_at,
            }
        asserted_value = f"{subject}: {observation}" if subject else observation
        cuaf_capture_payload = {
            "analysis_id": analysis.id,
            "subject_id": person_id,
            "subject_type": "person",
            "field": (subject or "daily_care_observation")[:120],
            "assertion_kind": "time_bound_observation",
            "asserted_value": asserted_value,
            "source_event_id": str(source_event.id),
            "source_evidence_id": source_evidence.id,
            "evidence_ids": [str(source_evidence.id)],
            "candidate_index": payload.candidate_index,
            "source_quote_sha256": hashlib.sha256(source_quote.encode("utf-8")).hexdigest(),
            "asserted_value_sha256": hashlib.sha256(asserted_value.encode("utf-8")).hexdigest(),
            "subject": subject,
            "epistemic_status": "reported",
        }
        cuaf_capture_key = (
            "daily-capture-review:" + str(analysis.id) + ":"
            + str(payload.candidate_index) + ":"
            + hashlib.sha256(asserted_value.encode("utf-8")).hexdigest()[:16]
        )
        record_caregiver_authored_operation(
            db, person_id=person_id, caregiver_id=caregiver_id,
            channel="daily_care", intent="approve_extracted_daily_care_observation",
            operation="lcr.assertion.create",
            source_text="Caregiver reviewed and approved this extracted Daily Care observation for the Care Record.",
            payload=cuaf_capture_payload,
            idempotency_key=cuaf_capture_key,
            context_status="retrieved_partial", execute_now=False,
        )
        assertion = create_assertion(
            db,
            CareAssertionCreate(
                person_id=person_id,
                subject_type="person",
                subject_id=person_id,
                field=(subject or "daily_care_observation")[:120],
                assertion_kind="time_bound_observation",
                asserted_value=asserted_value[:4000],
                source_event_id=source_event.id,
                source_label="Caregiver-reported Daily Care observation; explicitly reviewed",
                source_text=source_evidence.source_text,
                evidence_ids=[source_evidence.id],
                observed_at=source_event.occurred_at,
                created_by_caregiver_id=caregiver_id,
            ),
            commit=False,
        )
        assertion.assertion_status = "caregiver_reviewed"
        assertion.updated_by_caregiver_id = caregiver_id
        db.flush()
        candidate["review_status"] = "accepted_by_caregiver"
        candidate["accepted_at"] = reviewed_at
        candidate["accepted_by_caregiver_id"] = caregiver_id
        assertion_id = assertion.id
        db.flush()
        persisted_assertion = db.query(CareAssertion.id).filter(
            CareAssertion.id == assertion.id,
            CareAssertion.person_id == person_id,
        ).first()
        if persisted_assertion is None:
            raise HTTPException(status_code=503, detail="The accepted Daily Care assertion could not be verified.")
        governed_capture_acceptance = record_caregiver_authored_operation(
            db, person_id=person_id, caregiver_id=caregiver_id,
            channel="daily_care", intent="approve_extracted_daily_care_observation",
            operation="lcr.assertion.create",
            source_text="Caregiver reviewed and approved this extracted Daily Care observation for the Care Record.",
            payload=cuaf_capture_payload,
            idempotency_key=cuaf_capture_key,
            result={"assertion_id": assertion.id, "source_event_id": source_event.id},
            context_status="retrieved_partial", execute_now=True,
        )
        if not governed_capture_acceptance.get("execution") or governed_capture_acceptance["execution"].status != "verified":
            raise HTTPException(status_code=503, detail="CUAF could not verify the accepted Daily Care observation.")

    candidate["reviewed_at"] = reviewed_at
    candidate["reviewed_by_caregiver_id"] = caregiver_id
    candidate["review_decision"] = payload.decision

    history = list(analysis.review_history or [])
    history.append({
        "candidate_index": payload.candidate_index,
        "decision": payload.decision,
        "reviewed_at": reviewed_at,
        "reviewed_by_caregiver_id": caregiver_id,
        "original_candidate": original_candidate,
        "reviewed_candidate": copy.deepcopy(candidate),
        "source_event_id": analysis.source_event_id,
        "source_evidence_id": analysis.source_evidence_id,
        "assertion_id": assertion_id,
    })
    analysis.candidates = candidates_payload
    analysis.review_history = history
    remaining_reviewable = [
        item for item in observations
        if isinstance(item, dict)
        and item.get("review_status", "pending_review") in reviewable_statuses
    ]
    if analysis.execution_status is None:
        analysis.execution_status = {
            "source_preservation": "verified",
            "evidence": "verified" if analysis.source_evidence_id else "not_applicable",
            "source_message": "not_applicable",
            "extraction": "available",
            "assessment": "pending",
            "review": "required",
            "reconciliation": "not_attempted",
            "longitudinal_retrieval": "not_verified",
        }
    else:
        analysis.execution_status = dict(analysis.execution_status)
    analysis.execution_status["review"] = (
        "required" if remaining_reviewable else "completed"
    )
    db.add(analysis)

    change_intelligence_status = "not_required"
    longitudinal_retrieval_status = "not_applicable"
    execution = None
    if payload.decision == "accept":
        try:
            execution = execute_care_continuity_reconciliation(
                db,
                person_id,
                workflow="daily_capture_review",
                # The authenticated caregiver is the reviewer; the coordinator
                # validates the original source creator against the persisted
                # event/evidence lineage, which may be another authorized member.
                source_caregiver_id=analysis.caregiver_id,
                source_event_id=analysis.source_event_id,
                source_evidence_id=analysis.source_evidence_id,
                stage_statuses={
                    "extraction": "available",
                    # This candidate has just received an explicit caregiver
                    # decision. Other unreviewed suggestions in the same
                    # extraction remain excluded; they must not block the
                    # accepted assertion from being reconciled.
                    "assessment": "available",
                    "review": "completed",
                },
            )
            if (
                execution.get("lifecycle_status") != "completed_in_caller_transaction"
                or execution.get("stages", {}).get("reconciliation")
                != "completed_in_caller_transaction"
            ):
                raise RuntimeError(
                    "Care-continuity coordinator did not stage reassessment"
                )
            # Keep analysis-level review progress separate from this
            # candidate's completed review. Pending sibling candidates are
            # still visible but cannot suppress the accepted candidate's
            # evidence-backed reassessment.
            analysis.execution_status = dict(execution["stages"])
            analysis.execution_status["review"] = (
                "required" if remaining_reviewable else "completed"
            )
            change_intelligence_status = "available"
        except Exception as exc:
            logger.exception(
                "Care-continuity reconciliation failed during accepted capture review"
            )
            db.rollback()
            raise HTTPException(
                status_code=503,
                detail="Care-continuity reconciliation failed; the review was not committed. Retry the review.",
            ) from exc

    # The accepted assertion, review decision, and reconciliation are committed
    # together. A failure cannot leave a caregiver-visible accepted review with
    # a silently stale longitudinal projection.
    db.commit()
    if execution is not None:
        execution["stages"]["transaction"] = "committed"
        if execution.get("lifecycle_status") == "completed_in_caller_transaction":
            execution["stages"]["reconciliation"] = "committed"
            execution["lifecycle_status"] = "committed"
        try:
            projection = build_lcr_context(
                db,
                person_id,
                caregiver_id=caregiver_id,
                limit_per_source=50,
            )
            assertion_items = (
                projection.get("sources", {}).get("assertions", {}).get("items", [])
                if isinstance(projection.get("sources"), dict)
                else []
            )
            assertion_retrieved = any(
                isinstance(item, dict)
                and str(item.get("id")) == str(assertion_id)
                and assertion_is_current_for_intelligence(item)
                for item in assertion_items
            )
            longitudinal_retrieval_status = (
                "verified"
                if assertion_retrieved and not projection.get("missing_required_sources")
                else "unavailable"
            )
        except Exception:
            longitudinal_retrieval_status = "unavailable"
        execution["stages"]["longitudinal_retrieval"] = longitudinal_retrieval_status
        analysis.execution_status = dict(execution["stages"])
        db.add(analysis)
        try:
            # This is a follow-up status write after the accepted assertion and
            # review decision have already committed atomically. Failure here
            # must not turn a durable caregiver acceptance into an HTTP error
            # that invites a duplicate retry.
            db.commit()
        except Exception:
            logger.exception(
                "Could not persist post-commit longitudinal retrieval status"
            )
            db.rollback()
            longitudinal_retrieval_status = "unavailable"
            execution["stages"]["longitudinal_retrieval"] = "unavailable"
    db.refresh(analysis)

    return {
        "analysis_id": analysis.id,
        "candidate": candidate,
        "review_decision": payload.decision,
        "source_event_id": analysis.source_event_id,
        "source_evidence_id": analysis.source_evidence_id,
        "assertion_id": assertion_id,
        "review_required": payload.decision != "accept" and payload.decision != "reject",
        "change_intelligence_status": change_intelligence_status,
        "care_continuity_execution": execution,
        "written_to_lcr": payload.decision == "accept",
        "longitudinal_retrieval_status": longitudinal_retrieval_status,
        "message": (
            "Caregiver-approved Daily Care observation saved as a source-linked LCR assertion."
            if payload.decision == "accept" and change_intelligence_status == "available"
            else "The LCR assertion was saved; derived change assessments need a separate retry."
            if payload.decision == "accept"
            else "Correction saved separately. The original observation is unchanged; the corrected candidate remains pending explicit approval."
            if payload.decision == "correct"
            else "Rejection recorded. No LCR assertion was created."
        ),
    }


@router.post("/capture/analyses/{analysis_id}/attribution")
def review_capture_source_attribution(
    analysis_id: str,
    payload: CaptureSourceAttributionReview,
    request: Request,
    db: Session = Depends(get_db),
):
    """Persist only caregiver-confirmed reporter/date metadata; never infer identity."""
    person_id, caregiver_id = _session_scope(request, db)
    require_caregiver_permission(db, person_id, caregiver_id, "correct_records")
    analysis = db.query(CaptureAnalysis).filter(
        CaptureAnalysis.id == analysis_id,
        CaptureAnalysis.person_id == person_id,
    ).with_for_update().first()
    if analysis is None:
        raise HTTPException(status_code=404, detail="Capture analysis not found")
    if not analysis.source_event_id or not analysis.source_evidence_id:
        raise HTTPException(status_code=409, detail="The original Daily Care source is unavailable")
    source_event = db.query(CareEvent).filter(
        CareEvent.id == analysis.source_event_id,
        CareEvent.person_id == person_id,
        CareEvent.event_type.in_({"structured_daily_capture", "quick_daily_checkin", "daily_care_entry"}),
    ).with_for_update().first()
    source_evidence = db.query(EvidenceModel).filter(
        EvidenceModel.id == analysis.source_evidence_id,
        EvidenceModel.person_id == person_id,
        EvidenceModel.evidence_status.is_(None) | (EvidenceModel.evidence_status != "deleted_by_caregiver"),
    ).with_for_update().first()
    if (
        source_event is None or source_evidence is None
        or source_evidence.id not in (source_event.evidence_ids or [])
        or str(source_event.created_by_caregiver_id) != str(analysis.caregiver_id)
    ):
        raise HTTPException(status_code=409, detail="The original Daily Care source could not be verified")

    source_fingerprint = source_evidence.source_text_sha256 or hashlib.sha256(
        (source_evidence.source_text or "").encode("utf-8")
    ).hexdigest()
    if source_fingerprint != payload.expected_source_text_sha256:
        raise HTTPException(status_code=409, detail="The original source changed. Reload the review before confirming these details.")

    caregiver = db.query(Caregiver).filter(
        Caregiver.id == caregiver_id,
        Caregiver.person_id == person_id,
    ).first()
    if caregiver is None:
        raise HTTPException(status_code=403, detail="The caregiver profile could not be verified")

    changes = {}
    existing_candidates = analysis.candidates if isinstance(analysis.candidates, dict) else {}
    existing_attribution = existing_candidates.get("source_attribution")
    existing_attribution = existing_attribution if isinstance(existing_attribution, dict) else {}
    if payload.confirm_reporter:
        reporter_label = (payload.reported_by_label or "").strip() or None
        changes["reported_by_label"] = {
            "before": source_evidence.reported_by_label,
            "suggested": existing_attribution.get("reporter_suggestion"),
            "source_phrase": existing_attribution.get("reporter_source_phrase"),
            "after": reporter_label,
        }
        source_evidence.reported_by_label = reporter_label
        # A free-text relationship/role label does not establish which account
        # or real-world individual made the report. Never assign a caregiver ID.
        previous_reporter_caregiver_id = source_evidence.reported_by_caregiver_id
        source_evidence.reported_by_caregiver_id = None
        if previous_reporter_caregiver_id is not None:
            changes["reported_by_caregiver_identity"] = {
                "before_caregiver_id": str(previous_reporter_caregiver_id),
                "after_caregiver_id": None,
                "reason": "Caregiver confirmed a free-text reporter label that does not establish account identity.",
            }

    if payload.confirm_event_date:
        accepted_assertion = db.query(CareAssertion.id).filter(
            CareAssertion.person_id == person_id,
            CareAssertion.source_event_id == source_event.id,
        ).first()
        if accepted_assertion and (
            source_event.occurred_at is None
            or source_event.occurred_at_precision in {"unknown", "legacy_unverified"}
        ):
            raise HTTPException(
                status_code=409,
                detail="This event date needs correction through the accepted care-record correction workflow because a detail has already been approved.",
            )
        if not caregiver.timezone_configured:
            raise HTTPException(status_code=409, detail="Set and confirm your time zone before saving a date from relative wording.")
        try:
            zone = ZoneInfo(caregiver.timezone)
            selected_date = date.fromisoformat(payload.event_date)
        except (ZoneInfoNotFoundError, ValueError, TypeError) as exc:
            raise HTTPException(status_code=422, detail="The selected date or caregiver time zone is invalid.") from exc
        if source_event.occurred_at is not None and source_event.occurred_at_precision not in {"unknown", "legacy_unverified"}:
            existing_event_time = source_event.occurred_at
            if existing_event_time.tzinfo is None:
                existing_event_time = existing_event_time.replace(tzinfo=timezone.utc)
            existing_local_date = existing_event_time.astimezone(zone).date()
            if existing_local_date != selected_date:
                raise HTTPException(status_code=409, detail="A different event date is already recorded. Correct that date through the existing care-record correction workflow.")
            changes["event_date"] = {
                "before": existing_local_date.isoformat(),
                "after": selected_date.isoformat(),
                "source_phrase": existing_attribution.get("event_time_phrase"),
                "suggested_date": existing_attribution.get("suggested_event_date"),
                "timezone": source_event.occurred_at_timezone or caregiver.timezone,
                "precision": source_event.occurred_at_precision,
                "already_recorded": True,
            }
        else:
            event_instant = datetime.combine(selected_date, time.min, tzinfo=zone).astimezone(timezone.utc)
            changes["event_date"] = {
                "before": source_event.occurred_at.isoformat() if source_event.occurred_at else None,
                "after": selected_date.isoformat(),
                "source_phrase": existing_attribution.get("event_time_phrase"),
                "suggested_date": existing_attribution.get("suggested_event_date"),
                "timezone": caregiver.timezone,
                "precision": "date",
            }
            source_event.occurred_at = event_instant
            source_event.occurred_at_precision = "date"
            source_event.occurred_at_timezone = caregiver.timezone
            source_event.time_provenance = "caregiver_confirmed_from_original_capture"
            source_evidence.occurred_at = event_instant
            source_evidence.occurred_at_precision = "date"
            source_evidence.occurred_at_timezone = caregiver.timezone
            source_evidence.time_provenance = "caregiver_confirmed_from_original_capture"

            # Evidence observations are append-only. Create corrected versions
            # so current projections use the caregiver-confirmed event date while
            # preserving the originally extracted, undated observation.
            observation_rows = db.query(EvidenceObservation).filter(
                EvidenceObservation.person_id == person_id,
                EvidenceObservation.evidence_id == source_evidence.id,
            ).all()
            superseded_observation_ids = {
                str(row.supersedes_observation_id)
                for row in observation_rows if row.supersedes_observation_id
            }
            current_observations = [
                row for row in observation_rows if str(row.id) not in superseded_observation_ids
            ]
            corrected_observation_ids = []
            for original in current_observations:
                if original.occurred_at is not None and original.occurred_at_precision not in {"unknown", "legacy_unverified"}:
                    continue
                corrected_observation = EvidenceObservation(
                    person_id=original.person_id,
                    evidence_id=original.evidence_id,
                    supersedes_observation_id=original.id,
                    correction_rationale="The caregiver confirmed the event date from the original Daily Care wording.",
                    observation_kind=original.observation_kind,
                    epistemic_status=original.epistemic_status,
                    subject_label=original.subject_label,
                    attribute=original.attribute,
                    value_text=original.value_text,
                    normalized_value=original.normalized_value,
                    units=original.units,
                    context=original.context,
                    occurred_at=event_instant,
                    occurred_at_precision="date",
                    occurred_at_timezone=caregiver.timezone,
                    observed_at=original.observed_at,
                    reported_at=original.reported_at,
                    observer_label=original.observer_label,
                    observer_caregiver_id=original.observer_caregiver_id,
                    observation_method=original.observation_method,
                    source_passage=original.source_passage,
                    source_span_start=original.source_span_start,
                    source_span_end=original.source_span_end,
                    negated=original.negated,
                    hedge_marker=original.hedge_marker,
                    ambiguity_note=original.ambiguity_note,
                    extraction_method=original.extraction_method,
                    extraction_version=original.extraction_version,
                    extraction_run_id=original.extraction_run_id,
                    created_by_caregiver_id=original.created_by_caregiver_id,
                )
                db.add(corrected_observation)
                db.flush()
                corrected_observation_ids.append(str(corrected_observation.id))
            changes["observation_versions"] = {
                "created_ids": corrected_observation_ids,
                "supersession_count": len(corrected_observation_ids),
            }

    if not changes:
        return {"success": True, "idempotent": True, "message": "These source details are already saved."}

    candidates = dict(analysis.candidates or {})
    attribution = dict(candidates.get("source_attribution") or {})
    if payload.confirm_reporter:
        attribution.update({
            "reporter_suggestion": (payload.reported_by_label or "").strip() or None,
            "reporter_ambiguity_note": None,
            "reporter_requires_confirmation": False,
            "reporter_confirmed": True,
        })
    if payload.confirm_event_date:
        attribution.update({
            "suggested_event_date": payload.event_date,
            "event_time_precision": source_event.occurred_at_precision,
            "event_time_timezone": source_event.occurred_at_timezone or caregiver.timezone,
            "event_time_requires_confirmation": False,
            "event_time_confirmed": True,
        })
    candidates["source_attribution"] = attribution
    analysis.candidates = candidates
    history = list(analysis.review_history or [])
    history.append({
        "decision": "confirm_source_attribution",
        "reviewed_at": datetime.now(timezone.utc).isoformat(),
        "reviewed_by_caregiver_id": caregiver_id,
        "source_event_id": source_event.id,
        "source_evidence_id": source_evidence.id,
        "source_text_sha256": source_fingerprint,
        "changes": changes,
    })
    analysis.review_history = history
    db.add_all([analysis, source_event, source_evidence])
    db.commit()
    return {
        "success": True,
        "idempotent": False,
        "message": "Confirmed source details saved. The original wording remains unchanged.",
        "source": {
            "reported_by_label": source_evidence.reported_by_label,
            "event_time": source_event.occurred_at.isoformat() if source_event.occurred_at else None,
            "event_time_precision": source_event.occurred_at_precision,
            "time_provenance": source_event.time_provenance,
            "recorded_at": source_event.recorded_at.isoformat() if source_event.recorded_at else None,
        },
    }


@router.post("/daily-care/duplicate-check")
def check_daily_capture_duplicates(
    payload: DailyCaptureDuplicateCheck,
    request: Request,
    db: Session = Depends(get_db),
):
    """Return possible matches from this person's saved original Daily Care notes."""
    person_id, caregiver_id = _session_scope(request, db)
    require_caregiver_permission(db, person_id, caregiver_id, "view_lcr")
    cutoff = datetime.now(timezone.utc) - timedelta(days=90)
    events = db.query(CareEvent).filter(
        CareEvent.person_id == person_id,
        CareEvent.event_type.in_({"structured_daily_capture", "quick_daily_checkin", "daily_care_entry"}),
        func.lower(CareEvent.status).notin_({
            "invalidated", "superseded", "unparsed_raw", "rejected",
            "withdrawn", "deleted_by_caregiver",
        }),
        CareEvent.recorded_at >= cutoff,
    ).order_by(CareEvent.recorded_at.desc()).limit(150).all()
    evidence_ids = {
        str(evidence_id)
        for event in events
        for evidence_id in (event.evidence_ids or [])
    }
    evidence_rows = db.query(EvidenceModel).filter(
        EvidenceModel.person_id == person_id,
        EvidenceModel.id.in_(evidence_ids) if evidence_ids else EvidenceModel.id == "__no_matching_evidence__",
        EvidenceModel.evidence_status.is_(None) | (EvidenceModel.evidence_status != "deleted_by_caregiver"),
    ).all()
    evidence_by_id = {str(row.id): row for row in evidence_rows}
    historical_notes = []
    for event in events:
        original_note = extract_original_daily_note(event, evidence_by_id)
        if original_note:
            historical_notes.append((event, original_note))
    matches = find_daily_care_duplicate_candidates(payload.notes, historical_notes)
    history_truncated = len(events) == 150
    return {
        "checked": True,
        "lookback_days": 90,
        "history_checked": len(events),
        "history_limit": 150,
        "history_truncated": history_truncated,
        "matches": matches,
        "message": (
            "We checked the 150 most recent updates from the last 90 days. Older updates may not be included. You can still save this as a new occurrence."
            if history_truncated
            else "Possible earlier matches are shown for you to check. You can still save this as a new occurrence."
        ),
    }
