from datetime import datetime, timedelta, timezone
from typing import Literal
import hashlib
import json
import uuid

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field, field_validator
from sqlalchemy.orm import Session
from sqlalchemy import MetaData, Table, inspect, select, text

from app.core.database import get_db
from app.models.anonymous_session import AnonymousSession
from app.models.caregiver_access import CaregiverAccessGrant
from app.models.care import Caregiver, Person
from app.models.collaboration import ConsentRecord
from app.models.notifications import CareNotification
from app.services.caregiver_permissions import require_caregiver_permission
from app.services.cuaf import record_caregiver_authored_operation
from app.services.care_continuity_execution import has_unresolved_care_dependency_reassessment
from app.models.privacy_delivery import (
    AuditLogEvent,
    HandoffAccessLog,
    HandoffAcknowledgement,
    HandoffRecipient,
    HandoffRecord,
    HandoffDraft,
)

router = APIRouter(prefix="/handoffs", tags=["care handoffs"])
ALLOWED_SCOPE = {"lcr_summary", "open_loops", "appointments", "documents"}
POLICY_VERSION = "handoff-v1"


def _plain_language_summary_for_shared_scope(
    summary: dict | None,
    included_source_refs: set[str],
) -> tuple[dict | None, str | None]:
    """Keep a generated overview only when every statement source is shared."""
    if not isinstance(summary, dict):
        return None, None
    if summary.get("status") != "ready_for_caregiver_review":
        return None, str(
            summary.get("reason")
            or "A short overview was not prepared. The saved care entries are included below."
        )[:400]
    overview_refs = summary.get("overview_source_refs")
    overview_refs = overview_refs if isinstance(overview_refs, list) else []
    if (
        not overview_refs
        or any(not isinstance(ref, str) or ref not in included_source_refs for ref in overview_refs)
    ):
        return None, (
            "The short overview was not included because it refers to care details "
            "that were not selected for sharing."
        )
    shared_points = []
    key_points = summary.get("key_points")
    key_points = key_points if isinstance(key_points, list) else []
    for point in key_points:
        if not isinstance(point, dict):
            continue
        point_refs = point.get("source_refs")
        if (
            isinstance(point_refs, list) and point_refs
            and all(isinstance(ref, str) and ref in included_source_refs for ref in point_refs)
            and isinstance(point.get("text"), str) and point["text"].strip()
        ):
            shared_points.append({
                "text": point["text"].strip()[:280],
                "source_refs": list(dict.fromkeys(point_refs)),
            })
    overview = str(summary.get("overview") or "").strip()[:700]
    if not overview:
        return None, "The short overview was not available. The saved care entries are included below."
    return {
        "overview": overview,
        "overview_source_refs": list(dict.fromkeys(overview_refs)),
        "key_points": shared_points[:5],
        "review_required": True,
        "language": "plain_english",
    }, None


def _scope(request: Request, db: Session) -> tuple[str, str]:
    person_id = getattr(request.state, "scoped_person_id", None)
    caregiver_id = getattr(request.state, "scoped_caregiver_id", None)
    if person_id and caregiver_id:
        grant = db.query(CaregiverAccessGrant.id).filter(
            CaregiverAccessGrant.person_id == str(person_id),
            CaregiverAccessGrant.caregiver_id == str(caregiver_id),
            CaregiverAccessGrant.status == "active",
            CaregiverAccessGrant.revoked_at.is_(None),
            CaregiverAccessGrant.access_scope == "full_record",
        ).first()
        if grant is None:
            raise HTTPException(status_code=403, detail="Active full care-record access is required for handoffs")
        require_caregiver_permission(db, str(person_id), str(caregiver_id), "view_lcr")
        return str(person_id), str(caregiver_id)
    scheme, _, token = request.headers.get("authorization", "").partition(" ")
    if scheme.lower() != "bearer" or not token.strip():
        raise HTTPException(status_code=401, detail="A valid SolenOS anonymous session is required")
    import hashlib
    token_hash = hashlib.sha256(token.strip().encode("utf-8")).hexdigest()
    session = (
        db.query(AnonymousSession)
        .filter(
            AnonymousSession.token_hash == token_hash,
            AnonymousSession.revoked_at.is_(None),
            AnonymousSession.expires_at > datetime.now(timezone.utc),
        )
        .first()
    )
    if session is None:
        raise HTTPException(status_code=401, detail="Anonymous session is invalid or expired")
    grant = db.query(CaregiverAccessGrant.id).filter(
        CaregiverAccessGrant.person_id == session.person_id,
        CaregiverAccessGrant.caregiver_id == session.caregiver_id,
        CaregiverAccessGrant.status == "active",
        CaregiverAccessGrant.revoked_at.is_(None),
        CaregiverAccessGrant.access_scope == "full_record",
    ).first()
    if grant is None:
        raise HTTPException(status_code=403, detail="Active full care-record access is required for handoffs")
    require_caregiver_permission(db, str(session.person_id), str(session.caregiver_id), "view_lcr")
    return str(session.person_id), str(session.caregiver_id)


def _recipient_scope(request: Request, db: Session) -> tuple[str, str]:
    """Authenticate a handoff recipient without granting general LCR access.

    The active caregiver membership grant is checked, but its access_scope is
    deliberately not required to be full_record. HandoffRecipient is the
    handoff-specific grant; callers must validate that row and its lifecycle.
    """
    scheme, _, token = request.headers.get("authorization", "").partition(" ")
    if scheme.lower() != "bearer" or not token.strip():
        raise HTTPException(status_code=401, detail="A valid SolenOS session is required")
    token_hash = hashlib.sha256(token.strip().encode("utf-8")).hexdigest()
    session = db.query(AnonymousSession).filter(
        AnonymousSession.token_hash == token_hash,
        AnonymousSession.revoked_at.is_(None),
        AnonymousSession.expires_at > datetime.now(timezone.utc),
    ).first()
    if session is None:
        raise HTTPException(status_code=401, detail="Anonymous session is invalid or expired")
    active_membership = db.query(CaregiverAccessGrant.id).filter(
        CaregiverAccessGrant.person_id == session.person_id,
        CaregiverAccessGrant.caregiver_id == session.caregiver_id,
        CaregiverAccessGrant.status == "active",
        CaregiverAccessGrant.revoked_at.is_(None),
    ).first()
    if active_membership is None:
        raise HTTPException(status_code=403, detail="Active caregiver membership is required for this handoff")
    person_id = str(session.person_id)
    caregiver_id = str(session.caregiver_id)
    state_person_id = getattr(request.state, "scoped_person_id", None)
    state_caregiver_id = getattr(request.state, "scoped_caregiver_id", None)
    if (
        (state_person_id and str(state_person_id) != person_id)
        or (state_caregiver_id and str(state_caregiver_id) != caregiver_id)
    ):
        raise HTTPException(status_code=403, detail="The handoff session scope does not match its authenticated identity")
    bound_person_id = db.info.get("scal_person_id")
    bound_caregiver_id = db.info.get("scal_caregiver_id")
    if (
        (db.info.get("scal_request_bound") or bound_person_id is not None or bound_caregiver_id is not None)
        and (str(bound_person_id or "") != person_id or str(bound_caregiver_id or "") != caregiver_id)
    ):
        raise HTTPException(status_code=403, detail="The handoff session scope does not match the database request identity")
    # Establish transaction-local person/caregiver identity for database
    # isolation and audit triggers without granting the view_lcr permission.
    db.info["scal_person_id"] = person_id
    db.info["scal_caregiver_id"] = caregiver_id
    if db.get_bind().dialect.name == "postgresql":
        db.execute(
            text(
                "SELECT set_config('app.current_person_id', :person_id, true), "
                "set_config('app.current_caregiver_id', :caregiver_id, true)"
            ),
            {"person_id": person_id, "caregiver_id": caregiver_id},
        )
    return person_id, caregiver_id


