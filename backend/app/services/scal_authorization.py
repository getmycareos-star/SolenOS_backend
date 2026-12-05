"""Central, fail-closed policy evaluation for caregiver resource access."""
from __future__ import annotations
import logging
from dataclasses import dataclass
from datetime import datetime, timezone
from sqlalchemy.orm import Session, sessionmaker
from app.models.access_policy_decision import AccessPolicyDecision
from app.models.caregiver_access import CaregiverAccessGrant

logger = logging.getLogger(__name__)
SCAL_POLICY_VERSION = "scal-2026-12-05.2"
SCAL_PERMISSION_CATALOG = {
    "view_lcr": ("living_care_record", "read"),
    "view_conversations": ("companion_conversation", "read"),
    "add_evidence": ("care_evidence", "create"),
    "correct_records": ("living_care_record", "correct"),
    "manage_responsibilities": ("care_responsibility", "manage"),
    "manage_reminders": ("care_reminder", "manage"),
    "complete_assigned_reminders": ("care_reminder", "complete_assigned"),
    "manage_handoffs": ("care_handoff", "manage"),
    "share_summaries": ("care_summary", "share"),
    "share_observations": ("care_observation", "share"),
    "view_documents": ("care_document", "read"),
    "view_communications": ("care_communication", "read"),
    "manage_members": ("caregiver_membership", "manage"),
    "manage_own_privacy_requests": ("data_subject_request", "manage_own"),
}
SCAL_PERMISSION_KEYS = frozenset(SCAL_PERMISSION_CATALOG)


class SCALAuditUnavailable(RuntimeError):
    """Raised when an allow decision cannot be durably recorded."""


@dataclass(frozen=True)
class SCALDecision:
    allowed: bool
    reason_code: str
    policy_version: str = SCAL_POLICY_VERSION


def evaluate_caregiver_grant(grant: CaregiverAccessGrant | None, permission: str) -> SCALDecision:
    """Pure policy evaluation. Identity labels and family relationships grant nothing."""
    if not isinstance(permission, str) or permission not in SCAL_PERMISSION_CATALOG:
        return SCALDecision(False, "unknown_permission")
    if grant is None:
        return SCALDecision(False, "membership_missing")
    if getattr(grant, "status", None) != "active" or getattr(grant, "revoked_at", None) is not None:
        return SCALDecision(False, "membership_inactive")
    scope = getattr(grant, "access_scope", None)
    if scope not in {"full_record", "documents_only"}:
        return SCALDecision(False, "invalid_access_scope")
    # Data-subject rights apply to every active member for their own requests;
    # this narrow capability never grants access to the underlying care record.
    if permission == "manage_own_privacy_requests":
        return SCALDecision(True, "active_member_data_subject_right")
    if scope == "documents_only" and permission != "view_documents":
        return SCALDecision(False, "scope_restricted")
    if permission == "manage_members":
        if scope == "full_record" and getattr(grant, "role", None) == "primary" and getattr(grant, "can_manage_members", False) is True:
            return SCALDecision(True, "primary_membership_administrator")
        return SCALDecision(False, "primary_membership_administrator_required")
    # Primary membership administration is not blanket care-data authority.
    # Every record operation still requires its explicit persisted permission.
    permissions = getattr(grant, "permissions", None)
    if not isinstance(permissions, (list, tuple, set, frozenset)) or any(not isinstance(x, str) for x in permissions):
        return SCALDecision(False, "grant_permissions_malformed")
    if permission not in permissions:
        return SCALDecision(False, "permission_not_granted")
    return SCALDecision(True, "explicit_permission_grant")


def persist_policy_decision(db: Session, *, person_id: str | None, caregiver_id: str | None,
                            permission: str, decision: str, reason_code: str, request_id: str | None = None) -> None:
    """Persist minimal allow/deny telemetry in a separate PostgreSQL transaction."""
    if decision not in {"allow", "deny"}:
        raise ValueError("SCAL decision must be allow or deny")
    try:
        bind = db.get_bind()
        factory = sessionmaker(bind=bind, autoflush=False, expire_on_commit=False)
        audit_db = factory()
        # Mark the isolated audit transaction so failure-injection tests can
        # target the care-write transaction without accidentally consuming the
        # injected failure in this required, independent authorization commit.
        audit_db.info["scal_audit_transaction"] = True
        try:
            resource, _operation = SCAL_PERMISSION_CATALOG.get(permission, ("unknown", "unknown"))
            audit_db.add(AccessPolicyDecision(
                person_id=person_id, actor_caregiver_id=caregiver_id,
                permission_key=(permission if isinstance(permission, str) else "invalid")[:80],
                resource_type=resource[:80], decision=decision, reason_code=reason_code[:80],
                policy_version=SCAL_POLICY_VERSION,
                request_id=request_id[:128] if isinstance(request_id, str) else None,
                occurred_at=datetime.now(timezone.utc),
            ))
            audit_db.commit()
        except Exception:
            audit_db.rollback()
            raise
        finally:
            audit_db.close()
    except Exception as exc:
        logger.exception("SCAL policy audit persistence failed")
        raise SCALAuditUnavailable("SCAL authorization audit persistence is unavailable") from exc
