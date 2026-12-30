"""Deterministic CUAF policy, state transitions and execution primitives."""
from __future__ import annotations

import hashlib
import json
from datetime import datetime, timedelta, timezone
from typing import Any, Callable
import logging

from fastapi import HTTPException
from sqlalchemy.orm import Session

from app.models.cuaf import (
    CuafActionProposal, CuafAuditEvent, CuafAuthorization, CuafClarification,
    CuafContextVerification, CuafExecutionRecord, CuafInteraction, CuafInterpretation, CuafPermissionGrant,
    permit_cuaf_governed_insert, permit_cuaf_governed_update,
)

logger = logging.getLogger(__name__)

CUAF_POLICY_VERSION = "cuaf.v1"

# Risk is assigned by this server-owned registry. Callers and model output
# cannot downgrade an operation's authorization requirements.
OPERATION_POLICIES: dict[str, dict[str, Any]] = {
    "lcr.assertion.create": {"risk": "high", "approval": "explicit", "standing": False},
    "lcr.assertion.correct": {"risk": "high", "approval": "explicit", "standing": False},
    "lcr.assertion.review": {"risk": "medium", "approval": "explicit", "standing": False},
    "care_event.correct": {"risk": "high", "approval": "explicit", "standing": False},
    "lcr.assertion.withdraw": {"risk": "high", "approval": "explicit", "standing": False},
    "lcr.record.delete": {"risk": "critical", "approval": "explicit", "standing": False},
    "document.share": {"risk": "high", "approval": "explicit", "standing": False},
    "handoff.draft.approve": {"risk": "high", "approval": "explicit", "standing": False},
    "handoff.send": {"risk": "high", "approval": "explicit", "standing": False},
    "provider.message.send": {"risk": "high", "approval": "explicit", "standing": False},
    "medication.change": {"risk": "critical", "approval": "explicit", "standing": False},
    "appointment.create": {"risk": "medium", "approval": "explicit", "standing": False},
    "appointment.update": {"risk": "medium", "approval": "explicit", "standing": False},
    "appointment.cancel": {"risk": "high", "approval": "explicit", "standing": False},
    "appointment.booking_status.update": {"risk": "high", "approval": "explicit", "standing": False},
    "calendar.read": {"risk": "low", "approval": "standing_permission", "standing": True},
    "calendar.import": {"risk": "high", "approval": "explicit", "standing": False},
    "calendar.event.understand": {"risk": "low", "approval": "explicit", "standing": False},
    "calendar.event.link": {"risk": "medium", "approval": "explicit", "standing": False},
    "document.upload": {"risk": "low", "approval": "user_initiated", "standing": False},
    "evidence.create": {"risk": "low", "approval": "user_initiated", "standing": False},
    "daily.capture": {"risk": "low", "approval": "user_initiated", "standing": False},
    "care_event.create": {"risk": "low", "approval": "user_initiated", "standing": False},
    "document.candidate.accept": {"risk": "high", "approval": "explicit", "standing": False},
    "handoff.approve": {"risk": "high", "approval": "explicit", "standing": False},
    "appointment.workspace.save": {"risk": "medium", "approval": "user_initiated", "standing": False},
    "plugin.execute": {"risk": "high", "approval": "explicit", "standing": False},
}

UNDERSTANDING_STATES = {
    "understood", "partially_understood", "uncertain", "ambiguous",
    "conflicting", "missing_context",
}

