"""Compatibility facade: existing route checks now use the central SCAL evaluator."""
from fastapi import HTTPException
from sqlalchemy.orm import Session
from app.models.caregiver_access import CaregiverAccessGrant
from app.services.scal_authorization import (
    SCAL_PERMISSION_KEYS,
    SCALAuditUnavailable,
    evaluate_caregiver_grant,
    persist_policy_decision,
)

CAREGIVER_PERMISSION_KEYS = frozenset(key for key in SCAL_PERMISSION_KEYS if key not in {"manage_members", "manage_own_privacy_requests"})

def _set_transaction_identity(db: Session, person_id: str, caregiver_id: str) -> None:
    """Set PostgreSQL transaction-local identity context for future RLS policies.

    This does not itself enforce row isolation. It expires at transaction end
    and is never stored in connection-global state.
    """
    if not hasattr(db, "get_bind"):
        return
    bind = db.get_bind()
    if bind.dialect.name != "postgresql":
        return
    # Session.info survives commit/rollback, while set_config(..., true) is
    # transaction-local. The database after_begin hook reapplies this identity
    # to each new transaction on this request/worker session.
    db.info["scal_person_id"] = str(person_id)
    db.info["scal_caregiver_id"] = str(caregiver_id)
    from sqlalchemy import text
    db.execute(
        text(
            "SELECT set_config('app.current_person_id', :person_id, true), "
            "set_config('app.current_caregiver_id', :caregiver_id, true)"
        ),
        {"person_id": str(person_id), "caregiver_id": str(caregiver_id)},
    )
DEFAULT_FAMILY_PERMISSIONS = frozenset({
    "view_lcr", "view_conversations", "add_evidence", "correct_records", "manage_responsibilities",
    "manage_reminders", "complete_assigned_reminders", "manage_handoffs",
    "share_summaries", "share_observations", "view_documents", "view_communications",
})


def caregiver_has_permission(grant: CaregiverAccessGrant | None, permission: str) -> bool:
    return evaluate_caregiver_grant(grant, permission).allowed


def require_caregiver_permission(db: Session, person_id: str, caregiver_id: str, permission: str, *, request_id: str | None = None) -> CaregiverAccessGrant:
    # A request-bound SQLAlchemy session represents exactly one bearer-session
    # identity. Never let a later route/helper call replace that identity with
    # caller-supplied or indirectly derived person/caregiver identifiers.
    # Background sessions without request binding may establish their scope
    # through the first successful SCAL decision and must use one care space
    # per unit of work.
    session_info = getattr(db, "info", {})
    bound_person_id = session_info.get("scal_person_id")
    bound_caregiver_id = session_info.get("scal_caregiver_id")
    if (
        session_info.get("scal_request_bound")
        or bound_person_id is not None
        or bound_caregiver_id is not None
    ):
        if (
            not bound_person_id
            or not bound_caregiver_id
            or str(person_id) != str(bound_person_id)
            or str(caregiver_id) != str(bound_caregiver_id)
        ):
            persist_policy_decision(
                db,
                person_id=str(bound_person_id) if bound_person_id else None,
                caregiver_id=str(bound_caregiver_id) if bound_caregiver_id else None,
                permission=permission,
                decision="deny",
                reason_code="request_scope_mismatch",
                request_id=request_id,
            )
            raise HTTPException(
                status_code=403,
                detail="This caregiver is not authorized to perform this operation.",
            )
    if not person_id or not caregiver_id:
        persist_policy_decision(db, person_id=None, caregiver_id=None, permission=permission, decision="deny", reason_code="missing_subject_scope", request_id=request_id)
        raise HTTPException(status_code=403, detail="This caregiver is not authorized to perform this operation.")
    session_info = getattr(db, "info", {})
    bound_person_id = session_info.get("scal_person_id")
    bound_caregiver_id = session_info.get("scal_caregiver_id")
    if session_info.get("scal_request_bound") and (
        str(bound_person_id) != str(person_id)
        or str(bound_caregiver_id) != str(caregiver_id)
    ):
        persist_policy_decision(
            db,
            person_id=str(person_id),
            caregiver_id=str(caregiver_id),
            permission=permission,
            decision="deny",
            reason_code="request_scope_mismatch",
            request_id=request_id,
        )
        raise HTTPException(status_code=403, detail="This caregiver is not authorized to perform this operation.")
    grant = (db.query(CaregiverAccessGrant)
        .filter(CaregiverAccessGrant.person_id == str(person_id), CaregiverAccessGrant.caregiver_id == str(caregiver_id))
        .populate_existing().with_for_update(read=True).first())
    policy = evaluate_caregiver_grant(grant, permission)
    try:
        persist_policy_decision(
            db,
            person_id=str(person_id),
            caregiver_id=str(caregiver_id),
            permission=permission,
            decision="allow" if policy.allowed else "deny",
            reason_code=policy.reason_code,
            request_id=request_id,
        )
    except SCALAuditUnavailable:
        # A denial remains a denial even if its telemetry cannot be stored.
        # An allow must never proceed without its durable decision record.
        if policy.allowed:
            raise HTTPException(
                status_code=503,
                detail="Authorization is temporarily unavailable. Please try again.",
            ) from None
    if not policy.allowed:
        raise HTTPException(status_code=403, detail="This caregiver is not authorized to perform this operation.")
    _set_transaction_identity(db, str(person_id), str(caregiver_id))
    return grant


def require_request_caregiver_permission(request, db: Session, permission: str) -> CaregiverAccessGrant:
    person_id = getattr(request.state, "scoped_person_id", None)
    caregiver_id = getattr(request.state, "scoped_caregiver_id", None)
    if not person_id or not caregiver_id:
        raise HTTPException(status_code=401, detail="A verified caregiver session is required.")
    return require_caregiver_permission(db, str(person_id), str(caregiver_id), permission, request_id=getattr(request.state, "request_id", None))