def _validate_summary_source_record_ids(db: Session, person_id: str, source_ids: list[str]) -> dict[str, list[str]]:
    """Verify source references resolve to persisted records owned by this care record.

    This verifies existence and person scope only; it does not prove that summary
    prose is semantically entailed by those records. Unknown and cross-person IDs
    intentionally share the same error to avoid disclosing another person's data.
    """
    allowed_tables = (
        "evidence", "evidence_uploads", "care_events", "care_facts",
        "care_assertions", "appointments", "appointment_workspace_records",
        "open_loop_records", "information_gaps", "open_questions",
        "care_decisions", "decision_outcomes", "care_timeline_entries",
    )
    if len(source_ids) != len(set(source_ids)):
        raise HTTPException(status_code=422, detail="Summary source record IDs must be unique")
    if not source_ids:
        return {}

    try:
        inspector = inspect(db.get_bind())
        existing_tables = set(inspector.get_table_names())
        metadata = MetaData()
        resolved: dict[str, list[str]] = {source_id: [] for source_id in source_ids}
        requested_ids = set(source_ids)
        for table_name in allowed_tables:
            if table_name not in existing_tables:
                continue
            columns = {column["name"] for column in inspector.get_columns(table_name)}
            if not {"id", "person_id"}.issubset(columns):
                continue
            table = Table(table_name, metadata, autoload_with=db.get_bind())
            rows = db.execute(
                select(table.c.id).where(
                    table.c.id.in_(source_ids),
                    table.c.person_id == person_id,
                )
            ).scalars().all()
            for matched_id in rows:
                source_id = str(matched_id)
                if source_id in requested_ids:
                    resolved[source_id].append(table_name)
        missing = [source_id for source_id, tables in resolved.items() if not tables]
        if missing:
            raise HTTPException(
                status_code=422,
                detail="Every summary source ID must resolve to an existing record in the authenticated care record",
            )
        ambiguous = [source_id for source_id, tables in resolved.items() if len(tables) > 1]
        if ambiguous:
            raise HTTPException(
                status_code=422,
                detail="Every summary source ID must resolve unambiguously to one persisted record in the authenticated care record",
            )
        return resolved
    except HTTPException:
        raise
    except Exception as exc:
        db.rollback()
        raise HTTPException(
            status_code=503,
            detail="Summary source references could not be verified against the care-record database",
        ) from exc



def _stable_handoff_source_value(value):
    """Convert database values into a deterministic, non-lossy JSON shape."""
    import hashlib
    from datetime import date
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, (bytes, bytearray, memoryview)):
        raw = bytes(value)
        return {"binary_sha256": hashlib.sha256(raw).hexdigest(), "binary_size": len(raw)}
    if isinstance(value, dict):
        return {str(key): _stable_handoff_source_value(value[key]) for key in sorted(value)}
    if isinstance(value, (list, tuple)):
        return [_stable_handoff_source_value(item) for item in value]
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    enum_value = getattr(value, "value", None)
    return enum_value if enum_value is not None else str(value)


