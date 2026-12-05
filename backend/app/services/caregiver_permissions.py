"""Compatibility facade: existing route checks now use the central SCAL evaluator."""
from fastapi import HTTPException
from sqlalchemy.orm import Session
from app.models.caregiver_access import CaregiverAccessGrant
from app.services.scal_authorization import (
    SCAL_PERMISSION_KEYS, evaluate_caregiver_grant, persist_denied_decision,
)
CAREGIVER_PERMISSION_KEYS = SCAL_PERMISSION_KEYS
DEFAULT_FAMILY_PERMISSIONS = frozenset({
    "view_lcr", "view_conversations", "add_evidence", "manage_responsibilities",
    "manage_reminders", "complete_assigned_reminders", "manage_handoffs",
    "share_summaries", "share_observations", "view_documents", "view_communications",
})

def caregiver_has_permission(grant: CaregiverAccessGrant | None, permission: str) -> bool:
    return evaluate_caregiver_grant(grant, permission).allowed

def require_caregiver_permission(db: Session, person_id: str, caregiver_id: str,
                                 permission: str, *, request_id: str | None = None) -> CaregiverAccessGrant:
    if not person_id or not caregiver_id:
        persist_denied_decision(db, person_id=None, caregiver_id=None, permission=permission,
                                reason_code="missing_subject_scope", request_id=request_id)
        raise HTTPException(status_code=403, detail="This caregiver is not authorized to perform this operation.")
    grant = db.query(CaregiverAccessGrant).filter(
        CaregiverAccessGrant.person_id == str(person_id),
        CaregiverAccessGrant.caregiver_id == str(caregiver_id),
    ).populate_existing().with_for_update(read=True).first()
    decision = evaluate_caregiver_grant(grant, permission)
    if not decision.allowed:
        persist_denied_decision(db, person_id=str(person_id), caregiver_id=str(caregiver_id),
                                permission=permission, reason_code=decision.reason_code,
                                request_id=request_id)
        raise HTTPException(status_code=403, detail="This caregiver is not authorized to perform this operation.")
    return grant

def require_request_caregiver_permission(request, db: Session, permission: str) -> CaregiverAccessGrant:
    person_id = getattr(request.state, "scoped_person_id", None)
    caregiver_id = getattr(request.state, "scoped_caregiver_id", None)
    if not person_id or not caregiver_id:
        raise HTTPException(status_code=401, detail="A verified caregiver session is required.")
    return require_caregiver_permission(
        db, str(person_id), str(caregiver_id), permission,
        request_id=getattr(request.state, "request_id", None),
    )
