"""Caregiver-safe Today activity, using persisted care records only."""
from datetime import datetime, timezone
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel
from sqlalchemy import or_
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.models.care import CareEvent, Evidence
from app.models.caregiver_access import CaregiverAccessGrant
from app.models.collaboration import EvidenceUpload
from app.models.open_loop import OpenLoopRecord
from app.models.workspace_activity import CaregiverWorkspaceVisit
from app.services.caregiver_permissions import caregiver_has_permission, require_request_caregiver_permission

router = APIRouter(prefix="/workspace-activity", tags=["workspace activity"])


class WorkspaceVisitRequest(BaseModel):
    visit_id: UUID


def _iso(value):
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).isoformat()


def _record_time(value):
    if value is None:
        return None
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value


@router.post("/open")
def open_today_workspace(
    payload: WorkspaceVisitRequest,
    request: Request,
    db: Session = Depends(get_db),
):
    """Return activity since this caregiver's previous visit, then save this visit.

    A client retry with the same visit_id returns the original boundary rather
    than advancing it again. The visit UUID never supplies caregiver identity.
    """
    grant = require_request_caregiver_permission(request, db, "view_lcr")
    person_id = str(request.state.scoped_person_id)
    caregiver_id = str(request.state.scoped_caregiver_id)
    visit_id = str(payload.visit_id)

    # Serialize visit creation per caregiver/care record. This prevents two
    # simultaneous page loads from assigning each other an inconsistent
    # previous-visit boundary.
    locked_grant = (
        db.query(CaregiverAccessGrant)
        .filter(
            CaregiverAccessGrant.id == grant.id,
            CaregiverAccessGrant.person_id == person_id,
            CaregiverAccessGrant.caregiver_id == caregiver_id,
            CaregiverAccessGrant.status == "active",
            CaregiverAccessGrant.revoked_at.is_(None),
        )
        .with_for_update()
        .first()
    )
    if locked_grant is None:
        raise HTTPException(status_code=403, detail="You no longer have access to this care record.")

    existing = db.query(CaregiverWorkspaceVisit).filter(
        CaregiverWorkspaceVisit.person_id == person_id,
        CaregiverWorkspaceVisit.caregiver_id == caregiver_id,
        CaregiverWorkspaceVisit.visit_id == visit_id,
    ).first()

    if existing is None:
        previous = (
            db.query(CaregiverWorkspaceVisit.opened_at)
            .filter(
                CaregiverWorkspaceVisit.person_id == person_id,
                CaregiverWorkspaceVisit.caregiver_id == caregiver_id,
            )
            .order_by(CaregiverWorkspaceVisit.opened_at.desc(), CaregiverWorkspaceVisit.id.desc())
            .first()
        )
        visit = CaregiverWorkspaceVisit(
            person_id=person_id,
            caregiver_id=caregiver_id,
            visit_id=visit_id,
            previous_visit_at=previous[0] if previous else None,
            opened_at=datetime.now(timezone.utc),
        )
        db.add(visit)
        try:
            db.flush()
        except IntegrityError:
            db.rollback()
            # A retry racing another request with the same idempotency key
            # must resolve to the already-persisted visit, never create a
            # second boundary.
            raise HTTPException(status_code=409, detail="This visit could not be saved. Please refresh and try again.")
    else:
        visit = existing

    since = _record_time(visit.previous_visit_at)
    first_visit = since is None
    activity = []
    documents_visible = caregiver_has_permission(grant, "view_documents")

    # First visit establishes a baseline. We deliberately do not invent a
    # "recent" window or imply that older records are newly added.
    if since is not None:
        events = (
            db.query(CareEvent)
            .filter(
                CareEvent.person_id == person_id,
                CareEvent.recorded_at > since,
                CareEvent.status.notin_(("deleted", "retracted", "superseded")),
            )
            .order_by(CareEvent.recorded_at.desc(), CareEvent.id.desc())
            .limit(20)
            .all()
        )
        for event in events:
            activity.append({
                "type": "care_update",
                "id": str(event.id),
                "title": event.title,
                "recorded_at": _iso(event.recorded_at),
                "href": "/workspace/care-continuity",
            })

        documents = []
        if documents_visible:
            documents = (
                db.query(Evidence, EvidenceUpload)
                .join(EvidenceUpload, EvidenceUpload.evidence_id == Evidence.id)
                .filter(
                    Evidence.person_id == person_id,
                    Evidence.uploaded_at > since,
                    Evidence.evidence_status.is_distinct_from("deleted_by_caregiver"),
                )
                .order_by(Evidence.uploaded_at.desc(), Evidence.id.desc())
                .limit(20)
                .all()
            )
            for evidence, upload in documents:
                activity.append({
                    "type": "document_added",
                    "id": str(evidence.id),
                    "title": upload.filename,
                    "recorded_at": _iso(evidence.uploaded_at),
                    "href": "/workspace/documents",
                })

    activity.sort(key=lambda item: (item["recorded_at"] or "", item["id"]), reverse=True)

    # Open follow-ups are current care-work items, not fabricated "new events".
    # Respect the existing ownership/assignment rules used by the Open Loops API.
    follow_up_query = db.query(OpenLoopRecord).filter(
        OpenLoopRecord.person_id == person_id,
        or_(
            OpenLoopRecord.caregiver_id == caregiver_id,
            OpenLoopRecord.assigned_caregiver_id == caregiver_id,
            OpenLoopRecord.source_type == "appointment_workspace_follow_up",
        ),
        or_(
            OpenLoopRecord.status.in_(("open", "waiting", "deferred", "blocked", "review_abandoned", "pending_closure_verification")),
            OpenLoopRecord.dependency_review_required.is_(True),
        ),
    )
    follow_ups = follow_up_query.order_by(
        OpenLoopRecord.created_at.asc(), OpenLoopRecord.id.asc()
    ).limit(5).all()

    db.commit()
    return {
        "visit_id": visit_id,
        "opened_at": _iso(visit.opened_at),
        "previous_visit_at": _iso(since),
        "first_visit": first_visit,
        "activity": activity[:20],
        "follow_ups": [
            {
                "id": str(loop.id),
                "title": loop.title,
                "status": loop.status,
                "review_at": _iso(loop.review_at),
                "deadline_at": _iso(loop.deadline_at),
                "href": "/workspace/open-loops",
            }
            for loop in follow_ups
        ],
        "activity_complete": documents_visible,
    }