CONTEXT_REQUIRED_OPERATIONS = {
    "lcr.assertion.create", "lcr.assertion.correct", "lcr.assertion.withdraw",
    "lcr.record.delete", "care_event.correct", "document.candidate.accept", "document.share",
    "handoff.draft.approve", "handoff.send", "provider.message.send", "medication.change",
    "appointment.update", "appointment.cancel", "appointment.booking_status.update",
    "plugin.execute",
}


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _utc_datetime(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None or value.utcoffset() is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def payload_fingerprint(payload: dict[str, Any]) -> str:
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def audit(
    db: Session, *, person_id: str, caregiver_id: str | None, event_type: str,
    outcome: str, interaction_id: str | None = None, proposal_id: str | None = None,
    details: dict[str, Any] | None = None,
) -> None:
    db.add(CuafAuditEvent(
        person_id=person_id, caregiver_id=caregiver_id,
        interaction_id=interaction_id, proposal_id=proposal_id,
        event_type=event_type, outcome=outcome,
        policy_version=CUAF_POLICY_VERSION, details=details or {},
    ))


def require_standing_permission(
    db: Session, *, person_id: str, caregiver_id: str,
    integration: str, capability: str, resource_id: str,
) -> CuafPermissionGrant:
    """Resolve a narrowly scoped, active standing grant through central CUAF policy."""
    policy = OPERATION_POLICIES.get(capability)
    if not policy or policy.get("standing") is not True or policy.get("approval") != "standing_permission":
        raise HTTPException(status_code=403, detail="This operation cannot use standing permission.")
    if not all(isinstance(value, str) and value.strip() for value in (person_id, caregiver_id, integration, resource_id)):
        raise HTTPException(status_code=403, detail="A valid permission scope is required.")
    grants = db.query(CuafPermissionGrant).filter(
        CuafPermissionGrant.person_id == person_id,
        CuafPermissionGrant.caregiver_id == caregiver_id,
        CuafPermissionGrant.integration == integration,
        CuafPermissionGrant.capability == capability,
        CuafPermissionGrant.revoked_at.is_(None),
    ).with_for_update(read=True).all()
    now = utcnow()
    def scope_matches(scope: Any) -> bool:
        if not isinstance(scope, dict):
            return False
        if scope.get("resource_id") == resource_id or scope.get("calendar_id") == resource_id:
            return True
        for key in ("resource_ids", "calendar_ids"):
            values = scope.get(key)
            if isinstance(values, list) and resource_id in values:
                return True
        return False

    grant = next((
        row for row in grants
        if (row.expires_at is None or row.expires_at > now)
        and scope_matches(row.resource_scope)
    ), None)
    if grant is None:
        audit(
            db, person_id=person_id, caregiver_id=caregiver_id,
            event_type="permission.denied", outcome="standing_permission_missing",
            details={"integration": integration, "capability": capability},
        )
        raise HTTPException(status_code=403, detail="Approve access to this information before continuing.")
    audit(
        db, person_id=person_id, caregiver_id=caregiver_id,
        event_type="permission.used", outcome="allowed",
        details={"integration": integration, "capability": capability},
    )
    return grant



def grant_standing_permission(
    db: Session, *, person_id: str, caregiver_id: str,
    integration: str, capability: str, resource_scope: dict[str, Any],
    expires_at: datetime | None,
) -> CuafPermissionGrant:
    """Create a caregiver-approved, capability- and resource-scoped standing grant."""
    policy = OPERATION_POLICIES.get(capability)
    if policy is None or policy.get("standing") is not True or policy.get("approval") != "standing_permission":
        raise HTTPException(status_code=403, detail="This operation cannot receive standing permission.")
    if integration != "google_calendar" or capability != "calendar.read":
        raise HTTPException(status_code=403, detail="Only read-only Google Calendar access can be granted currently.")
    if not isinstance(resource_scope, dict) or len(resource_scope) != 1:
        raise HTTPException(status_code=422, detail="Grant one explicit calendar scope.")
    calendar_id = resource_scope.get("calendar_id")
    calendar_ids = resource_scope.get("calendar_ids")
    if not (
        isinstance(calendar_id, str) and calendar_id.strip() and len(calendar_id) <= 240
        or isinstance(calendar_ids, list) and 1 <= len(calendar_ids) <= 10
        and all(isinstance(item, str) and item.strip() and len(item) <= 240 for item in calendar_ids)
    ):
        raise HTTPException(status_code=422, detail="Select one to ten specific calendars.")
    if expires_at is not None and (expires_at.tzinfo is None or expires_at.utcoffset() is None or expires_at <= utcnow()):
        raise HTTPException(status_code=422, detail="Permission expiry must be a future timezone-aware timestamp.")
    row = CuafPermissionGrant(
        person_id=person_id, caregiver_id=caregiver_id,
        integration=integration, capability=capability,
        resource_scope=resource_scope, granted_by_caregiver_id=caregiver_id,
        expires_at=expires_at,
    )
    permit_cuaf_governed_insert(db, row)
    db.add(row)
    audit(
        db, person_id=person_id, caregiver_id=caregiver_id,
        event_type="permission.granted", outcome="granted",
        details={"integration": integration, "capability": capability, "resource_scope": resource_scope},
    )
    return row


def renew_standing_permission(
    db: Session, *, grant: CuafPermissionGrant,
    person_id: str, caregiver_id: str, expires_at: datetime,
) -> CuafPermissionGrant:
    """Renew by revoking the old immutable grant and issuing a new grant row."""
    if (
        grant.person_id != person_id or grant.caregiver_id != caregiver_id
        or grant.integration != "google_calendar" or grant.capability != "calendar.read"
        or grant.revoked_at is not None
    ):
        raise HTTPException(status_code=403, detail="This standing permission cannot be renewed.")
    if expires_at.tzinfo is None or expires_at.utcoffset() is None or expires_at <= utcnow():
        raise HTTPException(status_code=422, detail="Permission expiry must be a future timezone-aware timestamp.")
    scope = dict(grant.resource_scope) if isinstance(grant.resource_scope, dict) else {}
    revoke_standing_permission(
        db, grant=grant, person_id=person_id, caregiver_id=caregiver_id,
        reason="permission_regranted",
    )
    renewed = grant_standing_permission(
        db, person_id=person_id, caregiver_id=caregiver_id,
        integration=grant.integration, capability=grant.capability,
        resource_scope=scope, expires_at=expires_at,
    )
    audit(
        db, person_id=person_id, caregiver_id=caregiver_id,
        event_type="permission.renewed", outcome="renewed",
        details={"previous_permission_id": grant.id, "permission_id": renewed.id},
    )
    return renewed


def revoke_standing_permission(
    db: Session, *, grant: CuafPermissionGrant,
    person_id: str, caregiver_id: str, reason: str = "caregiver_revoked",
) -> CuafPermissionGrant:
    if grant.person_id != person_id or grant.caregiver_id != caregiver_id:
        raise HTTPException(status_code=404, detail="Permission not found")
    if grant.revoked_at is None:
        permit_cuaf_governed_update(db, grant)
        grant.revoked_at = utcnow()
        grant.revocation_reason = reason[:500]
        db.add(grant)
        audit(
            db, person_id=person_id, caregiver_id=caregiver_id,
            event_type="permission.revoked", outcome="revoked",
            details={"permission_id": grant.id, "integration": grant.integration, "capability": grant.capability},
        )
    return grant


def create_interaction(
    db: Session, *, person_id: str, caregiver_id: str, channel: str,
    source_text: str, intent: str, interpretation: dict[str, Any],
    subject_id: str | None = None, understanding_status: str = "understood",
    ambiguity_items: list[str] | None = None,
    missing_context: list[str] | None = None, conflicts: list[str] | None = None,
) -> CuafInteraction:
    if understanding_status not in UNDERSTANDING_STATES:
        raise HTTPException(status_code=422, detail="Unsupported understanding status")
    if not source_text.strip() or len(source_text) > 12000:
        raise HTTPException(status_code=422, detail="The original caregiver statement is required and must be under 12,000 characters")
    if not isinstance(interpretation, dict) or not interpretation:
        raise HTTPException(status_code=422, detail="A structured interpretation is required")
    unresolved = understanding_status != "understood" or bool(ambiguity_items or missing_context or conflicts)
    row = CuafInteraction(
        person_id=person_id, caregiver_id=caregiver_id, channel=channel,
        source_text=source_text, intent=intent, subject_id=subject_id,
        understanding_status="awaiting_confirmation" if not unresolved else understanding_status,
        state="clarification_required" if unresolved else "awaiting_understanding_confirmation",
    )
    db.add(row)
    db.flush()
    revision = CuafInterpretation(
        interaction_id=row.id, person_id=person_id, caregiver_id=caregiver_id,
        revision=1, interpretation=interpretation,
        understanding_status=understanding_status,
        ambiguity_items=ambiguity_items or [],
        missing_context=missing_context or [], conflicts=conflicts or [],
        origin="system_proposed",
    )
    db.add(revision)
    db.flush()
    row.current_interpretation_id = revision.id
    audit(
        db, person_id=person_id, caregiver_id=caregiver_id,
        interaction_id=row.id, event_type="understanding.proposed",
        outcome="clarification_required" if unresolved else "awaiting_confirmation",
        details={"channel": channel, "intent": intent, "interpretation_revision": 1},
    )
    return row


def confirm_understanding(
    db: Session, *, interaction: CuafInteraction, person_id: str, caregiver_id: str,
    confirmed: bool, corrected_interpretation: dict[str, Any] | None = None,
    clarification_response: str | None = None, subject_confirmed: bool = False,
) -> CuafInteraction:
    if interaction.person_id != person_id or interaction.caregiver_id != caregiver_id:
        raise HTTPException(status_code=404, detail="Interaction not found")
    if interaction.state in {"rejected", "expired"}:
        raise HTTPException(status_code=409, detail="This interaction can no longer be confirmed")
    if interaction.state == "understood_confirmed" and confirmed and corrected_interpretation is None:
        return interaction
    if interaction.state == "understood_confirmed" and not confirmed and corrected_interpretation is None:
        raise HTTPException(status_code=409, detail="A confirmed understanding cannot be silently withdrawn; create a correction instead")
    current = db.query(CuafInterpretation).filter(
        CuafInterpretation.id == interaction.current_interpretation_id,
        CuafInterpretation.interaction_id == interaction.id,
        CuafInterpretation.person_id == person_id,
    ).first()
    if current is None:
        raise HTTPException(status_code=409, detail="The current interpretation is unavailable")
    if corrected_interpretation is not None:
        if not corrected_interpretation:
            raise HTTPException(status_code=422, detail="A corrected interpretation cannot be empty")
        if len(json.dumps(corrected_interpretation, ensure_ascii=False, default=str)) > 12000:
            raise HTTPException(status_code=413, detail="The corrected interpretation is too large")
        next_revision = int(current.revision) + 1
        revised = CuafInterpretation(
            interaction_id=interaction.id, person_id=person_id, caregiver_id=caregiver_id,
            revision=next_revision, interpretation=corrected_interpretation,
            understanding_status="understood", ambiguity_items=[],
            missing_context=[], conflicts=[], origin="caregiver_corrected",
        )
        db.add(revised)
        db.flush()
        interaction.current_interpretation_id = revised.id
        interaction.subject_id = None
        interaction.understanding_status = "awaiting_confirmation"
        interaction.state = "awaiting_understanding_confirmation"
        interaction.confirmed_at = None
        interaction.version += 1
        if clarification_response:
            db.add(CuafClarification(
                interaction_id=interaction.id, person_id=person_id,
                caregiver_id=caregiver_id, question="Caregiver correction to the proposed interpretation",
                response=clarification_response, response_kind="corrected",
                responded_at=utcnow(),
            ))
        audit(
            db, person_id=person_id, caregiver_id=caregiver_id,
            interaction_id=interaction.id, event_type="understanding.corrected",
            outcome="awaiting_reconfirmation",
            details={"interpretation_revision": next_revision},
        )
        return interaction
    if not confirmed:
        interaction.state = "rejected"
        interaction.rejected_at = utcnow()
        audit(db, person_id=person_id, caregiver_id=caregiver_id,
              interaction_id=interaction.id, event_type="understanding.rejected", outcome="rejected")
        return interaction
    if current.understanding_status != "understood" or current.ambiguity_items or current.missing_context or current.conflicts:
        raise HTTPException(status_code=409, detail="Clarification is required before confirming this interpretation")
    if interaction.intent in {"save_as_care_note", "correct_care_report"}:
        if not subject_confirmed:
            raise HTTPException(status_code=409, detail="Confirm that this report concerns the current care recipient before continuing")
        interaction.subject_id = person_id
    interaction.understanding_status = "confirmed"
    interaction.state = "understood_confirmed"
    interaction.confirmed_at = utcnow()
    audit(db, person_id=person_id, caregiver_id=caregiver_id,
          interaction_id=interaction.id, event_type="understanding.confirmed", outcome="confirmed",
          details={"interpretation_revision": current.revision})
    return interaction


def verify_interaction_context(
    db: Session, *, interaction: CuafInteraction, person_id: str,
    caregiver_id: str, can_view_documents: bool = True,
) -> dict[str, Any]:
    """Retrieve scoped LCR context and surface source matches without deciding truth."""
    locked_interaction = db.query(CuafInteraction).filter(
        CuafInteraction.id == interaction.id,
        CuafInteraction.person_id == person_id,
        CuafInteraction.caregiver_id == caregiver_id,
    ).populate_existing().with_for_update().first()
    if locked_interaction is None:
        raise HTTPException(status_code=404, detail="Interaction not found")
    interaction = locked_interaction
    current = db.query(CuafInterpretation).filter(
        CuafInterpretation.id == interaction.current_interpretation_id,
        CuafInterpretation.interaction_id == interaction.id,
        CuafInterpretation.person_id == person_id,
    ).first()
    if current is None:
        raise HTTPException(status_code=409, detail="The current interpretation is unavailable")

    try:
        from app.services.lcr_context import build_lcr_context
        context = build_lcr_context(
            db, person_id, caregiver_id=caregiver_id,
            limit_per_source=8, query=interaction.source_text[:2000],
            include_all_history=False, can_view_documents=can_view_documents,
        )
        sources = context.get("sources") if isinstance(context.get("sources"), dict) else {}
        source_statuses = {
            str(name): str(source.get("status") or "unknown")
            for name, source in sources.items() if isinstance(source, dict)
        }
        source_coverage_details = {
            str(name): {
                "status": str(source.get("status") or "unknown"),
                "candidate_scan_complete": source.get("candidate_scan_complete"),
                "returned_history_complete": source.get("returned_history_complete"),
                "has_more": source.get("has_more"),
                "returned_count": source.get("returned_count"),
                "candidate_count": source.get("candidate_count"),
            }
            for name, source in sources.items() if isinstance(source, dict)
        }
        if not source_statuses:
            raise RuntimeError("lcr_context_returned_no_source_coverage")

        def normalize(value: Any) -> str:
            if not isinstance(value, str):
                return ""
            return " ".join(value.casefold().split())

        def safe_time(value: Any) -> str | None:
            if value is None:
                return None
            if hasattr(value, "isoformat"):
                return value.isoformat()
            return str(value)[:80]

        original = normalize(interaction.source_text)
        exact_matches: list[dict[str, Any]] = []
        potential_conflicts: list[dict[str, Any]] = []
        proposed = current.interpretation if isinstance(current.interpretation, dict) else {}
        proposed_observations = proposed.get("observations") if isinstance(proposed.get("observations"), list) else []
        proposed_claims = [
            {
                "field": item.get("field"),
                "value": item.get("asserted_value") or item.get("statement"),
                "subject_id": interaction.subject_id,
            }
            for item in proposed_observations if isinstance(item, dict)
        ]
        if proposed.get("field") or proposed.get("attribute"):
            proposed_claims.append({
                "field": proposed.get("field") or proposed.get("attribute"),
                "value": proposed.get("asserted_value") or proposed.get("value"),
                "subject_id": interaction.subject_id,
            })
        for source_name, source in sources.items():
            if not isinstance(source, dict) or not isinstance(source.get("items"), list):
                continue
            for item in source["items"]:
                if not isinstance(item, dict):
                    continue
                record_id = item.get("record_id") or item.get("source_record_id") or item.get("id")
                candidate_fields = (
                    "source_text", "asserted_value", "value_text", "content",
                    "description", "title", "summary",
                )
                for field_name in candidate_fields:
                    candidate = normalize(item.get(field_name))
                    if len(original) >= 12 and candidate and (original == candidate or original in candidate):
                        exact_matches.append({
                            "source": str(source_name), "record_id": str(record_id) if record_id else None,
                            "matched_field": field_name, "epistemic_status": item.get("epistemic_state") or item.get("epistemic_status"),
                            "recorded_at": safe_time(item.get("recorded_at")), "occurred_at": safe_time(item.get("occurred_at") or item.get("observed_at")),
                        })
                        break
                existing_field = item.get("field") or item.get("attribute")
                existing_value = item.get("asserted_value") or item.get("value_text") or item.get("content")
                for claim in proposed_claims:
                    proposed_field = claim.get("field")
                    proposed_value = claim.get("value")
                    same_subject = not claim.get("subject_id") or not item.get("subject_id") or str(claim.get("subject_id")) == str(item.get("subject_id"))
                    if (
                        proposed_field and proposed_value is not None
                        and str(existing_field or "").casefold() == str(proposed_field).casefold()
                        and same_subject
                        and normalize(str(existing_value or "")) != normalize(str(proposed_value))
                        and existing_value is not None
                    ):
                        potential_conflicts.append({
                            "source": str(source_name), "record_id": str(record_id) if record_id else None,
                            "field": str(proposed_field), "recorded_at": safe_time(item.get("recorded_at")),
                            "occurred_at": safe_time(item.get("occurred_at") or item.get("observed_at")),
                            "existing_value_sha256": hashlib.sha256(str(existing_value).encode("utf-8")).hexdigest(),
                            "proposed_value_sha256": hashlib.sha256(str(proposed_value).encode("utf-8")).hexdigest(),
                            "interpretation": "potentially_different_value_requires_caregiver_review",
                        })
        partial_states = {
            "partial", "failed", "unavailable", "unavailable_schema", "unavailable_scope",
            "unsearchable", "not_authorized", "unknown",
        }
        partial_sources = sorted(
            name for name, coverage in source_coverage_details.items()
            if (
                coverage["status"] in partial_states
                or coverage["has_more"] is True
                or coverage["candidate_scan_complete"] is not True
                or coverage["returned_history_complete"] is not True
            )
        )
        status = "retrieved_partial" if partial_sources else "retrieved_complete"
        verification = {
            "status": status,
            "source_coverage": source_statuses,
            "source_coverage_details": source_coverage_details,
            "partial_sources": partial_sources,
            "exact_source_matches": exact_matches[:20],
            "potential_conflicts": potential_conflicts[:20],
            "source_snapshot_sha256": context.get("source_snapshot_sha256"),
            "limitations": [
                "A text match is not proof that two reports describe the same event.",
                "A different value may reflect a different time or context; CUAF does not resolve conflicts automatically.",
                "Context retrieval is not clinical verification or diagnosis.",
            ],
        }
    except Exception as exc:
        verification = {
            "status": "unavailable",
            "source_coverage": {},
            "partial_sources": [],
            "exact_source_matches": [],
            "potential_conflicts": [],
            "limitations": ["The LCR context could not be verified; no absence or consistency claim is made."],
            "failure_code": type(exc).__name__,
        }

    # A failed retrieval may leave the SQLAlchemy transaction unusable. Do not
    # pretend a failed context check was persisted; callers must fail closed.
    if verification["status"] == "unavailable":
        return verification
    latest_verification = db.query(CuafContextVerification).filter(
        CuafContextVerification.interaction_id == interaction.id,
        CuafContextVerification.person_id == person_id,
        CuafContextVerification.caregiver_id == caregiver_id,
    ).order_by(CuafContextVerification.verification_revision.desc()).first()
    next_verification_revision = int(
        latest_verification.verification_revision if latest_verification else 0
    ) + 1
    context_snapshot = CuafContextVerification(
        interaction_id=interaction.id,
        interpretation_id=current.id,
        person_id=person_id,
        caregiver_id=caregiver_id,
        verification_revision=next_verification_revision,
        status=verification["status"],
        verification=verification,
        source_snapshot_sha256=(
            str(verification.get("source_snapshot_sha256"))
            if verification.get("source_snapshot_sha256") else None
        ),
    )
    permit_cuaf_governed_insert(db, context_snapshot)
    db.add(context_snapshot)
    db.flush()
    verification["verification_id"] = context_snapshot.id
    interaction.context_status = verification["status"]
    db.add(interaction)
    audit(
        db, person_id=person_id, caregiver_id=caregiver_id,
        interaction_id=interaction.id, event_type="context.verified",
        outcome=verification["status"],
        details={
            "exact_source_match_count": len(verification.get("exact_source_matches", [])),
            "potential_conflict_count": len(verification.get("potential_conflicts", [])),
            "partial_source_count": len(verification.get("partial_sources", [])),
        },
    )
    return verification


def create_action_proposal(
    db: Session, *, interaction: CuafInteraction, person_id: str, caregiver_id: str,
    operation: str, payload: dict[str, Any], idempotency_key: str,
) -> CuafActionProposal:
    policy = OPERATION_POLICIES.get(operation)
    if policy is None:
        raise HTTPException(status_code=422, detail="This operation is not registered with SolenOS authorization policy")
    if interaction.person_id != person_id or interaction.caregiver_id != caregiver_id:
        raise HTTPException(status_code=404, detail="Interaction not found")
    if interaction.state != "understood_confirmed":
        raise HTTPException(status_code=409, detail="Confirm the caregiver's understanding before proposing an action")
    if operation == "lcr.assertion.create" and not interaction.subject_id:
        raise HTTPException(status_code=409, detail="The care-record subject must be explicitly confirmed")
    if operation in CONTEXT_REQUIRED_OPERATIONS and interaction.context_status not in {"retrieved_complete", "retrieved_partial"}:
        raise HTTPException(status_code=409, detail="Verify the relevant Living Care Record context before proposing this action")
    if not idempotency_key or len(idempotency_key) < 16 or len(idempotency_key) > 128:
        raise HTTPException(status_code=422, detail="A 16–128 character idempotency key is required")
    if len(json.dumps(payload, ensure_ascii=False, default=str)) > 50000:
        raise HTTPException(status_code=413, detail="The proposed action is too large")
    fingerprint = payload_fingerprint(payload)
    existing = db.query(CuafActionProposal).filter(
        CuafActionProposal.person_id == person_id,
        CuafActionProposal.idempotency_key == idempotency_key,
    ).with_for_update().first()
    if existing:
        if existing.payload_sha256 != fingerprint or existing.operation != operation:
            raise HTTPException(status_code=409, detail="This action key was already used for a different proposal")
        return existing
    status = "awaiting_approval" if policy["approval"] == "explicit" else (
        "authorized_by_user_action" if policy["approval"] == "user_initiated"
        else "standing_permission_required"
    )
    row = CuafActionProposal(
        interaction_id=interaction.id, person_id=person_id, caregiver_id=caregiver_id,
        operation=operation, risk_level=policy["risk"], payload=payload,
        payload_sha256=fingerprint, policy_version=CUAF_POLICY_VERSION,
        status=status, idempotency_key=idempotency_key,
        expires_at=utcnow() + timedelta(days=1),
    )
    permit_cuaf_governed_insert(db, row)
    db.add(row)
    db.flush()

    if policy["approval"] == "user_initiated":
        authorization_row = CuafAuthorization(
            proposal_id=row.id, person_id=person_id, caregiver_id=caregiver_id,
            decision="approved", approved_payload_sha256=fingerprint,
            decision_version=1, authorization_source="user_initiated",
            reason="Caregiver submitted the explicit save action",
        )
        permit_cuaf_governed_insert(db, authorization_row)
        db.add(authorization_row)
        row.status = "approved"
        status = "approved"

    if policy["approval"] == "standing_permission":
        integration = payload.get("integration")
        resource_id = payload.get("resource_id") or payload.get("calendar_id")
        if not isinstance(integration, str) or not isinstance(resource_id, str):
            raise HTTPException(status_code=403, detail="The integration and exact resource must be specified.")
        grant = require_standing_permission(
            db, person_id=person_id, caregiver_id=caregiver_id,
            integration=integration, capability=operation,
            resource_id=resource_id,
        )
        authorization_expiry = row.expires_at
        if grant.expires_at is not None and (
            authorization_expiry is None or grant.expires_at < authorization_expiry
        ):
            authorization_expiry = grant.expires_at
        authorization_row = CuafAuthorization(
            proposal_id=row.id, person_id=person_id, caregiver_id=caregiver_id,
            decision="approved", approved_payload_sha256=fingerprint,
            decision_version=1, authorization_source="standing_permission",
            reason=grant.id, expires_at=authorization_expiry,
        )
        permit_cuaf_governed_insert(db, authorization_row)
        db.add(authorization_row)
        row.status = "approved"
        status = "approved"

    audit(db, person_id=person_id, caregiver_id=caregiver_id,
          interaction_id=interaction.id, proposal_id=row.id,
          event_type="action.proposed", outcome=status,
          details={"operation": operation, "risk_level": policy["risk"], "payload_sha256": fingerprint})
    return row


def decide_action(
    db: Session, *, proposal: CuafActionProposal, person_id: str, caregiver_id: str,
    decision: str, approved_payload_sha256: str, reason: str | None = None,
) -> CuafAuthorization:
    # Approval/rejection is a single-writer transition. A stale ORM object
    # must not allow two concurrent reviewers to create conflicting decisions.
    locked_proposal = db.query(CuafActionProposal).filter(
        CuafActionProposal.id == proposal.id,
        CuafActionProposal.person_id == person_id,
        CuafActionProposal.caregiver_id == caregiver_id,
    ).populate_existing().with_for_update().first()
    if locked_proposal is None:
        raise HTTPException(status_code=404, detail="Action proposal not found")
    proposal = locked_proposal
    if decision not in {"approved", "rejected"}:
        raise HTTPException(status_code=422, detail="Decision must be approved or rejected")
    policy = OPERATION_POLICIES.get(proposal.operation)
    if policy is None:
        raise HTTPException(status_code=403, detail="The operation is no longer registered")
    if policy.get("approval") == "standing_permission":
        raise HTTPException(status_code=403, detail="This operation requires an active scoped standing permission; explicit action approval cannot replace that grant.")
    if proposal.status != "awaiting_approval":
        raise HTTPException(status_code=409, detail="This action is not awaiting explicit approval")
    # SQLite returns timezone-aware columns as naive datetimes; normalize
    # persisted values before comparing them with the system clock.
    proposal_expires_at = _utc_datetime(proposal.expires_at)
    if proposal_expires_at and proposal_expires_at <= utcnow():
        raise HTTPException(status_code=409, detail="This approval request has expired. Create a fresh proposal before approving it.")
    current_fingerprint = payload_fingerprint(proposal.payload or {})
    if current_fingerprint != proposal.payload_sha256 or approved_payload_sha256 != current_fingerprint:
        raise HTTPException(status_code=409, detail="The proposed action changed. Review the latest version before approving")
    previous = db.query(CuafAuthorization).filter(
        CuafAuthorization.proposal_id == proposal.id,
    ).order_by(CuafAuthorization.decision_version.desc()).first()
    version = int(previous.decision_version if previous else 0) + 1
    authorization = CuafAuthorization(
        proposal_id=proposal.id, person_id=person_id, caregiver_id=caregiver_id,
        decision=decision, approved_payload_sha256=current_fingerprint,
        decision_version=version, authorization_source="explicit",
        reason=reason,
        expires_at=proposal.expires_at,
    )
    permit_cuaf_governed_insert(db, authorization)
    db.add(authorization)
    proposal.status = decision
    db.flush()
    if decision == "approved" and proposal.operation in {
        "lcr.assertion.create", "lcr.assertion.correct", "lcr.assertion.review",
        "lcr.assertion.withdraw", "lcr.record.delete",
    }:
        permits = list(db.info.get("cuaf_authorized_actions") or [])
        permits.append({
            "proposal_id": proposal.id,
            "authorization_id": authorization.id,
            "operation": proposal.operation,
            "person_id": person_id,
            "caregiver_id": caregiver_id,
            "payload_sha256": current_fingerprint,
            "remaining_uses": 2 if proposal.operation == "lcr.assertion.correct" else 1,
        })
        db.info["cuaf_authorized_actions"] = permits
    audit(db, person_id=person_id, caregiver_id=caregiver_id,
          interaction_id=proposal.interaction_id, proposal_id=proposal.id,
          event_type="action.authorization_decided", outcome=decision,
          details={"decision_version": version, "payload_sha256": current_fingerprint})
    return authorization


def _verify_caregiver_authored_result(
    db: Session, *, operation: str, person_id: str, caregiver_id: str,
    payload: dict[str, Any], result: dict[str, Any],
) -> dict[str, Any]:
    """Verify persisted effects; caller-provided result fields are never proof."""
    db.flush()
    if operation in {"lcr.assertion.create", "document.candidate.accept"}:
        assertion_id = result.get("assertion_id")
        if not isinstance(assertion_id, str) or not assertion_id:
            raise ValueError("CUAF assertion receipt is missing its persisted assertion identifier")
        from app.models.care_continuity import CareAssertion
        assertion = db.query(CareAssertion).filter(
            CareAssertion.id == assertion_id,
            CareAssertion.person_id == person_id,
        ).one_or_none()
        if assertion is None:
            raise ValueError("CUAF could not find the assertion after the write")
        checks = {
            "asserted_value": "asserted_value",
            "field": "field",
            "subject_id": "subject_id",
            "subject_type": "subject_type",
            "assertion_kind": "assertion_kind",
            "source_event_id": "source_event_id",
            "source_message_id": "source_message_id",
        }
        for payload_key, model_key in checks.items():
            if payload_key in payload and str(getattr(assertion, model_key)) != str(payload[payload_key]):
                raise ValueError("The persisted assertion does not match the approved action payload")
        expected_evidence = payload.get("evidence_ids")
        if isinstance(expected_evidence, list) and sorted(map(str, assertion.evidence_ids or [])) != sorted(map(str, expected_evidence)):
            raise ValueError("The persisted assertion evidence does not match the approved action payload")
        source_evidence_id = payload.get("source_evidence_id")
        if source_evidence_id is not None and str(source_evidence_id) not in {str(value) for value in (assertion.evidence_ids or [])}:
            raise ValueError("The persisted assertion is missing the approved source evidence")
        return {"verified": True, "assertion_id": assertion.id, "persisted_status": assertion.assertion_status}

    if operation == "lcr.assertion.correct":
        previous_assertion_id = payload.get("previous_assertion_id")
        corrected_assertion_id = result.get("assertion_id")
        if not isinstance(previous_assertion_id, str) or not previous_assertion_id:
            raise ValueError("CUAF correction receipt is missing the superseded assertion identifier")
        if not isinstance(corrected_assertion_id, str) or not corrected_assertion_id:
            raise ValueError("CUAF correction receipt is missing the replacement assertion identifier")
        from app.models.care_continuity import CareAssertion
        previous = db.query(CareAssertion).filter(
            CareAssertion.id == previous_assertion_id,
            CareAssertion.person_id == person_id,
        ).one_or_none()
        corrected = db.query(CareAssertion).filter(
            CareAssertion.id == corrected_assertion_id,
            CareAssertion.person_id == person_id,
        ).one_or_none()
        if previous is None or previous.assertion_status != "superseded":
            raise ValueError("The original assertion was not durably superseded")
        if (
            corrected is None
            or str(corrected.asserted_value) != str(payload.get("asserted_value"))
            or str(corrected.field) != str(payload.get("field"))
            or str(corrected.subject_id) != str(payload.get("subject_id"))
        ):
            raise ValueError("The replacement assertion does not match the approved CUAF correction")
        return {
            "verified": True,
            "previous_assertion_id": str(previous.id),
            "assertion_id": str(corrected.id),
            "persisted_status": str(previous.assertion_status),
        }

    if operation in {"lcr.assertion.withdraw", "lcr.assertion.review"}:
        assertion_id = result.get("assertion_id") or payload.get("assertion_id")
        if not isinstance(assertion_id, str) or not assertion_id:
            raise ValueError("CUAF assertion lifecycle receipt is missing its persisted assertion identifier")
        from app.models.care_continuity import CareAssertion
        assertion = db.query(CareAssertion).filter(
            CareAssertion.id == assertion_id,
            CareAssertion.person_id == person_id,
        ).one_or_none()
        expected_status = (
            "withdrawn" if operation == "lcr.assertion.withdraw"
            else payload.get("assertion_status")
        )
        if assertion is None or not expected_status or assertion.assertion_status != expected_status:
            raise ValueError("The care assertion lifecycle status was not persisted as approved")
        expected_value = payload.get("expected_asserted_value")
        if expected_value is not None and str(assertion.asserted_value) != str(expected_value):
            raise ValueError("The care assertion changed while its lifecycle action was being verified")
        return {
            "verified": True,
            "assertion_id": str(assertion.id),
            "persisted_status": str(assertion.assertion_status),
        }

    if operation == "lcr.assertion.correct":
        previous_id = result.get("previous_assertion_id")
        replacement_id = result.get("replacement_assertion_id")
        if not all(isinstance(value, str) and value for value in (previous_id, replacement_id)):
            raise ValueError("CUAF correction receipt must identify both the superseded and replacement assertions")
        from app.models.care_continuity import CareAssertion
        previous = db.query(CareAssertion).filter(
            CareAssertion.id == previous_id, CareAssertion.person_id == person_id,
        ).one_or_none()
        replacement = db.query(CareAssertion).filter(
            CareAssertion.id == replacement_id, CareAssertion.person_id == person_id,
        ).one_or_none()
        if previous is None or replacement is None or previous.assertion_status != "superseded":
            raise ValueError("The previous assertion and its superseding replacement were not both persisted")
        if (
            payload.get("expected_asserted_value") is not None
            and str(previous.asserted_value) != str(payload["expected_asserted_value"])
        ):
            raise ValueError("The superseded assertion differs from the approved correction target")
        if payload.get("asserted_value") is not None and str(replacement.asserted_value) != str(payload["asserted_value"]):
            raise ValueError("The replacement assertion differs from the approved correction")
        for key in ("subject_id", "subject_type", "field", "assertion_kind"):
            if key in payload and str(getattr(replacement, key)) != str(payload[key]):
                raise ValueError("The replacement assertion scope differs from the approved correction")
        return {"verified": True, "previous_assertion_id": previous.id, "replacement_assertion_id": replacement.id}

    if operation in {"document.upload", "evidence.create"}:
        evidence_id = result.get("evidence_id") or payload.get("evidence_id")
        if not isinstance(evidence_id, str) or not evidence_id:
            raise ValueError("CUAF evidence receipt is missing its persisted evidence identifier")
        from app.models.care import Evidence
        evidence = db.query(Evidence).filter(
            Evidence.id == evidence_id, Evidence.person_id == person_id,
        ).one_or_none()
        if evidence is None:
            raise ValueError("The evidence upload was not persisted")
        checks = {
            "evidence_type": "type",
            "source_text_sha256": "source_text_sha256",
            "uploaded_by_caregiver_id": "uploaded_by_caregiver_id",
            "parent_evidence_id": "parent_evidence_id",
        }
        for payload_key, model_key in checks.items():
            if payload_key in payload and str(getattr(evidence, model_key) or "") != str(payload[payload_key] or ""):
                raise ValueError("The persisted evidence does not match the approved upload action")
        return {"verified": True, "evidence_id": str(evidence.id), "evidence_type": str(evidence.type)}

    if operation == "appointment.booking_status.update":
        appointment_id = result.get("appointment_id") or payload.get("appointment_id")
        if not isinstance(appointment_id, str) or not appointment_id:
            raise ValueError("CUAF booking-status receipt is missing its appointment identifier")
        from app.models.time_location import Appointment
        appointment = db.query(Appointment).filter(
            Appointment.id == appointment_id, Appointment.person_id == person_id,
        ).one_or_none()
        if appointment is None:
            raise ValueError("The appointment booking status was not persisted")
        expected_status = payload.get("new_booking_status")
        if not isinstance(expected_status, str) or str(appointment.booking_status) != expected_status:
            raise ValueError("The persisted appointment booking status differs from the approved change")
        if expected_status == "confirmed":
            if (
                str(appointment.booking_confirmation_method or "") != str(payload.get("confirmation_method") or "")
                or str(appointment.booking_confirmation_note or "") != str(payload.get("confirmation_note") or "")
                or str(appointment.booking_confirmed_by_caregiver_id or "") != str(payload.get("booking_confirmed_by_caregiver_id") or "")
                or appointment.booking_confirmed_at is None
            ):
                raise ValueError("The provider confirmation lacks matching persisted caregiver attribution")
        if expected_status in {"confirmed", "rescheduled"}:
            previous_schedule = payload.get("previous_schedule") if isinstance(payload.get("previous_schedule"), dict) else {}
            next_schedule = payload.get("new_schedule") if isinstance(payload.get("new_schedule"), dict) else {}
            if next_schedule != previous_schedule:
                if str(appointment.scheduled_date or "") != str(next_schedule.get("scheduled_date") or ""):
                    raise ValueError("The persisted appointment date differs from the approved booking transition")
                expected_time = next_schedule.get("scheduled_at")
                if expected_time is None and appointment.scheduled_at is not None:
                    raise ValueError("The persisted appointment time differs from the approved booking transition")
                if expected_time is not None:
                    expected = datetime.fromisoformat(str(expected_time).replace("Z", "+00:00"))
                    actual = appointment.scheduled_at
                    if actual is None:
                        raise ValueError("The persisted appointment time is missing")
                    if actual.tzinfo is None:
                        actual = actual.replace(tzinfo=timezone.utc)
                    if expected.tzinfo is None:
                        expected = expected.replace(tzinfo=timezone.utc)
                    if actual.astimezone(timezone.utc) != expected.astimezone(timezone.utc):
                        raise ValueError("The persisted appointment time differs from the approved booking transition")
                if expected_status == "confirmed" and appointment.status != "scheduled":
                    raise ValueError("The newly confirmed appointment was not moved into scheduled visit state")
        if expected_status == "cancelled" and appointment.status != "cancelled":
            raise ValueError("The appointment was not cancelled with its booking status")
        if expected_status == "rescheduled" and appointment.status != "rescheduled":
            raise ValueError("The appointment visit lifecycle was not marked rescheduled")
        if expected_status == "rescheduled":
            schedule = payload.get("new_schedule") if isinstance(payload.get("new_schedule"), dict) else {}
            if str(appointment.scheduled_date or "") != str(schedule.get("scheduled_date") or ""):
                raise ValueError("The persisted rescheduled date differs from the approved booking change")
            expected_time = schedule.get("scheduled_at")
            if expected_time is None and appointment.scheduled_at is not None:
                raise ValueError("The persisted rescheduled time differs from the approved booking change")
            if expected_time is not None:
                expected = datetime.fromisoformat(str(expected_time).replace("Z", "+00:00"))
                actual = appointment.scheduled_at
                if actual is None:
                    raise ValueError("The persisted rescheduled appointment time is missing")
                if actual.tzinfo is None:
                    actual = actual.replace(tzinfo=timezone.utc)
                if expected.tzinfo is None:
                    expected = expected.replace(tzinfo=timezone.utc)
                if actual.astimezone(timezone.utc) != expected.astimezone(timezone.utc):
                    raise ValueError("The persisted rescheduled appointment time differs from the approved change")
        return {
            "verified": True,
            "appointment_id": str(appointment.id),
            "booking_status": str(appointment.booking_status),
            "caregiver_confirmation_recorded": expected_status == "confirmed",
        }

    if operation in {"appointment.create", "appointment.update", "appointment.cancel"}:
        appointment_id = result.get("appointment_id") or payload.get("appointment_id")
        if not isinstance(appointment_id, str) or not appointment_id:
            raise ValueError("CUAF appointment receipt is missing its persisted appointment identifier")
        from app.models.time_location import Appointment
        appointment = db.query(Appointment).filter(
            Appointment.id == appointment_id, Appointment.person_id == person_id,
        ).one_or_none()
        if appointment is None:
            raise ValueError("The appointment was not persisted")
        if operation == "appointment.create":
            checks = {
                "title": "title", "status": "status", "booking_status": "booking_status",
                "booking_confirmation_method": "booking_confirmation_method",
                "booking_confirmation_note": "booking_confirmation_note",
                "booking_confirmed_by_caregiver_id": "booking_confirmed_by_caregiver_id",
                "booking_contact": "booking_contact",
                "booking_instructions": "booking_instructions",
                "creation_idempotency_key": "creation_idempotency_key",
                "creation_request_sha256": "creation_request_sha256",
                "provider": "provider", "healthcare_org": "healthcare_org", "location": "location",
                "location_type": "location_type", "scheduled_at_timezone": "scheduled_at_timezone",
                "scheduled_date": "scheduled_date", "time_precision": "time_precision",
                "preparation_notes": "preparation_notes", "documents_to_bring": "documents_to_bring",
                "medication_questions": "medication_questions", "travel_notes": "travel_notes",
                "time_provenance": "time_provenance", "location_provenance": "location_provenance",
                "evidence_ids": "evidence_ids",
                "created_by_caregiver_id": "created_by_caregiver_id",
            }
            for payload_key, model_key in checks.items():
                if payload_key in payload and str(getattr(appointment, model_key) or "") != str(payload[payload_key] or ""):
                    raise ValueError("The persisted appointment does not match the submitted details")
            if appointment.booking_status != "not_booked" or appointment.booking_confirmed_at is not None:
                raise ValueError("A newly created appointment cannot be marked as provider-confirmed")
            scheduled = payload.get("scheduled_at")
            if "scheduled_at" in payload and scheduled is None and appointment.scheduled_at is not None:
                raise ValueError("The persisted appointment has an unexpected scheduled date")
            if scheduled:
                expected = datetime.fromisoformat(str(scheduled).replace("Z", "+00:00"))
                actual = appointment.scheduled_at
                if actual is None:
                    raise ValueError("The persisted appointment is missing its submitted date")
                if actual.tzinfo is None:
                    actual = actual.replace(tzinfo=timezone.utc)
                if expected.tzinfo is None:
                    expected = expected.replace(tzinfo=timezone.utc)
                if actual.astimezone(timezone.utc) != expected.astimezone(timezone.utc):
                    raise ValueError("The persisted appointment date differs from the submitted details")
            expected_date_only = payload.get("scheduled_date")
            actual_date_only = appointment.scheduled_date
            if str(actual_date_only or "") != str(expected_date_only or ""):
                raise ValueError("The persisted date-only appointment value differs from the submitted details")
        else:
            if payload.get("new_status") is not None and str(appointment.status) != str(payload["new_status"]):
                raise ValueError("The appointment status differs from the approved change")
            expected_date = payload.get("new_scheduled_at")
            actual_date = appointment.scheduled_at
            if expected_date is None and actual_date is not None:
                raise ValueError("The appointment date differs from the approved change")
            if expected_date is not None:
                expected = datetime.fromisoformat(str(expected_date).replace("Z", "+00:00"))
                if actual_date is None:
                    raise ValueError("The appointment date differs from the approved change")
                if actual_date.tzinfo is None:
                    actual_date = actual_date.replace(tzinfo=timezone.utc)
                if expected.tzinfo is None:
                    expected = expected.replace(tzinfo=timezone.utc)
                if actual_date.astimezone(timezone.utc) != expected.astimezone(timezone.utc):
                    raise ValueError("The appointment date differs from the approved change")
            expected_date_only = payload.get("new_scheduled_date")
            if str(appointment.scheduled_date or "") != str(expected_date_only or ""):
                raise ValueError("The appointment date-only value differs from the approved change")
            expected_precision = payload.get("new_time_precision")
            if "new_time_precision" in payload and str(appointment.time_precision) != str(expected_precision):
                raise ValueError("The appointment time precision differs from the approved change")
            expected_timezone = payload.get("new_scheduled_at_timezone")
            if "new_scheduled_at_timezone" in payload and str(appointment.scheduled_at_timezone or "") != str(expected_timezone or ""):
                raise ValueError("The appointment time zone differs from the approved change")
            expected_booking_status = payload.get("new_booking_status")
            if expected_booking_status is not None and str(appointment.booking_status) != str(expected_booking_status):
                raise ValueError("The appointment booking status differs from the approved lifecycle change")
            if operation == "appointment.cancel" and appointment.status != "cancelled":
                raise ValueError("The appointment was not marked cancelled")
            status_event_id = payload.get("status_change_event_id")
            if status_event_id:
                from app.models.care import CareEvent
                status_event = db.query(CareEvent).filter(
                    CareEvent.id == status_event_id,
                    CareEvent.person_id == person_id,
                    CareEvent.event_type == "appointment_status_change",
                ).one_or_none()
                if status_event is None or str(appointment.status) not in str(status_event.description or ""):
                    raise ValueError("The appointment lifecycle event was not persisted with the approved status")
        return {"verified": True, "appointment_id": str(appointment.id), "status": str(appointment.status)}

    if operation == "daily.capture":
        event_id = result.get("care_event_id") or payload.get("event_id")
        if not isinstance(event_id, str) or not event_id:
            raise ValueError("CUAF Daily Care receipt is missing its persisted event identifier")
        from app.models.care import CareEvent as CareEventModel
        event = db.query(CareEventModel).filter(
            CareEventModel.id == event_id,
            CareEventModel.person_id == person_id,
        ).one_or_none()
        if event is None:
            raise ValueError("The Daily Care event was not persisted")
        if payload.get("event_type") is not None and str(event.event_type) != str(payload["event_type"]):
            raise ValueError("The persisted Daily Care event type differs from the approved payload")
        if isinstance(payload.get("evidence_ids"), list) and sorted(map(str, event.evidence_ids or [])) != sorted(map(str, payload["evidence_ids"])):
            raise ValueError("The persisted Daily Care evidence differs from the approved payload")
        return {"verified": True, "care_event_id": str(event.id), "persisted_status": str(event.status)}

    if operation == "care_event.correct":
        target_id = result.get("target_event_id") or payload.get("target_event_id")
        correction_id = result.get("correction_id") or payload.get("correction_id")
        if not all(isinstance(value, str) and value for value in (target_id, correction_id)):
            raise ValueError("CUAF care-event correction receipt is missing its source identifiers")
        from app.models.care import CareEvent as CareEventModel
        from app.models.care_continuity import CareRecordRelationship
        original = db.query(CareEventModel).filter(
            CareEventModel.id == target_id,
            CareEventModel.person_id == person_id,
        ).one_or_none()
        relationship = db.query(CareRecordRelationship.id).filter(
            CareRecordRelationship.person_id == person_id,
            CareRecordRelationship.source_type == "correction",
            CareRecordRelationship.source_id == correction_id,
            CareRecordRelationship.relationship_type == "corrects",
            CareRecordRelationship.target_type == "care_event",
            CareRecordRelationship.target_id == target_id,
        ).one_or_none()
        if original is None or original.status != "superseded" or relationship is None:
            raise ValueError("The original event and its correction relationship were not both persisted")
        return {"verified": True, "target_event_id": target_id, "correction_id": correction_id}

    if operation == "handoff.draft.approve":
        draft_id = result.get("draft_id")
        revision_number = result.get("revision_number")
        if not isinstance(draft_id, str) or not isinstance(revision_number, int):
            raise ValueError("CUAF handoff approval receipt is missing its draft revision")
        from app.models.privacy_delivery import HandoffDraft
        draft = db.query(HandoffDraft).filter(
            HandoffDraft.id == draft_id,
            HandoffDraft.person_id == person_id,
            HandoffDraft.caregiver_id == caregiver_id,
        ).one_or_none()
        parameters = draft.approval_parameters if draft and isinstance(draft.approval_parameters, dict) else {}
        expected_parameters = {
            "recipient_caregiver_ids": sorted(payload.get("recipient_caregiver_ids") or []),
            "scope": sorted(payload.get("scope") or []),
            "expires_at": payload.get("expires_at"),
            "reviewed_source_refs": sorted(payload.get("reviewed_source_refs") or []),
            "semantic_review_acknowledged": payload.get("semantic_review_acknowledged") is True,
            "incomplete_sources_acknowledged": payload.get("incomplete_sources_acknowledged") is True,
            "model_context_omissions_acknowledged": payload.get("model_context_omissions_acknowledged") is True,
        }
        if (
            draft is None or int(draft.revision_number) != revision_number
            or draft.approval_revision != revision_number
            or draft.approval_content_sha256 != payload.get("content_sha256")
            or draft.review_status not in {"approved_for_sharing", "shared"}
            or parameters != expected_parameters
        ):
            raise ValueError("The handoff draft approval does not match the persisted revision and sharing parameters")
        return {"verified": True, "draft_id": draft.id, "revision_number": revision_number}

    if operation == "handoff.send":
        handoff_id = result.get("handoff_id")
        if not isinstance(handoff_id, str) or not handoff_id:
            raise ValueError("CUAF handoff send receipt is missing its persisted handoff identifier")
        from app.models.privacy_delivery import HandoffRecord, HandoffRecipient, HandoffDraft
        from app.models.notifications import CareNotification
        handoff = db.query(HandoffRecord).filter(
            HandoffRecord.id == handoff_id,
            HandoffRecord.person_id == person_id,
            HandoffRecord.created_by == caregiver_id,
        ).one_or_none()
        if handoff is None:
            raise ValueError("The handoff was not persisted")
        expected_recipients = sorted(map(str, payload.get("recipient_caregiver_ids") or []))
        actual_recipients = sorted(
            str(row.recipient_id) for row in db.query(HandoffRecipient).filter(
                HandoffRecipient.handoff_id == handoff_id,
                HandoffRecipient.person_id == person_id,
            ).all()
        )
        if actual_recipients != expected_recipients:
            raise ValueError("The persisted handoff recipients differ from the approved recipients")
        if sorted(map(str, handoff.scope_snapshot or [])) != sorted(map(str, payload.get("scope") or [])):
            raise ValueError("The persisted handoff scope differs from the approved scope")
        metadata = handoff.record_metadata if isinstance(handoff.record_metadata, dict) else {}
        if metadata.get("request_fingerprint") != payload.get("request_fingerprint"):
            raise ValueError("The persisted handoff request differs from the approved send action")
        expected_expiry = payload.get("expires_at")
        actual_expiry_value = handoff.expires_at
        if actual_expiry_value is not None and actual_expiry_value.tzinfo is None:
            actual_expiry_value = actual_expiry_value.replace(tzinfo=timezone.utc)
        actual_expiry = actual_expiry_value.isoformat() if actual_expiry_value else None
        if actual_expiry != expected_expiry:
            raise ValueError("The persisted handoff expiry differs from the approved send action")
        expected_summary_hash = payload.get("summary_content_sha256")
        if expected_summary_hash is not None:
            summary = handoff.summary_snapshot if isinstance(handoff.summary_snapshot, dict) else {}
            if summary.get("content_sha256") != expected_summary_hash:
                raise ValueError("The shared handoff content differs from the approved draft")
        expected_draft_hash = payload.get("draft_approval_content_sha256")
        notification_count = db.query(CareNotification.id).filter(
            CareNotification.person_id == person_id,
            CareNotification.source_event_id == handoff_id,
            CareNotification.caregiver_id.in_(expected_recipients or ["__none__"]),
        ).count()
        if notification_count != len(expected_recipients):
            raise ValueError("The handoff notifications were not persisted for every approved recipient")
        draft_id = payload.get("draft_id")
        if draft_id:
            if not expected_draft_hash:
                raise ValueError("The handoff send approval is missing the approved draft content fingerprint")
            draft = db.query(HandoffDraft).filter(
                HandoffDraft.id == draft_id,
                HandoffDraft.person_id == person_id,
                HandoffDraft.caregiver_id == caregiver_id,
                HandoffDraft.review_status == "shared",
                HandoffDraft.approval_content_sha256 == expected_draft_hash,
            ).one_or_none()
            if draft is None:
                raise ValueError("The approved handoff draft was not marked shared")
        return {"verified": True, "handoff_id": handoff.id, "recipient_count": len(actual_recipients)}

    if operation == "appointment.workspace.save":
        workspace_id = result.get("workspace_id")
        revision_id = result.get("revision_id")
        if not all(isinstance(value, str) and value for value in (workspace_id, revision_id)):
            raise ValueError("CUAF workspace receipt must identify its saved workspace and revision")
        from app.models.appointment_workspace import AppointmentWorkspaceRecord, AppointmentWorkspaceRevision
        workspace = db.query(AppointmentWorkspaceRecord).filter(
            AppointmentWorkspaceRecord.id == workspace_id,
            AppointmentWorkspaceRecord.person_id == person_id,
        ).one_or_none()
        revision = db.query(AppointmentWorkspaceRevision).filter(
            AppointmentWorkspaceRevision.id == revision_id,
            AppointmentWorkspaceRevision.person_id == person_id,
            AppointmentWorkspaceRevision.record_id == workspace_id,
        ).one_or_none()
        if workspace is None or revision is None:
            raise ValueError("The appointment workspace revision was not persisted")
        if payload.get("revision_number") is not None and int(payload["revision_number"]) != int(revision.revision_number):
            raise ValueError("The persisted appointment workspace revision does not match the approved revision")
        return {"verified": True, "workspace_id": workspace.id, "revision_id": revision.id}

    if operation == "calendar.event.understand":
        event_id = result.get("event_id")
        if not isinstance(event_id, str) or not event_id:
            raise ValueError("CUAF calendar understanding receipt must identify the event")
        from app.models.calendar_intelligence import ExternalCalendarEvent
        event = db.query(ExternalCalendarEvent).filter(
            ExternalCalendarEvent.id == event_id,
            ExternalCalendarEvent.person_id == person_id,
            ExternalCalendarEvent.caregiver_id == caregiver_id,
        ).one_or_none()
        expected_status = payload.get("understanding_status")
        if event is None or event.source_hash != payload.get("source_hash"):
            raise ValueError("The calendar event changed before its understanding was verified")
        if event.understanding_status != expected_status:
            raise ValueError("The caregiver's calendar understanding was not persisted")
        if (event.caregiver_confirmed_category or "") != str(payload.get("category") or ""):
            raise ValueError("The caregiver-confirmed calendar category does not match the approved understanding")
        expected_note_hash = payload.get("correction_note_sha256")
        actual_note = None
        if event.caregiver_note_ciphertext:
            from app.api.plugins import _dec
            actual_note = _dec(event.caregiver_note_ciphertext)
        actual_note_hash = hashlib.sha256(actual_note.strip().encode("utf-8")).hexdigest() if actual_note and actual_note.strip() else None
        if actual_note_hash != expected_note_hash:
            raise ValueError("The caregiver clarification note does not match the approved understanding")
        return {"verified": True, "event_id": event.id, "understanding_status": event.understanding_status}

    if operation == "calendar.event.link":
        event_id = result.get("event_id")
        appointment_id = payload.get("appointment_id")
        if not isinstance(event_id, str) or not event_id or not isinstance(appointment_id, str) or not appointment_id:
            raise ValueError("CUAF calendar link receipt must identify the event and appointment")
        from app.models.calendar_intelligence import ExternalCalendarEvent
        event = db.query(ExternalCalendarEvent).filter(
            ExternalCalendarEvent.id == event_id,
            ExternalCalendarEvent.person_id == person_id,
            ExternalCalendarEvent.caregiver_id == caregiver_id,
        ).one_or_none()
        if event is None or str(event.appointment_id) != appointment_id:
            raise ValueError("The calendar event was not linked to the approved appointment")
        if payload.get("source_hash") and event.source_hash != payload["source_hash"]:
            raise ValueError("The calendar event source changed before the approved link was verified")
        return {"verified": True, "event_id": event.id, "appointment_id": appointment_id}

    raise ValueError("No persisted-outcome verifier is registered for this CUAF operation")


def _discard_unused_assertion_permit(db: Session, proposal_id: str) -> None:
    """A reused assertion may require no write; never leave its unused permit live."""
    db.info["cuaf_authorized_actions"] = [
        permit for permit in (db.info.get("cuaf_authorized_actions") or [])
        if permit.get("proposal_id") != proposal_id
    ]


def record_caregiver_authored_operation(
    db: Session, *, person_id: str, caregiver_id: str, channel: str,
    intent: str, operation: str, source_text: str,
    payload: dict[str, Any], idempotency_key: str,
    result: dict[str, Any] | None = None,
    context_status: str = "not_required",
    execute_now: bool = True,
) -> dict[str, Any]:
    """Persist the user's explicit module action through the shared CUAF gateway."""
    policy = OPERATION_POLICIES.get(operation)
    if policy is None:
        raise HTTPException(status_code=422, detail="This operation is not registered with CUAF")
    fingerprint = payload_fingerprint(payload)
    existing = db.query(CuafActionProposal).filter(
        CuafActionProposal.person_id == person_id,
        CuafActionProposal.idempotency_key == idempotency_key,
    ).with_for_update().first()
    if existing:
        if existing.operation != operation or existing.payload_sha256 != fingerprint:
            raise HTTPException(status_code=409, detail="The action key is already bound to a different operation")
        authorization = db.query(CuafAuthorization).filter(
            CuafAuthorization.proposal_id == existing.id,
            CuafAuthorization.person_id == person_id,
            CuafAuthorization.caregiver_id == caregiver_id,
            CuafAuthorization.decision == "approved",
        ).order_by(CuafAuthorization.decision_version.desc()).first()
        execution = db.query(CuafExecutionRecord).filter(
            CuafExecutionRecord.proposal_id == existing.id,
            CuafExecutionRecord.person_id == person_id,
        ).order_by(CuafExecutionRecord.created_at.desc()).first()
        if execute_now and existing.status in {"approved", "authorized_by_user_action"} and authorization:
            execution = execute_approved_action(
                db, proposal=existing, authorization=authorization,
                person_id=person_id, caregiver_id=caregiver_id,
                idempotency_key="cuaf-execution:" + idempotency_key,
                handler=lambda approved_payload: _verify_caregiver_authored_result(db, operation=operation, person_id=person_id, caregiver_id=caregiver_id, payload=approved_payload, result=result or {}),
            )
            _discard_unused_assertion_permit(db, existing.id)
        return {"proposal": existing, "authorization": authorization, "execution": execution}

    if not source_text.strip():
        raise HTTPException(status_code=422, detail="A caregiver-authored action statement is required")
    if len(source_text) > 12000:
        raise HTTPException(status_code=413, detail="The caregiver-authored action statement is too large")

    interaction = CuafInteraction(
        person_id=person_id, caregiver_id=caregiver_id, channel=channel,
        source_text=source_text, intent=intent, subject_id=person_id,
        understanding_status="confirmed", context_status=context_status,
        state="understood_confirmed", confirmed_at=utcnow(),
    )
    db.add(interaction)
    db.flush()
    interpretation = CuafInterpretation(
        interaction_id=interaction.id, person_id=person_id, caregiver_id=caregiver_id,
        revision=1,
        interpretation={
            "summary": source_text,
            "original_statement": source_text,
            "source": "caregiver_authored_explicit_module_action",
            "interpretation_mode": "caregiver_authored",
        },
        understanding_status="understood", ambiguity_items=[],
        missing_context=[], conflicts=[],
        origin="caregiver_authored",
    )
    db.add(interpretation)
    db.flush()
    interaction.current_interpretation_id = interpretation.id

    proposal = create_action_proposal(
        db, interaction=interaction, person_id=person_id, caregiver_id=caregiver_id,
        operation=operation, payload=payload, idempotency_key=idempotency_key,
    )
    authorization = None
    if policy["approval"] == "explicit":
        authorization = decide_action(
            db, proposal=proposal, person_id=person_id, caregiver_id=caregiver_id,
            decision="approved", approved_payload_sha256=proposal.payload_sha256,
            reason="Caregiver explicitly approved this module action after its module-specific review.",
        )
    elif policy["approval"] == "user_initiated":
        # create_action_proposal stages the matching user_initiated authorization
        # with autoflush potentially disabled. Flush before querying for it;
        # otherwise valid direct-save actions fail closed with a false 403.
        db.flush()
        authorization = db.query(CuafAuthorization).filter(
            CuafAuthorization.proposal_id == proposal.id,
            CuafAuthorization.person_id == person_id,
            CuafAuthorization.caregiver_id == caregiver_id,
            CuafAuthorization.decision == "approved",
            CuafAuthorization.authorization_source == "user_initiated",
            CuafAuthorization.approved_payload_sha256 == proposal.payload_sha256,
        ).order_by(CuafAuthorization.decision_version.desc()).first()

    execution = None
    if execute_now:
        if authorization is None:
            raise HTTPException(status_code=403, detail="No applicable authorization exists for this operation")
        execution = execute_approved_action(
            db, proposal=proposal, authorization=authorization,
            person_id=person_id, caregiver_id=caregiver_id,
            idempotency_key="cuaf-execution:" + idempotency_key,
            handler=lambda approved_payload: _verify_caregiver_authored_result(db, operation=operation, person_id=person_id, caregiver_id=caregiver_id, payload=approved_payload, result=result or {}),
        )
        _discard_unused_assertion_permit(db, proposal.id)
    audit(
        db, person_id=person_id, caregiver_id=caregiver_id,
        interaction_id=interaction.id, proposal_id=proposal.id,
        event_type="module.operation_governed",
        outcome=execution.status if execution else proposal.status,
        details={"operation": operation, "channel": channel, "payload_sha256": proposal.payload_sha256},
    )
    return {"interaction": interaction, "proposal": proposal, "authorization": authorization, "execution": execution}


def execute_approved_action(
    db: Session, *, proposal: CuafActionProposal, authorization: CuafAuthorization,
    person_id: str, caregiver_id: str, idempotency_key: str,
    handler: Callable[[dict[str, Any]], dict[str, Any]],
) -> CuafExecutionRecord:
    """Execute only a registered server handler; caller owns the DB transaction."""
    # Serialize first-time execution on the proposal row. Locking only a
    # pre-existing receipt is insufficient because concurrent requests can
    # both observe no receipt and invoke the handler before either inserts one.
    locked_proposal = db.query(CuafActionProposal).filter(
        CuafActionProposal.id == proposal.id,
        CuafActionProposal.person_id == person_id,
        CuafActionProposal.caregiver_id == caregiver_id,
    ).populate_existing().with_for_update().first()
    if locked_proposal is None:
        raise HTTPException(status_code=404, detail="Action proposal not found")

    locked_authorization = db.query(CuafAuthorization).filter(
        CuafAuthorization.id == authorization.id,
        CuafAuthorization.proposal_id == locked_proposal.id,
        CuafAuthorization.person_id == person_id,
        CuafAuthorization.caregiver_id == caregiver_id,
    ).populate_existing().with_for_update().first()
    if locked_authorization is None:
        raise HTTPException(status_code=403, detail="Authorization does not belong to this action")

    current_fingerprint = payload_fingerprint(locked_proposal.payload or {})
    if current_fingerprint != locked_proposal.payload_sha256 or current_fingerprint != locked_authorization.approved_payload_sha256:
        raise HTTPException(status_code=409, detail="The approved action has changed")

    # Check the receipt only after the proposal lock: a concurrent retry waits
    # for the first transaction, then returns the committed result.
    existing = db.query(CuafExecutionRecord).filter(
        CuafExecutionRecord.proposal_id == locked_proposal.id,
        CuafExecutionRecord.person_id == person_id,
        CuafExecutionRecord.idempotency_key == idempotency_key,
    ).with_for_update().first()
    if existing:
        if existing.payload_sha256 != current_fingerprint:
            raise HTTPException(status_code=409, detail="Execution key was already used for a different action")
        return existing

    if locked_proposal.status not in {"approved", "authorized_by_user_action"}:
        raise HTTPException(status_code=409, detail="This action is not in an executable state")
    if locked_authorization.decision != "approved":
        raise HTTPException(status_code=403, detail="Explicit approval is required")
    authorization_expires_at = _utc_datetime(locked_authorization.expires_at)
    if authorization_expires_at and authorization_expires_at <= utcnow():
        raise HTTPException(status_code=403, detail="The authorization has expired")
    if locked_authorization.authorization_source == "standing_permission":
        grant = db.query(CuafPermissionGrant).filter(
            CuafPermissionGrant.id == locked_authorization.reason,
            CuafPermissionGrant.person_id == person_id,
            CuafPermissionGrant.caregiver_id == caregiver_id,
        ).with_for_update().first()
        grant_expires_at = _utc_datetime(grant.expires_at) if grant is not None else None
        if grant is None or grant.revoked_at is not None or (grant_expires_at and grant_expires_at <= utcnow()):
            raise HTTPException(status_code=403, detail="The standing permission is no longer active")

    # Never execute stale ORM instances supplied by a caller.
    proposal = locked_proposal
    authorization = locked_authorization
    savepoint = db.begin_nested()
    try:
        result = handler(dict(proposal.payload or {}))
        if not isinstance(result, dict):
            raise TypeError("CUAF operation handlers must return a result object")
        savepoint.commit()
        verified = result.get("verified") is True
        record = CuafExecutionRecord(
            proposal_id=proposal.id, authorization_id=authorization.id,
            person_id=person_id, caregiver_id=caregiver_id,
            idempotency_key=idempotency_key, payload_sha256=current_fingerprint,
            status="verified" if verified else "executed",
            result=result, executed_at=utcnow(),
            verified_at=utcnow() if verified else None,
        )
    except Exception as exc:
        savepoint.rollback()
        logger.error(
            "CUAF handler failed for operation=%s (exception_type=%s)",
            proposal.operation,
            type(exc).__name__,
        )
        record = CuafExecutionRecord(
            proposal_id=proposal.id, authorization_id=authorization.id,
            person_id=person_id, caregiver_id=caregiver_id,
            idempotency_key=idempotency_key, payload_sha256=current_fingerprint,
            status="failed", result={}, failure_code="handler_failed",
        )
    permit_cuaf_governed_insert(db, record)
    db.add(record)
    proposal.status = record.status
    audit(db, person_id=person_id, caregiver_id=caregiver_id,
          interaction_id=proposal.interaction_id, proposal_id=proposal.id,
          event_type="action.execution_completed", outcome=record.status,
          details={"execution_id": record.id, "payload_sha256": current_fingerprint})
    return record