def _capture_handoff_source_fingerprints(
    db: Session, person_id: str, resolved_sources: dict[str, list[str]], *,
    allow_missing: bool = False,
) -> dict[str, str]:
    """Fingerprint the exact same-record source rows included in a handoff."""
    allowed_tables = {
        "evidence", "evidence_uploads", "care_events", "care_facts",
        "care_assertions", "appointments", "appointment_workspace_records",
        "open_loop_records", "information_gaps", "open_questions",
        "care_decisions", "decision_outcomes", "care_timeline_entries",
    }
    inspector = inspect(db.get_bind())
    metadata = MetaData()
    fingerprints: dict[str, str] = {}
    for source_id, table_names in resolved_sources.items():
        if len(table_names) != 1 or table_names[0] not in allowed_tables:
            raise HTTPException(status_code=422, detail="A handoff source could not be fingerprinted unambiguously")
        table_name = table_names[0]
        if not inspector.has_table(table_name):
            raise HTTPException(status_code=503, detail="A handoff source table is unavailable for freshness checks")
        columns = {column["name"] for column in inspector.get_columns(table_name)}
        if not {"id", "person_id"}.issubset(columns):
            raise HTTPException(status_code=503, detail="A handoff source table is missing required ownership fields")
        table = Table(table_name, metadata, autoload_with=db.get_bind())
        row = db.execute(
            select(table).where(table.c.id == source_id, table.c.person_id == person_id)
        ).mappings().first()
        if row is None:
            if allow_missing:
                fingerprints[source_id] = "__missing__"
                continue
            raise HTTPException(status_code=409, detail="A handoff source changed or is no longer available")
        canonical = json.dumps(
            _stable_handoff_source_value(dict(row)),
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
        fingerprints[source_id] = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    return fingerprints


def _handoff_summary_source_freshness(
    db: Session, person_id: str, snapshot: dict,
) -> dict:
    """Compare a shared immutable summary with the current source records."""
    source_ids = snapshot.get("source_record_ids") or []
    if not source_ids:
        return {
            "status": "not_assessed",
            "checked_at": datetime.now(timezone.utc).isoformat(),
            "changed_source_ids": [],
            "missing_source_ids": [],
        }
    stored = snapshot.get("source_record_fingerprints")
    if not isinstance(stored, dict) or set(stored) != set(source_ids):
        return {
            "status": "unavailable",
            "reason": "This older handoff does not contain a complete source freshness snapshot.",
            "checked_at": datetime.now(timezone.utc).isoformat(),
            "changed_source_ids": [],
            "missing_source_ids": [],
        }
    try:
        current = _capture_handoff_source_fingerprints(
            db, person_id, snapshot.get("source_record_tables") or {}, allow_missing=True,
        )
    except HTTPException as exc:
        return {
            "status": "unavailable",
            "reason": "The current source records could not be checked.",
            "checked_at": datetime.now(timezone.utc).isoformat(),
            "changed_source_ids": [],
            "missing_source_ids": [],
            "detail_status": exc.status_code,
        }
    except Exception:
        return {
            "status": "unavailable",
            "reason": "The current source records could not be checked.",
            "checked_at": datetime.now(timezone.utc).isoformat(),
            "changed_source_ids": [],
            "missing_source_ids": [],
        }
    missing = sorted(source_id for source_id in source_ids if current.get(source_id) == "__missing__")
    changed = sorted(
        source_id for source_id in source_ids
        if source_id in current and source_id not in missing and current[source_id] != stored.get(source_id)
    )
    return {
        "status": "stale" if changed or missing else "current",
        "checked_at": datetime.now(timezone.utc).isoformat(),
        "changed_source_ids": changed,
        "missing_source_ids": missing,
    }


def _has_required_consent(db: Session, person_id: str, caregiver_id: str) -> bool:
    consent = db.query(ConsentRecord).filter(
        ConsentRecord.person_id == person_id,
        ConsentRecord.caregiver_id == caregiver_id,
    ).first()
    return bool(
        consent
        and consent.revoked_at is None
        and consent.medical_disclaimer_acknowledged
        and consent.privacy_model_acknowledged
        and consent.multi_caregiver_acknowledged
        and consent.no_advertising_acknowledged
    )


def _aware(value: datetime | None) -> datetime | None:
    if value is not None and value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value


def _audit(db: Session, request: Request, person_id: str, caregiver_id: str,
           handoff_id: str, action: str, outcome: str, recipient_id: str | None = None,
           reason_code: str | None = None) -> None:
    request_id = request.headers.get("x-request-id") or str(uuid.uuid4())
    now = datetime.now(timezone.utc)
    db.add(HandoffAccessLog(
        id=str(uuid.uuid4()), actor_id=caregiver_id, subject_id=person_id,
        person_id=person_id, caregiver_id=caregiver_id, handoff_id=handoff_id,
        recipient_id=recipient_id, action=action, decision=outcome,
        reason_code=reason_code, occurred_at=now, request_id=request_id,
        policy_version=POLICY_VERSION,
    ))
    db.add(AuditLogEvent(
        id=str(uuid.uuid4()), actor_id=caregiver_id, subject_id=person_id,
        person_id=person_id, caregiver_id=caregiver_id, action=action,
        target_type="handoff", target_id=handoff_id, occurred_at=now,
        outcome=outcome, request_id=request_id, policy_version=POLICY_VERSION,
        record_metadata={"recipient_id": recipient_id, "reason_code": reason_code},
    ))


class HandoffCreate(BaseModel):
    person_id: str
    draft_id: str | None = None
    recipient_caregiver_ids: list[str] = Field(min_length=1, max_length=10)
    scope: list[Literal["lcr_summary", "open_loops", "appointments", "documents"]] = Field(min_length=1)
    expires_at: datetime | None = None

    @field_validator("recipient_caregiver_ids")
    @classmethod
    def unique_recipients(cls, value: list[str]) -> list[str]:
        if len(value) != len(set(value)):
            raise ValueError("recipient caregiver IDs must be unique")
        return value

    @field_validator("scope")
    @classmethod
    def unique_scope(cls, value: list[str]) -> list[str]:
        if len(value) != len(set(value)):
            raise ValueError("scope entries must be unique")
        return value


class HandoffAcknowledge(BaseModel):
    acknowledgement: str = Field(min_length=1, max_length=2000)
    note: str | None = Field(default=None, max_length=5000)

    @field_validator("acknowledgement")
    @classmethod
    def nonblank_acknowledgement(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("acknowledgement cannot be blank")
        return value.strip()


class HandoffSummaryInput(BaseModel):
    sections: dict[str, str] = Field(default_factory=dict)
    source_record_ids: list[str] = Field(default_factory=list, max_length=100)
    caregiver_reviewed: bool
    prepared_at: datetime | None = None

    @field_validator("sections")
    @classmethod
    def valid_summary_sections(cls, value: dict[str, str]) -> dict[str, str]:
        allowed = {"lcr_summary", "open_loops", "appointments", "documents"}
        if not value or len(value) > 4 or not set(value).issubset(allowed):
            raise ValueError("summary sections must use one or more supported care scope names")
        cleaned = {}
        for key, text in value.items():
            if not isinstance(text, str) or not text.strip() or len(text) > 20000:
                raise ValueError("each summary section must contain nonblank text of at most 20000 characters")
            cleaned[key] = text.strip()
        if sum(len(text) for text in cleaned.values()) > 20000:
            raise ValueError("combined summary text exceeds 20000 characters")
        return cleaned

    @field_validator("source_record_ids")
    @classmethod
    def unique_source_ids(cls, value: list[str]) -> list[str]:
        cleaned = [item.strip() for item in value]
        if any(not item for item in cleaned):
            raise ValueError("source record IDs cannot be blank")
        if len(cleaned) != len(set(cleaned)):
            raise ValueError("source record IDs must be unique")
        return cleaned


def _view(db: Session, handoff: HandoffRecord) -> dict:
    recipients = db.query(HandoffRecipient).filter(
        HandoffRecipient.handoff_id == handoff.id
    ).order_by(HandoffRecipient.invited_at.asc()).all()
    return {
        "id": handoff.id,
        "person_id": handoff.person_id,
        "created_by": handoff.created_by,
        "status": handoff.handoff_status,
        "delivery_status": (handoff.record_metadata or {}).get("delivery_status", "not_recorded"),
        "notification_enqueued_at": (handoff.record_metadata or {}).get("notification_enqueued_at"),
        "scope": handoff.scope_snapshot or [],
        "created_at": handoff.created_at,
        "expires_at": handoff.expires_at,
        "revoked_at": handoff.revoked_at,
        "recipients": [
            {"caregiver_id": r.recipient_id, "role": r.recipient_role,
             "status": r.access_status, "invited_at": r.invited_at,
             "accepted_at": r.accepted_at, "revoked_at": r.revoked_at}
            for r in recipients
        ],
    }


@router.post("", status_code=201)
def create_handoff(payload: HandoffCreate, request: Request, db: Session = Depends(get_db)):
    person_id, caregiver_id = _scope(request, db)
    require_caregiver_permission(db, person_id, caregiver_id, "manage_handoffs")
    if payload.person_id != person_id:
        raise HTTPException(status_code=403, detail="This session is not authorised for that care record")
    if not _has_required_consent(db, person_id, caregiver_id):
        now = datetime.now(timezone.utc)
        db.add(AuditLogEvent(
            id=str(uuid.uuid4()), actor_id=caregiver_id, subject_id=person_id,
            person_id=person_id, caregiver_id=caregiver_id, action="handoff.create",
            target_type="handoff_request", target_id=person_id, occurred_at=now,
            outcome="denied",
            request_id=request.headers.get("x-request-id") or str(uuid.uuid4()),
            policy_version=POLICY_VERSION,
            record_metadata={"reason_code": "required_consent_missing"},
        ))
        db.commit()
        raise HTTPException(
            status_code=403,
            detail="Required privacy and multi-caregiver consent must be accepted before creating a handoff",
        )
    if any(scope not in ALLOWED_SCOPE for scope in payload.scope):
        raise HTTPException(status_code=422, detail="Unsupported handoff scope")
    if caregiver_id in payload.recipient_caregiver_ids:
        raise HTTPException(status_code=422, detail="The initiating caregiver cannot be a recipient")
    # The client supplies a stable request ID so a lost HTTP response can be
    # retried without creating duplicate handoffs or recipient notifications.
    request_id = (request.headers.get("x-request-id") or "").strip() or None
    if request_id and len(request_id) > 128:
        raise HTTPException(status_code=422, detail="Handoff request ID must be 128 characters or fewer")

    recipients = db.query(Caregiver).filter(
        Caregiver.person_id == person_id,
        Caregiver.id.in_(payload.recipient_caregiver_ids),
    ).all()
    if {r.id for r in recipients} != set(payload.recipient_caregiver_ids):
        raise HTTPException(status_code=404, detail="One or more recipients are not linked to this care record")

    active_recipient_ids = {
        row[0] for row in db.query(CaregiverAccessGrant.caregiver_id).filter(
            CaregiverAccessGrant.person_id == person_id,
            CaregiverAccessGrant.caregiver_id.in_(payload.recipient_caregiver_ids),
            CaregiverAccessGrant.status == "active",
            CaregiverAccessGrant.revoked_at.is_(None),
        ).all()
    }
    if active_recipient_ids != set(payload.recipient_caregiver_ids):
        raise HTTPException(status_code=403, detail="Every handoff recipient must have active caregiver membership")

    ineligible_recipients = [
        recipient.id for recipient in recipients
        if not _has_required_consent(db, person_id, recipient.id)
    ]
    if ineligible_recipients:
        now = datetime.now(timezone.utc)
        db.add(AuditLogEvent(
            id=str(uuid.uuid4()), actor_id=caregiver_id, subject_id=person_id,
            person_id=person_id, caregiver_id=caregiver_id, action="handoff.create",
            target_type="handoff_request", target_id=person_id, occurred_at=now,
            outcome="denied",
            request_id=request_id or str(uuid.uuid4()),
            policy_version=POLICY_VERSION,
            record_metadata={
                "reason_code": "recipient_consent_missing",
                "recipient_count": len(ineligible_recipients),
            },
        ))
        db.commit()
        raise HTTPException(
            status_code=403,
            detail="Every receiving caregiver must accept the required privacy and safety consent before a handoff can be shared",
        )

    approved_draft = None
    approved_summary = None
    if payload.draft_id:
        from app.api.handoff_drafts import _draft_source_freshness
        approved_draft = db.query(HandoffDraft).filter(
            HandoffDraft.id == payload.draft_id,
            HandoffDraft.person_id == person_id,
            HandoffDraft.caregiver_id == caregiver_id,
        ).with_for_update().first()
        if approved_draft is None:
            raise HTTPException(status_code=404, detail="Approved handoff draft not found")
        if approved_draft.audience == "professional":
            raise HTTPException(
                status_code=409,
                detail=(
                    "Professional-audience drafts cannot be delivered to caregiver recipients. "
                    "A verified professional identity and purpose-limited delivery boundary are required."
                ),
            )
        if has_unresolved_care_dependency_reassessment(
            db,
            person_id=person_id,
            dependent_type="handoff_draft",
            dependent_id=approved_draft.id,
        ):
            raise HTTPException(
                status_code=409,
                detail="This handoff draft was affected by a care correction and has not been reviewed against the updated care record.",
            )
        if approved_draft.review_status != "shared":
            freshness = _draft_source_freshness(db, approved_draft)
            if freshness.get("status") != "current":
                raise HTTPException(status_code=409, detail="The approved draft sources changed or cannot be revalidated; sharing was refused")
        if (
            approved_draft.review_status not in {"approved_for_sharing", "shared"}
            or approved_draft.approved_by_caregiver_id != caregiver_id
            or approved_draft.approval_revision != approved_draft.revision_number
            or approved_draft.generation_status not in {"generated", "source_only_fallback"}
            or approved_draft.validation_status != "exact_quote_reference_validation_passed"
        ):
            raise HTTPException(status_code=409, detail="The handoff draft is not approved in its current revision")
        content_canonical = json.dumps(
            approved_draft.structured_content or {},
            ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str,
        )
        content_hash = hashlib.sha256(content_canonical.encode("utf-8")).hexdigest()
        if content_hash != approved_draft.approval_content_sha256:
            raise HTTPException(status_code=409, detail="The approved draft content changed; caregiver approval is no longer valid")
        approval_parameters = approved_draft.approval_parameters or {}
        requested_expiry = _aware(payload.expires_at).isoformat() if payload.expires_at else None
        expected_parameters = {
            "recipient_caregiver_ids": sorted(payload.recipient_caregiver_ids),
            "scope": sorted(payload.scope),
            "expires_at": requested_expiry,
        }
        generation = (approved_draft.structured_content or {}).get("generation")
        generated_sections = generation.get("sections") if isinstance(generation, dict) else None
        expected_reviewed_source_refs = {
            str(item.get("source_ref")).strip()
            for item in (generated_sections or [])
            if isinstance(item, dict)
            and isinstance(item.get("source_ref"), str)
            and item.get("source_ref").strip()
        }
        reviewed_source_refs = approval_parameters.get("reviewed_source_refs")
        review_was_complete = (
            approval_parameters.get("semantic_review_acknowledged") is True
            and isinstance(reviewed_source_refs, list)
            and len(reviewed_source_refs) == len(set(reviewed_source_refs))
            and set(reviewed_source_refs) == expected_reviewed_source_refs
            and bool(expected_reviewed_source_refs)
        )
        approved_sharing_parameters = {
            key: approval_parameters.get(key)
            for key in expected_parameters
        }
        if not review_was_complete or approved_sharing_parameters != expected_parameters:
            raise HTTPException(status_code=409, detail="Recipients, sharing scope, expiry, or source review differ from the caregiver-approved parameters")
        source_snapshot = approved_draft.source_snapshot or {}
        if (
            isinstance(source_snapshot, dict)
            and source_snapshot.get("retrieval_complete") is not True
            and approval_parameters.get("incomplete_sources_acknowledged") is not True
        ):
            raise HTTPException(status_code=409, detail="The approved draft does not contain the required acknowledgement for incomplete care information")
        content = approved_draft.structured_content or {}
        generation = content.get("generation") if isinstance(content, dict) else None
        generated_sections = generation.get("sections") if isinstance(generation, dict) else None
        source_records = source_snapshot.get("source_records", [])
        source_by_ref = {
            f"{row.get('source_table')}:{row.get('source_id')}": row
            for row in source_records if isinstance(row, dict)
        }
        grouped_sections = {}
        source_ids = set()
        allowed_source_tables = {
            "evidence", "care_events", "care_facts", "care_assertions", "appointments",
            "information_gaps", "open_questions", "care_decisions", "decision_outcomes",
            "care_timeline_entries",
        }
        if not isinstance(generated_sections, list) or not generated_sections:
            raise HTTPException(status_code=409, detail="The approved draft has no validated source-grounded sections")
        included_source_refs = set()
        shared_source_keys = set()
        for item in generated_sections:
            if not isinstance(item, dict):
                raise HTTPException(status_code=409, detail="The approved draft structure is invalid")
            source_ref = item.get("source_ref")
            source = source_by_ref.get(source_ref) if isinstance(source_ref, str) else None
            quote = item.get("text")
            if not source or not isinstance(quote, str) or not quote.strip() or quote not in str(source.get("text") or ""):
                raise HTTPException(status_code=409, detail="A draft source quotation no longer validates")
            source_type = source.get("source_type")
            scope_key = (
                "documents" if str(source_type).startswith("document_") or source_type == "uploaded_document"
                else "appointments" if source_type == "appointment"
                else "open_loops" if source_type in {"care_action", "care_action_outcome", "open_question", "information_gap"}
                else "lcr_summary"
            )
            if scope_key not in payload.scope:
                continue
            included_source_refs.add(source_ref)
            source_key = source.get("source_key")
            if not source_key:
                source_table = str(source.get("source_table") or "")
                if source_type == "daily_care_observation":
                    source_key = "daily_care"
                elif source_type in {"document_extracted_text", "uploaded_document"}:
                    source_key = "documents"
                else:
                    source_key = source_table
            if source_key:
                shared_source_keys.add(str(source_key))
            # The recipient-facing document stays in ordinary language.
            # Detailed dates, source links and review states remain in the
            # separate source_references list below, not inside the prose.
            grouped_sections.setdefault(scope_key, []).append(
                f"{item.get('section', 'Care information')}: {quote}"
            )
            if source.get("source_table") in allowed_source_tables:
                source_ids.add(str(source.get("source_id")))
            for evidence_id in source.get("evidence_ids", []):
                if evidence_id:
                    source_ids.add(str(evidence_id))
        shared_plain_language_summary, plain_language_summary_note = (
            _plain_language_summary_for_shared_scope(
                generation.get("plain_language_summary") if isinstance(generation, dict) else None,
                included_source_refs,
            )
        )
        caregiver_notes = content.get("caregiver_notes", []) if isinstance(content, dict) else []
        for note in caregiver_notes:
            if isinstance(note, dict) and note.get("attribution") == "caregiver_authored_unverified" and isinstance(note.get("text"), str):
                grouped_sections.setdefault("lcr_summary", []).append(
                    "Caregiver-added note (not independently verified): " + note["text"].strip()
                )
        summary_sections = {
            key: "\n\n".join(values)[:20000]
            for key, values in grouped_sections.items()
        }
        if not summary_sections or sum(len(value) for value in summary_sections.values()) > 20000:
            raise HTTPException(status_code=422, detail="The validated handoff summary is empty or exceeds the sharing limit")
        source_record_ids = sorted(source_ids)
        if not source_record_ids:
            raise HTTPException(status_code=422, detail="The approved draft has no server-resolvable source records")
        validated_source_records = (
            _validate_summary_source_record_ids(db, person_id, source_record_ids)
            if approved_draft.review_status != "shared" else {}
        )
        source_statuses = source_snapshot.get("source_statuses", {})
        scope_source_keys = {
            "lcr_summary": set(source_statuses) - {"documents", "appointments", "actions", "care_action_outcomes", "open_questions", "information_gaps", "uncertainty_assessments", "community", "evidence_lineage"},
            "documents": {"documents"},
            "appointments": {"appointments"},
            "open_loops": {"actions", "care_action_outcomes", "open_questions", "information_gaps", "uncertainty_assessments"},
        }
        included_source_keys = set().union(*(scope_source_keys.get(scope_key, set()) for scope_key in payload.scope))
        source_coverage = {key: value for key, value in source_statuses.items() if key in included_source_keys}
        # Completeness must reflect every source adapter covered by the
        # recipient's selected scope, including unavailable sources that have
        # no source record to quote (for example, the missing allergy adapter).
        # Community and other excluded sources are not in included_source_keys.
        source_limitations = [
            item for item in source_snapshot.get("limitations", [])
            if item.get("source") in included_source_keys
        ]
        partial_sources = [
            {
                "source": str(item.get("source")),
                "returned_count": int(item.get("returned_count") or 0),
            }
            for item in source_limitations
            if item.get("status") == "partial"
        ]
        unavailable_scope_sources = [
            key for key, value in source_coverage.items()
            if value.get("status") in {"unavailable", "failed"}
        ]
        retrieval_complete = not partial_sources and not unavailable_scope_sources
        source_references = [{
            "source_ref": item.get("source_ref"),
            "epistemic_status": item.get("epistemic_status"),
            "record_status": item.get("record_status"),
            "event_at": item.get("event_at"),
            "recorded_at": item.get("recorded_at"),
            "stale_warning": bool(item.get("stale_warning")),
            "document_id": source_by_ref[item["source_ref"]].get("details", {}).get("document_id"),
            "original_source_reference": source_by_ref[item["source_ref"]].get("details", {}).get("original_source_reference"),
            "page_references": source_by_ref[item["source_ref"]].get("details", {}).get("page_references"),
        } for item in generated_sections if item.get("source_ref") in included_source_refs]
        source_fingerprints = _capture_handoff_source_fingerprints(
            db, person_id, validated_source_records,
        )
        person_record = db.query(Person).filter(Person.id == person_id).first()
        snapshot = {
            "person_name": person_record.name if person_record is not None else None,
            "purpose": approved_draft.purpose,
            "audience": approved_draft.audience,
            "window": source_snapshot.get("window"),
            "sections": summary_sections,
            "plain_language_summary": shared_plain_language_summary,
            "plain_language_summary_note": plain_language_summary_note,
            "source_coverage": source_coverage,
            "limitations": source_limitations,
            "retrieval_complete": retrieval_complete,
            "partial_sources": partial_sources,
            "source_references": source_references,
            "source_record_ids": source_record_ids,
            "source_record_tables": validated_source_records,
            "source_record_fingerprints": source_fingerprints,
            "source_freshness_captured_at": datetime.now(timezone.utc).isoformat(),
            "prepared_at": approved_draft.created_at.isoformat() if approved_draft.created_at else None,
            "stored_at": datetime.now(timezone.utc).isoformat(),
            "caregiver_reviewed": True,
            "incomplete_sources_acknowledged": approval_parameters.get("incomplete_sources_acknowledged") is True,
            "review_attestation": "server_verified_persisted_draft_approval",
            "draft_id": approved_draft.id,
            "draft_revision": approved_draft.revision_number,
            "draft_content_sha256": content_hash,
            "source_id_validation": "server_verified_person_scope_and_record_existence",
            "semantic_grounding_status": "exact_quote_and_source_reference_verified_not_semantic_entailment",
        }
        canonical_summary = json.dumps(snapshot, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        snapshot["content_sha256"] = hashlib.sha256(canonical_summary.encode("utf-8")).hexdigest()
        approved_summary = snapshot

    canonical_request = {
        "person_id": person_id,
        "created_by": caregiver_id,
        "recipient_caregiver_ids": sorted(payload.recipient_caregiver_ids),
        "scope": sorted(payload.scope),
        "expires_at": _aware(payload.expires_at).isoformat() if payload.expires_at else None,
        "draft_id": payload.draft_id,
    }
    request_fingerprint = hashlib.sha256(
        json.dumps(canonical_request, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()

    if request_id:
        # Serialize retries with the same key on PostgreSQL before looking up
        # the original create. SQLite tests exercise the same sequential contract.
        if db.get_bind().dialect.name == "postgresql":
            lock_key = int.from_bytes(
                hashlib.sha256(f"handoff:{person_id}:{caregiver_id}:{request_id}".encode("utf-8")).digest()[:8],
                byteorder="big",
                signed=True,
            )
            db.execute(text("SELECT pg_advisory_xact_lock(:lock_key)"), {"lock_key": lock_key})
        existing = db.query(HandoffRecord).filter(
            HandoffRecord.person_id == person_id,
            HandoffRecord.created_by == caregiver_id,
            HandoffRecord.request_id == request_id,
        ).first()
        if existing is not None:
            existing_fingerprint = (existing.record_metadata or {}).get("request_fingerprint")
            if existing_fingerprint != request_fingerprint:
                raise HTTPException(status_code=409, detail="This handoff request ID was already used for a different request")
            return _view(db, existing)

    if approved_draft is not None and approved_draft.review_status != "approved_for_sharing":
        raise HTTPException(status_code=409, detail="This approved draft has already been shared")

    now = datetime.now(timezone.utc)
    expires_at = _aware(payload.expires_at) if payload.expires_at else now + timedelta(days=7)
    if expires_at <= now or expires_at > now + timedelta(days=30):
        raise HTTPException(status_code=422, detail="Handoff expiry must be within the next 30 days")
    handoff = HandoffRecord(
        id=str(uuid.uuid4()), actor_id=caregiver_id, subject_id=person_id,
        person_id=person_id, caregiver_id=caregiver_id, created_by=caregiver_id,
        handoff_status="pending", scope_snapshot=list(payload.scope), created_at=now,
        expires_at=expires_at, request_id=request_id, policy_version=POLICY_VERSION,
        record_metadata={
            "scope_version": 1,
            "request_fingerprint": request_fingerprint,
            "draft_id": approved_draft.id if approved_draft is not None else None,
            "draft_revision": approved_draft.revision_number if approved_draft is not None else None,
            "delivery_status": "in_app_notification_enqueued",
            "notification_enqueued_at": now.isoformat(),
        },
    )
    handoff_action_payload = {
        "handoff_id": handoff.id,
        "draft_id": approved_draft.id if approved_draft is not None else None,
        "draft_revision": approved_draft.revision_number if approved_draft is not None else None,
        "summary_content_sha256": (
            approved_summary.get("content_sha256")
            if isinstance(approved_summary, dict) else None
        ),
        "draft_approval_content_sha256": (
            approved_draft.approval_content_sha256
            if approved_draft is not None else None
        ),
        "recipient_caregiver_ids": sorted(str(item) for item in payload.recipient_caregiver_ids),
        "scope": sorted(str(item) for item in payload.scope),
        "expires_at": expires_at.isoformat() if expires_at else None,
        "request_fingerprint": request_fingerprint,
    }
    handoff_action_key = "handoff-send:" + (request_id or str(handoff.id))
    handoff_action_source = "Caregiver explicitly approved sending this handoff to the selected recipients."
    # Persist the exact send authorization before creating the handoff,
    # recipient grants or notifications.
    record_caregiver_authored_operation(
        db, person_id=person_id, caregiver_id=caregiver_id,
        channel="handoffs", intent="send_care_handoff",
        operation="handoff.send", source_text=handoff_action_source,
        payload=handoff_action_payload, idempotency_key=handoff_action_key,
        context_status="retrieved_partial", execute_now=False,
    )
    db.add(handoff)
    db.flush()
    if approved_summary is not None:
        handoff.summary_snapshot = approved_summary
        handoff.summary_id = str(uuid.uuid4())
        approved_draft.review_status = "shared"
        db.add(approved_draft)
        _audit(db, request, person_id, caregiver_id, handoff.id, "handoff.summary.attach", "allowed")
        db.add(AuditLogEvent(
            id=str(uuid.uuid4()), actor_id=caregiver_id, subject_id=person_id,
            person_id=person_id, caregiver_id=caregiver_id, action="handoff_draft.shared",
            target_type="handoff_draft", target_id=approved_draft.id,
            occurred_at=now, outcome="success", request_id=request_id or str(uuid.uuid4()),
            policy_version=POLICY_VERSION,
            record_metadata={"revision_number": approved_draft.revision_number, "handoff_id": handoff.id, "recipient_count": len(recipients)},
        ))
    for recipient in recipients:
        db.add(HandoffRecipient(
            id=str(uuid.uuid4()), actor_id=caregiver_id, subject_id=person_id,
            person_id=person_id, caregiver_id=caregiver_id, handoff_id=handoff.id,
            recipient_id=recipient.id, recipient_role=recipient.relationship,
            access_status="pending", invited_at=now, policy_version=POLICY_VERSION,
        ))
        # In-app only: notify the linked recipient without including care details
        # or the shared summary itself in the notification body.
        db.add(CareNotification(
            id=str(uuid.uuid4()), person_id=person_id, caregiver_id=recipient.id,
            title="New care handoff",
            body="A caregiver has shared a care summary with you. Open Care handoffs to review it.",
            category="handoff", priority="normal", source_event_id=handoff.id,
            created_at=now,
        ))
    _audit(db, request, person_id, caregiver_id, handoff.id, "handoff.created", "allowed")
    governed_send = record_caregiver_authored_operation(
        db, person_id=person_id, caregiver_id=caregiver_id,
        channel="handoffs", intent="send_care_handoff",
        operation="handoff.send", source_text=handoff_action_source,
        payload=handoff_action_payload, idempotency_key=handoff_action_key,
        result={"handoff_id": handoff.id},
        context_status="retrieved_partial", execute_now=True,
    )
    if not governed_send.get("execution") or governed_send["execution"].status != "verified":
        raise HTTPException(status_code=503, detail="CUAF could not verify that the approved handoff was persisted for the selected recipients.")
    db.commit()
    db.refresh(handoff)
    return _view(db, handoff)


@router.get("/directory/recipients")
def list_handoff_recipients(request: Request, db: Session = Depends(get_db)):
    person_id, caregiver_id = _scope(request, db)
    require_caregiver_permission(db, person_id, caregiver_id, "manage_handoffs")
    if not _has_required_consent(db, person_id, caregiver_id):
        db.add(AuditLogEvent(
            id=str(uuid.uuid4()), actor_id=caregiver_id, subject_id=person_id,
            person_id=person_id, caregiver_id=caregiver_id,
            action="handoff.recipients.list", target_type="handoff_directory",
            target_id=person_id, occurred_at=datetime.now(timezone.utc),
            outcome="denied", request_id=request.headers.get("x-request-id") or str(uuid.uuid4()),
            policy_version=POLICY_VERSION,
            record_metadata={"reason_code": "required_consent_missing"},
        ))
        db.commit()
        raise HTTPException(status_code=403, detail="Required consent is missing or revoked")
    caregivers = db.query(Caregiver).filter(
        Caregiver.person_id == person_id,
        Caregiver.id != caregiver_id,
    ).order_by(Caregiver.name.asc(), Caregiver.id.asc()).all()
    items = [
        {
            "caregiver_id": row.id,
            "name": row.name,
            "relationship": row.relationship,
            "can_receive_handoff": _has_required_consent(db, person_id, row.id),
        }
        for row in caregivers
    ]
    db.add(AuditLogEvent(
        id=str(uuid.uuid4()), actor_id=caregiver_id, subject_id=person_id,
        person_id=person_id, caregiver_id=caregiver_id,
        action="handoff.recipients.list", target_type="handoff_directory",
        target_id=person_id, occurred_at=datetime.now(timezone.utc),
        outcome="allowed", request_id=request.headers.get("x-request-id") or str(uuid.uuid4()),
        policy_version=POLICY_VERSION, record_metadata={"result_count": len(items)},
    ))
    db.commit()
    return {"items": items, "count": len(items)}


@router.get("/inbox")
def list_handoff_inbox(request: Request, db: Session = Depends(get_db)):
    # The inbox exposes only handoff-specific invitations, not the LCR.
    person_id, caregiver_id = _recipient_scope(request, db)
    if not _has_required_consent(db, person_id, caregiver_id):
        db.add(AuditLogEvent(
            id=str(uuid.uuid4()), actor_id=caregiver_id, subject_id=person_id,
            person_id=person_id, caregiver_id=caregiver_id,
            action="handoff.inbox.list", target_type="handoff_inbox",
            target_id=caregiver_id, occurred_at=datetime.now(timezone.utc),
            outcome="denied", request_id=request.headers.get("x-request-id") or str(uuid.uuid4()),
            policy_version=POLICY_VERSION,
            record_metadata={"reason_code": "required_consent_missing"},
        ))
        db.commit()
        raise HTTPException(status_code=403, detail="Required consent is missing or revoked")

    now = datetime.now(timezone.utc)
    rows = db.query(HandoffRecord, HandoffRecipient, Caregiver).join(
        HandoffRecipient, HandoffRecipient.handoff_id == HandoffRecord.id
    ).join(
        Caregiver, Caregiver.id == HandoffRecord.created_by
    ).filter(
        HandoffRecord.person_id == person_id,
        HandoffRecipient.recipient_id == caregiver_id,
        HandoffRecipient.access_status.in_(["pending", "accepted"]),
        HandoffRecipient.revoked_at.is_(None),
        HandoffRecord.handoff_status != "revoked",
    ).order_by(HandoffRecord.created_at.desc(), HandoffRecord.id.desc()).all()

    handoff_ids = [handoff.id for handoff, _, _ in rows]
    acknowledged_ids = set()
    if handoff_ids:
        acknowledged_ids = {
            row[0] for row in db.query(HandoffAcknowledgement.handoff_id).filter(
                HandoffAcknowledgement.handoff_id.in_(handoff_ids),
                HandoffAcknowledgement.recipient_id == caregiver_id,
            ).distinct().all()
        }
    items = []
    for handoff, recipient, creator in rows:
        if _aware(handoff.expires_at) and _aware(handoff.expires_at) <= now:
            continue
        if not _has_required_consent(db, person_id, handoff.created_by):
            continue
        source_freshness = (
            _handoff_summary_source_freshness(
                db, person_id, handoff.summary_snapshot,
            )
            if isinstance(handoff.summary_snapshot, dict)
            else {"status": "not_assessed", "changed_source_ids": [], "missing_source_ids": []}
        )
        items.append({
            "id": handoff.id,
            "from_caregiver_id": creator.id,
            "from_caregiver_name": creator.name,
            "from_caregiver_relationship": creator.relationship,
            "scope": handoff.scope_snapshot or [],
            "status": recipient.access_status,
            "created_at": handoff.created_at.isoformat() if handoff.created_at else None,
            "expires_at": handoff.expires_at.isoformat() if handoff.expires_at else None,
            "has_summary": handoff.summary_snapshot is not None,
            "source_freshness": source_freshness["status"],
            "requires_review": source_freshness["status"] != "current",
            "acknowledged": handoff.id in acknowledged_ids,
        })
    db.add(AuditLogEvent(
        id=str(uuid.uuid4()), actor_id=caregiver_id, subject_id=person_id,
        person_id=person_id, caregiver_id=caregiver_id,
        action="handoff.inbox.list", target_type="handoff_inbox",
        target_id=caregiver_id, occurred_at=datetime.now(timezone.utc),
        outcome="allowed", request_id=request.headers.get("x-request-id") or str(uuid.uuid4()),
        policy_version=POLICY_VERSION, record_metadata={"result_count": len(items)},
    ))
    db.commit()
    return {"items": items, "count": len(items)}


@router.get("/outbox")
def list_handoff_outbox(request: Request, db: Session = Depends(get_db)):
    person_id, caregiver_id = _scope(request, db)
    require_caregiver_permission(db, person_id, caregiver_id, "manage_handoffs")
    # Owners must retain a narrow management path after consent is revoked so
    # they can locate and revoke existing shares. The outbox never returns summary
    # contents, and recipient access remains blocked by the read endpoints.
    owner_consent_active = _has_required_consent(db, person_id, caregiver_id)
    now = datetime.now(timezone.utc)
    rows = db.query(HandoffRecord).filter(
        HandoffRecord.person_id == person_id,
        HandoffRecord.created_by == caregiver_id,
    ).order_by(HandoffRecord.created_at.desc(), HandoffRecord.id.desc()).all()
    items = []
    for handoff in rows:
        item = _view(db, handoff)
        recipient_rows = db.query(HandoffRecipient, Caregiver).join(
            Caregiver, Caregiver.id == HandoffRecipient.recipient_id
        ).filter(
            HandoffRecipient.handoff_id == handoff.id,
            Caregiver.person_id == person_id,
        ).order_by(HandoffRecipient.invited_at.asc()).all()
        acknowledgement_rows = db.query(
            HandoffAcknowledgement.recipient_id,
            HandoffAcknowledgement.acknowledged_at,
        ).filter(
            HandoffAcknowledgement.handoff_id == handoff.id,
        ).all()
        acknowledgements_by_recipient = {
            recipient_id: acknowledged_at
            for recipient_id, acknowledged_at in acknowledgement_rows
        }
        open_rows = db.query(
            HandoffAccessLog.recipient_id,
            HandoffAccessLog.occurred_at,
        ).filter(
            HandoffAccessLog.handoff_id == handoff.id,
            HandoffAccessLog.recipient_id.is_not(None),
            HandoffAccessLog.action.in_(["handoff.open", "handoff.read", "handoff.summary.read"]),
            HandoffAccessLog.decision == "allowed",
        ).order_by(HandoffAccessLog.occurred_at.asc()).all()
        opens_by_recipient: dict[str, list[datetime]] = {}
        for recipient_id, opened_at in open_rows:
            opens_by_recipient.setdefault(str(recipient_id), []).append(opened_at)
        item["recipients"] = [
            {
                "caregiver_id": recipient.recipient_id,
                "name": caregiver.name,
                "role": recipient.recipient_role,
                "status": recipient.access_status,
                "invited_at": recipient.invited_at,
                "accepted_at": recipient.accepted_at,
                "acknowledged": recipient.recipient_id in acknowledgements_by_recipient,
                "acknowledged_at": acknowledgements_by_recipient.get(recipient.recipient_id),
                "opened_at": (
                    opens_by_recipient[recipient.recipient_id][0]
                    if opens_by_recipient.get(recipient.recipient_id) else None
                ),
                "last_opened_at": (
                    opens_by_recipient[recipient.recipient_id][-1]
                    if opens_by_recipient.get(recipient.recipient_id) else None
                ),
                "open_count": len(opens_by_recipient.get(recipient.recipient_id, [])),
                "revoked_at": recipient.revoked_at,
            }
            for recipient, caregiver in recipient_rows
        ]
        item["has_summary"] = handoff.summary_snapshot is not None
        item["source_freshness"] = (
            _handoff_summary_source_freshness(db, person_id, handoff.summary_snapshot)["status"]
            if isinstance(handoff.summary_snapshot, dict)
            else "not_assessed"
        )
        item["requires_review"] = item["source_freshness"] != "current"
        item["is_expired"] = bool(
            _aware(handoff.expires_at) and _aware(handoff.expires_at) <= now
        )
        items.append(item)

    db.add(AuditLogEvent(
        id=str(uuid.uuid4()), actor_id=caregiver_id, subject_id=person_id,
        person_id=person_id, caregiver_id=caregiver_id,
        action="handoff.outbox.list", target_type="handoff_outbox",
        target_id=caregiver_id, occurred_at=now, outcome="allowed",
        request_id=request.headers.get("x-request-id") or str(uuid.uuid4()),
        policy_version=POLICY_VERSION, record_metadata={"result_count": len(items), "owner_consent_active": owner_consent_active},
    ))
    db.commit()
    return {"items": items, "count": len(items)}


@router.get("/{handoff_id}")
def get_handoff(handoff_id: str, request: Request, db: Session = Depends(get_db)):
    person_id, caregiver_id = _recipient_scope(request, db)
    handoff = db.query(HandoffRecord).filter(
        HandoffRecord.id == handoff_id, HandoffRecord.person_id == person_id
    ).with_for_update().first()
    if handoff is None:
        raise HTTPException(status_code=404, detail="Handoff not found")
    is_owner = handoff.created_by == caregiver_id
    if is_owner:
        require_caregiver_permission(db, person_id, caregiver_id, "manage_handoffs")
    recipient = db.query(HandoffRecipient).filter(
        HandoffRecipient.handoff_id == handoff.id,
        HandoffRecipient.recipient_id == caregiver_id,
        HandoffRecipient.access_status == "accepted",
        HandoffRecipient.revoked_at.is_(None),
    ).first()
    if not is_owner and (
        recipient is None or not _has_required_consent(db, person_id, caregiver_id) or not _has_required_consent(db, person_id, handoff.created_by)
    ):
        _audit(db, request, person_id, caregiver_id, handoff.id, "handoff.read", "denied", reason_code="not_authorized_or_consent_revoked")
        db.commit()
        raise HTTPException(status_code=404, detail="Handoff not found")
    if not is_owner and (
        handoff.handoff_status == "revoked"
        or (_aware(handoff.expires_at) and _aware(handoff.expires_at) <= datetime.now(timezone.utc))
    ):
        _audit(db, request, person_id, caregiver_id, handoff.id, "handoff.read", "denied", reason_code="expired_or_revoked")
        db.commit()
        raise HTTPException(status_code=404, detail="Handoff not found")
    if is_owner:
        access_action = "handoff.read"
    else:
        prior_open = db.query(HandoffAccessLog.id).filter(
            HandoffAccessLog.handoff_id == handoff.id,
            HandoffAccessLog.recipient_id == caregiver_id,
            HandoffAccessLog.action.in_(["handoff.open", "handoff.read", "handoff.summary.read"]),
            HandoffAccessLog.decision == "allowed",
        ).first()
        access_action = "handoff.read" if prior_open else "handoff.open"
    _audit(
        db, request, person_id, caregiver_id, handoff.id,
        access_action, "allowed",
        recipient_id=caregiver_id if not is_owner else None,
    )
    db.commit()
    return _view(db, handoff)


@router.put("/{handoff_id}/summary")
def attach_handoff_summary(
    handoff_id: str, payload: HandoffSummaryInput,
    request: Request, db: Session = Depends(get_db),
):
    person_id, caregiver_id = _scope(request, db)
    require_caregiver_permission(db, person_id, caregiver_id, "share_summaries")
    handoff = db.query(HandoffRecord).filter(
        HandoffRecord.id == handoff_id, HandoffRecord.person_id == person_id
    ).first()
    if handoff is None or handoff.created_by != caregiver_id:
        if handoff is not None:
            _audit(db, request, person_id, caregiver_id, handoff.id, "handoff.summary.attach", "denied", reason_code="not_owner")
            db.commit()
        raise HTTPException(status_code=404, detail="Handoff not found")
    now = datetime.now(timezone.utc)
    if not _has_required_consent(db, person_id, caregiver_id):
        _audit(db, request, person_id, caregiver_id, handoff.id, "handoff.summary.attach", "denied", reason_code="required_consent_missing")
        db.commit()
        raise HTTPException(status_code=403, detail="Required consent is missing or revoked")
    if (
        handoff.handoff_status == "revoked"
        or (_aware(handoff.expires_at) and _aware(handoff.expires_at) <= now)
    ):
        _audit(db, request, person_id, caregiver_id, handoff.id, "handoff.summary.attach", "denied", reason_code="expired_or_revoked")
        db.commit()
        raise HTTPException(status_code=409, detail="This handoff has expired or been revoked")
    allowed_scopes = set(handoff.scope_snapshot or [])
    if not payload.sections or not set(payload.sections).issubset(allowed_scopes):
        _audit(db, request, person_id, caregiver_id, handoff.id, "handoff.summary.attach", "denied", reason_code="summary_outside_scope")
        db.commit()
        raise HTTPException(status_code=403, detail="Summary sections must be within the handoff's approved scope")
    if not payload.caregiver_reviewed:
        raise HTTPException(status_code=422, detail="The caregiver must review the summary before attaching it")
    linked_draft_id = (handoff.record_metadata or {}).get("draft_id")
    if linked_draft_id and has_unresolved_care_dependency_reassessment(
        db,
        person_id=person_id,
        dependent_type="handoff_draft",
        dependent_id=str(linked_draft_id),
    ):
        raise HTTPException(status_code=409, detail="This handoff draft was affected by a care correction and requires a current caregiver review before a summary can be attached.")
    if handoff.summary_snapshot is not None:
        raise HTTPException(status_code=409, detail="A summary snapshot is already attached; create a new handoff to replace it")

    validated_source_records = _validate_summary_source_record_ids(
        db, person_id, payload.source_record_ids
    )
    source_fingerprints = _capture_handoff_source_fingerprints(
        db, person_id, validated_source_records,
    )
    snapshot = {
        "sections": payload.sections,
        "source_record_ids": payload.source_record_ids,
        "source_record_tables": validated_source_records,
        "source_record_fingerprints": source_fingerprints,
        "source_freshness_captured_at": now.isoformat(),
        "prepared_at": payload.prepared_at.isoformat() if payload.prepared_at else None,
        "stored_at": now.isoformat(),
        "caregiver_reviewed": True,
        "review_attestation": "client_declared_not_server_verified",
        "source_id_validation": (
            "server_verified_person_scope_and_record_existence"
            if payload.source_record_ids else "not_supplied"
        ),
        "semantic_grounding_status": "not_automatically_verified",
    }
    canonical = json.dumps(snapshot, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    snapshot["content_sha256"] = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    handoff.summary_snapshot = snapshot
    handoff.summary_id = str(uuid.uuid4())
    _audit(db, request, person_id, caregiver_id, handoff.id, "handoff.summary.attach", "allowed")
    db.commit()
    return {
        "handoff_id": handoff.id,
        "summary_id": handoff.summary_id,
        "content_sha256": snapshot["content_sha256"],
        "review_attestation": snapshot["review_attestation"],
    }


@router.get("/{handoff_id}/summary")
def read_handoff_summary(handoff_id: str, request: Request, db: Session = Depends(get_db)):
    person_id, caregiver_id = _recipient_scope(request, db)
    handoff = db.query(HandoffRecord).filter(
        HandoffRecord.id == handoff_id, HandoffRecord.person_id == person_id
    ).with_for_update().first()
    if handoff is None:
        raise HTTPException(status_code=404, detail="Handoff not found")
    is_owner = handoff.created_by == caregiver_id
    if is_owner:
        require_caregiver_permission(db, person_id, caregiver_id, "view_lcr")
    if not is_owner:
        # Pending recipients may review the caregiver-reviewed summary before
        # accepting the handoff; they still cannot read handoff metadata until accepted.
        recipient = db.query(HandoffRecipient).filter(
            HandoffRecipient.handoff_id == handoff.id,
            HandoffRecipient.recipient_id == caregiver_id,
            HandoffRecipient.access_status.in_(["pending", "accepted"]),
            HandoffRecipient.revoked_at.is_(None),
        ).first()
        if (
            recipient is None
            or not _has_required_consent(db, person_id, caregiver_id)
            or not _has_required_consent(db, person_id, handoff.created_by)
            or handoff.handoff_status == "revoked"
            or (_aware(handoff.expires_at) and _aware(handoff.expires_at) <= datetime.now(timezone.utc))
        ):
            _audit(db, request, person_id, caregiver_id, handoff.id, "handoff.summary.read", "denied", reason_code="not_authorized_or_consent_revoked")
            db.commit()
            raise HTTPException(status_code=404, detail="Handoff summary not found")
    if not handoff.summary_snapshot:
        _audit(db, request, person_id, caregiver_id, handoff.id, "handoff.summary.read", "denied", reason_code="summary_missing")
        db.commit()
        raise HTTPException(status_code=404, detail="Handoff summary not found")

    snapshot = dict(handoff.summary_snapshot)
    expected_hash = snapshot.pop("content_sha256", None)
    canonical = json.dumps(snapshot, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    actual_hash = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    if not expected_hash or expected_hash != actual_hash:
        _audit(db, request, person_id, caregiver_id, handoff.id, "handoff.summary.read", "denied", reason_code="summary_integrity_failure")
        db.commit()
        raise HTTPException(status_code=409, detail="Handoff summary integrity check failed")
    snapshot["content_sha256"] = expected_hash
    linked_draft_id = snapshot.get("draft_id") or (handoff.record_metadata or {}).get("draft_id")
    if linked_draft_id and has_unresolved_care_dependency_reassessment(
        db,
        person_id=person_id,
        dependent_type="handoff_draft",
        dependent_id=str(linked_draft_id),
    ):
        _audit(db, request, person_id, caregiver_id, handoff.id, "handoff.summary.read", "denied", reason_code="corrected_dependency_requires_review")
        db.commit()
        raise HTTPException(status_code=409, detail="This handoff was affected by a care correction and is unavailable until a current caregiver review is recorded.")
    source_freshness = _handoff_summary_source_freshness(db, person_id, snapshot)
    if source_freshness.get("status") != "current":
        _audit(
            db, request, person_id, caregiver_id, handoff.id,
            "handoff.summary.read", "denied",
            reason_code="source_snapshot_not_current",
        )
        db.commit()
        raise HTTPException(
            status_code=409,
            detail="This handoff summary is stale or its sources cannot be revalidated. A current caregiver-reviewed summary is required.",
        )
    if not is_owner:
        prior_open = db.query(HandoffAccessLog.id).filter(
            HandoffAccessLog.handoff_id == handoff.id,
            HandoffAccessLog.recipient_id == caregiver_id,
            HandoffAccessLog.action.in_(["handoff.open", "handoff.read", "handoff.summary.read"]),
            HandoffAccessLog.decision == "allowed",
        ).first()
        _audit(
            db, request, person_id, caregiver_id, handoff.id,
            "handoff.read" if prior_open else "handoff.open",
            "allowed", recipient_id=caregiver_id,
        )
    else:
        _audit(
            db, request, person_id, caregiver_id, handoff.id,
            "handoff.summary.read", "allowed",
        )
    db.commit()
    return {
        "handoff_id": handoff.id,
        "summary_id": handoff.summary_id,
        "summary": snapshot,
        "source_freshness": source_freshness,
    }


@router.post("/{handoff_id}/accept")
def accept_handoff(handoff_id: str, request: Request, db: Session = Depends(get_db)):
    # Accepting is a recipient action, authorised by the invitation itself.
    person_id, caregiver_id = _recipient_scope(request, db)
    handoff = db.query(HandoffRecord).filter(
        HandoffRecord.id == handoff_id, HandoffRecord.person_id == person_id
    ).with_for_update().first()
    if handoff is None:
        raise HTTPException(status_code=404, detail="Handoff not found")
    now = datetime.now(timezone.utc)
    linked_draft_id = (handoff.record_metadata or {}).get("draft_id")
    if linked_draft_id and has_unresolved_care_dependency_reassessment(
        db,
        person_id=person_id,
        dependent_type="handoff_draft",
        dependent_id=str(linked_draft_id),
    ):
        _audit(db, request, person_id, caregiver_id, handoff.id, "handoff.accept", "denied", reason_code="corrected_dependency_requires_review")
        db.commit()
        raise HTTPException(status_code=409, detail="This handoff was affected by a care correction and cannot be accepted until a current caregiver review is recorded.")
    if handoff.handoff_status == "revoked" or (_aware(handoff.expires_at) and _aware(handoff.expires_at) <= now):
        _audit(db, request, person_id, caregiver_id, handoff.id, "handoff.accept", "denied", reason_code="expired_or_revoked")
        db.commit()
        raise HTTPException(status_code=410, detail="Handoff has expired or been revoked")
    recipient = db.query(HandoffRecipient).filter(
        HandoffRecipient.handoff_id == handoff.id,
        HandoffRecipient.recipient_id == caregiver_id,
    ).first()
    if recipient is None or recipient.revoked_at is not None or not _has_required_consent(db, person_id, caregiver_id) or not _has_required_consent(db, person_id, handoff.created_by):
        _audit(db, request, person_id, caregiver_id, handoff.id, "handoff.accept", "denied", reason_code="not_a_recipient")
        db.commit()
        raise HTTPException(status_code=404, detail="Handoff not found")
    if handoff.summary_snapshot is None:
        _audit(db, request, person_id, caregiver_id, handoff.id, "handoff.accept", "denied", reason_code="summary_missing")
        db.commit()
        raise HTTPException(status_code=409, detail="A caregiver-reviewed summary must be attached before accepting this handoff")
    snapshot_for_verification = dict(handoff.summary_snapshot) if isinstance(handoff.summary_snapshot, dict) else {}
    expected_summary_hash = snapshot_for_verification.pop("content_sha256", None)
    canonical_summary = json.dumps(
        snapshot_for_verification, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
    )
    actual_summary_hash = hashlib.sha256(canonical_summary.encode("utf-8")).hexdigest()
    if not expected_summary_hash or actual_summary_hash != expected_summary_hash:
        _audit(db, request, person_id, caregiver_id, handoff.id, "handoff.accept", "denied", reason_code="summary_integrity_failed")
        db.commit()
        raise HTTPException(status_code=409, detail="This handoff summary could not be verified. Ask the sending caregiver to review and share it again.")
    source_freshness = _handoff_summary_source_freshness(
        db, person_id, handoff.summary_snapshot if isinstance(handoff.summary_snapshot, dict) else {},
    )
    if source_freshness["status"] != "current":
        _audit(
            db, request, person_id, caregiver_id, handoff.id, "handoff.accept", "denied",
            reason_code=(
                "source_snapshot_stale" if source_freshness["status"] == "stale"
                else "source_freshness_unavailable" if source_freshness["status"] == "unavailable"
                else "source_freshness_not_verified"
            ),
        )
        db.commit()
        raise HTTPException(
            status_code=409,
            detail="The care information in this handoff has changed or cannot be checked. Ask the sending caregiver to review and share an updated handoff.",
        )
    if recipient.access_status != "accepted":
        recipient.access_status = "accepted"
        recipient.accepted_at = now
    handoff.handoff_status = "accepted"
    _audit(db, request, person_id, caregiver_id, handoff.id, "handoff.accept", "allowed", recipient_id=caregiver_id)
    db.commit()
    db.refresh(handoff)
    return _view(db, handoff)


@router.post("/{handoff_id}/acknowledge")
def acknowledge_handoff(handoff_id: str, payload: HandoffAcknowledge, request: Request, db: Session = Depends(get_db)):
    person_id, caregiver_id = _recipient_scope(request, db)
    # _recipient_scope validates the session and active membership only.
    # The accepted HandoffRecipient row is the recipient's specific grant;
    # acknowledgement does not require or imply general LCR access.
    handoff = db.query(HandoffRecord).filter(
        HandoffRecord.id == handoff_id, HandoffRecord.person_id == person_id
    ).with_for_update().first()
    if handoff is None:
        raise HTTPException(status_code=404, detail="Handoff not found")
    now = datetime.now(timezone.utc)
    recipient = db.query(HandoffRecipient).filter(
        HandoffRecipient.handoff_id == handoff.id,
        HandoffRecipient.recipient_id == caregiver_id,
        HandoffRecipient.access_status == "accepted",
        HandoffRecipient.revoked_at.is_(None),
    ).with_for_update().first()
    if recipient is None or not _has_required_consent(db, person_id, caregiver_id) or not _has_required_consent(db, person_id, handoff.created_by) or handoff.handoff_status == "revoked" or (_aware(handoff.expires_at) and _aware(handoff.expires_at) <= now):
        _audit(db, request, person_id, caregiver_id, handoff.id, "handoff.acknowledge", "denied", reason_code="not_authorized_or_expired")
        db.commit()
        raise HTTPException(status_code=404, detail="Handoff not found")
    existing_acknowledgement = db.query(HandoffAcknowledgement).filter(
        HandoffAcknowledgement.handoff_id == handoff.id,
        HandoffAcknowledgement.recipient_id == caregiver_id,
    ).order_by(HandoffAcknowledgement.acknowledged_at.asc()).first()
    if existing_acknowledgement is not None:
        _audit(
            db, request, person_id, caregiver_id, handoff.id,
            "handoff.acknowledge", "allowed", recipient_id=caregiver_id,
            reason_code="already_acknowledged",
        )
        db.commit()
        return {
            "handoff_id": handoff.id,
            "acknowledged": True,
            "acknowledged_at": existing_acknowledgement.acknowledged_at,
            "already_acknowledged": True,
        }
    acknowledgement = HandoffAcknowledgement(
        id=str(uuid.uuid4()), actor_id=caregiver_id, subject_id=person_id,
        person_id=person_id, caregiver_id=caregiver_id, handoff_id=handoff.id,
        recipient_id=caregiver_id, acknowledged_at=now,
        acknowledgement=payload.acknowledgement,
        note=payload.note.strip() if payload.note and payload.note.strip() else None,
        policy_version=POLICY_VERSION,
    )
    db.add(acknowledgement)
    _audit(db, request, person_id, caregiver_id, handoff.id, "handoff.acknowledge", "allowed", recipient_id=caregiver_id)
    db.commit()
    return {
        "handoff_id": handoff.id,
        "acknowledged": True,
        "acknowledged_at": now,
        "already_acknowledged": False,
    }


@router.post("/{handoff_id}/revoke")
def revoke_handoff(handoff_id: str, request: Request, db: Session = Depends(get_db)):
    person_id, caregiver_id = _scope(request, db)
    require_caregiver_permission(db, person_id, caregiver_id, "manage_handoffs")
    handoff = db.query(HandoffRecord).filter(
        HandoffRecord.id == handoff_id, HandoffRecord.person_id == person_id
    ).with_for_update().first()
    if handoff is None:
        raise HTTPException(status_code=404, detail="Handoff not found")
    if handoff.created_by != caregiver_id:
        _audit(db, request, person_id, caregiver_id, handoff.id, "handoff.revoke", "denied", reason_code="not_owner")
        db.commit()
        raise HTTPException(status_code=404, detail="Handoff not found")
    now = datetime.now(timezone.utc)
    if handoff.handoff_status != "revoked":
        handoff.handoff_status = "revoked"
        handoff.revoked_at = now
        for recipient in db.query(HandoffRecipient).filter(HandoffRecipient.handoff_id == handoff.id).all():
            recipient.access_status = "revoked"
            recipient.revoked_at = now
            db.add(CareNotification(
                id=str(uuid.uuid4()), person_id=person_id, caregiver_id=recipient.recipient_id,
                title="Care handoff access revoked",
                body="Access to a shared care summary was revoked. The summary is no longer available.",
                category="handoff", priority="normal", source_event_id=handoff.id,
                created_at=now,
            ))
    _audit(db, request, person_id, caregiver_id, handoff.id, "handoff.revoke", "allowed")
    db.commit()
    db.refresh(handoff)
    return _view(db, handoff)
