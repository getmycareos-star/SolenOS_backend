"""Session-scoped CUAF APIs for understanding, proposals and standing permissions."""
from __future__ import annotations

import asyncio
import json
import re
import uuid
from datetime import datetime, timezone
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.services.google_calendar_availability import require_google_calendar_enabled
from app.models.cuaf import (
    CuafActionProposal, CuafAuthorization, CuafContextVerification, CuafInteraction, CuafInterpretation,
    CuafPermissionGrant,
)
from app.services.caregiver_permissions import require_request_caregiver_permission
from app.services.qwen_gateway import qwen_chat
from app.services.cuaf import (
    CUAF_POLICY_VERSION, OPERATION_POLICIES, confirm_understanding,
    create_action_proposal, create_interaction, decide_action,
    verify_interaction_context,
)

router = APIRouter(prefix="/cuaf", tags=["caregiver understanding and authorization"])


def _identity(request: Request, db: Session, permission: str = "view_lcr") -> tuple[str, str]:
    person_id = getattr(request.state, "scoped_person_id", None)
    caregiver_id = getattr(request.state, "scoped_caregiver_id", None)
    if not person_id or not caregiver_id:
        raise HTTPException(status_code=401, detail="A verified caregiver session is required")
    require_request_caregiver_permission(request, db, permission)
    return str(person_id), str(caregiver_id)


class InteractionCreate(BaseModel):
    channel: Literal["companion", "daily_care", "documents", "appointments", "handoffs", "plugin", "other"]
    source_text: str = Field(min_length=1, max_length=12000)
    intent: str = Field(min_length=1, max_length=80)
    subject_id: str | None = Field(default=None, max_length=160)


class UnderstandingDecision(BaseModel):
    confirmed: bool
    subject_confirmed: bool = False
    corrected_interpretation: dict[str, Any] | None = None
    clarification_response: str | None = Field(default=None, max_length=4000)


class ActionProposalCreate(BaseModel):
    interaction_id: str = Field(min_length=1, max_length=36)
    operation: str = Field(min_length=1, max_length=120)
    payload: dict[str, Any]
    idempotency_key: str = Field(min_length=16, max_length=128)


class ActionDecision(BaseModel):
    decision: Literal["approved", "rejected"]
    approved_payload_sha256: str = Field(min_length=64, max_length=64)
    reason: str | None = Field(default=None, max_length=2000)


class PermissionGrantCreate(BaseModel):
    integration: Literal["google_calendar", "outlook_calendar"]
    capability: Literal["calendar.read", "calendar.import"]
    resource_scope: dict[str, Any] = Field(default_factory=dict)
    expires_at: datetime | None = None


async def _propose_caregiver_understanding(
    source_text: str, *, person_id: str, caregiver_id: str, request_id: str | None,
) -> tuple[dict[str, Any], str, list[str], list[str]]:
    """Use the existing care-understanding workflow for a reviewable interpretation."""
    system_prompt = """
SolenOS_workflow_id: care_understanding

TASK: Interpret one caregiver-authored statement so the caregiver can confirm or correct what SolenOS understood.

Return one JSON object only, with exactly these fields:
{
  "summary": "short plain-language interpretation",
  "subject_reference": "the person or thing explicitly referred to, or null",
  "subject_is_explicit": true,
  "observations": [{"field": "plain non-diagnostic attribute or null", "asserted_value": "reported value/change or null", "statement": "explicit observation", "duration": "verbatim or normalized duration, or null", "event_time": "verbatim time wording, or null"}],
  "intent": "report_observation",
  "ambiguities": [],
  "missing_context": [],
  "uncertainties": [],
  "needs_clarification": false
}

Rules:
- Interpret only what the caregiver wrote. Preserve negation, uncertainty, approximate time and reporter attribution.
- Do not diagnose, infer a cause, prescribe, recommend treatment, or add a fact.
- Only provide field and asserted_value when the attribute and reported value are directly supported by the caregiver's words. Use null rather than guessing a field.
- Do not turn "not eating properly" into "not eating at all" or a diagnosis.
- Do not infer who a pronoun refers to. If the subject is unclear, mark subject_is_explicit false and add an ambiguity.
- Do not claim that a report is verified or corroborated.
- Separate the caregiver's intent from the content of the report. The caregiver has asked to preserve the statement as a report; this does not authorize any other action.
- If meaning is ambiguous, say exactly what is ambiguous and ask one focused clarification in the ambiguities array.
- If the statement is a question, possibility, guess, or hypothetical rather than a report, do not convert it into an observation.
- Keep the summary concise and in plain American English.
""".strip()
    messages = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": json.dumps({"caregiver_statement": source_text}, ensure_ascii=False)},
    ]
    try:
        raw = await asyncio.to_thread(
            qwen_chat,
            messages,
            response_format={"type": "json_object"},
            options={"temperature": 0.1, "num_predict": 384},
            audit_context={
                "workflow_id": "care_understanding",
                "request_id": request_id,
                "person_id": person_id,
                "caregiver_id": caregiver_id,
                "purpose": "caregiver_understanding_proposal",
            },
        )
        candidate = json.loads(str(raw))
        if not isinstance(candidate, dict):
            raise ValueError("understanding_output_not_object")
        summary = candidate.get("summary")
        if not isinstance(summary, str) or not summary.strip():
            raise ValueError("understanding_summary_missing")
        observations = candidate.get("observations") if isinstance(candidate.get("observations"), list) else []
        cleaned_observations = []
        for item in observations[:8]:
            if not isinstance(item, dict) or not isinstance(item.get("statement"), str):
                continue
            cleaned_observations.append({
                "statement": item["statement"][:500],
                "field": str(item.get("field"))[:80] if item.get("field") is not None else None,
                "asserted_value": str(item.get("asserted_value"))[:500] if item.get("asserted_value") is not None else None,
                "duration": str(item.get("duration"))[:160] if item.get("duration") is not None else None,
                "event_time": str(item.get("event_time"))[:160] if item.get("event_time") is not None else None,
                "epistemic_status": "reported",
                "source": "caregiver",
            })
        ambiguities = [str(item)[:400] for item in candidate.get("ambiguities", [])[:8] if str(item).strip()] if isinstance(candidate.get("ambiguities"), list) else []
        missing = [str(item)[:400] for item in candidate.get("missing_context", [])[:8] if str(item).strip()] if isinstance(candidate.get("missing_context"), list) else []
        uncertainties = [str(item)[:400] for item in candidate.get("uncertainties", [])[:8] if str(item).strip()] if isinstance(candidate.get("uncertainties"), list) else []
        subject_is_explicit = candidate.get("subject_is_explicit") is True
        if not subject_is_explicit and not ambiguities:
            ambiguities.append("The person or thing this statement concerns is not clear.")
        interpretation = {
            "summary": summary.strip()[:1000],
            "original_statement": source_text,
            "subject_reference": str(candidate.get("subject_reference"))[:160] if candidate.get("subject_reference") is not None else None,
            "subject_is_explicit": subject_is_explicit,
            "observations": cleaned_observations,
            "intent": "report_observation",
            "uncertainties": uncertainties,
            "interpretation_source": "qwen_care_understanding_proposal",
        }
        if ambiguities:
            status = "ambiguous"
        elif missing:
            status = "missing_context"
        elif uncertainties or candidate.get("needs_clarification") is True:
            status = "uncertain"
        else:
            status = "understood"
        return interpretation, status, ambiguities, missing
    except Exception as exc:
        # A model outage or malformed response is uncertainty, never a silent
        # fallback to a confident interpretation.
        return (
            {
                "summary": "SolenOS could not confidently interpret this statement. The original wording is preserved without adding meaning.",
                "original_statement": source_text,
                "subject_reference": None,
                "subject_is_explicit": False,
                "observations": [],
                "intent": "report_observation",
                "uncertainties": ["A structured interpretation was not available."],
                "interpretation_source": "verbatim_fallback_after_interpretation_failure",
                "interpretation_failure_type": type(exc).__name__,
            },
            "uncertain",
            ["SolenOS could not confidently interpret the statement. Please correct or clarify it before proceeding."],
            [],
        )


def _latest_context_verification(db: Session, row: CuafInteraction) -> dict[str, Any]:
    saved = db.query(CuafContextVerification).filter(
        CuafContextVerification.interaction_id == row.id,
        CuafContextVerification.person_id == row.person_id,
        CuafContextVerification.caregiver_id == row.caregiver_id,
    ).order_by(CuafContextVerification.verification_revision.desc()).first()
    return saved.verification if saved and isinstance(saved.verification, dict) else {}


def _interaction_out(
    row: CuafInteraction,
    interpretation: CuafInterpretation | None = None,
    context_verification: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "id": row.id,
        "channel": row.channel,
        "source_text": row.source_text,
        "intent": row.intent,
        "subject_id": row.subject_id,
        "understanding_status": row.understanding_status,
        "interpretation_status": interpretation.understanding_status if interpretation else None,
        "state": row.state,
        "context_status": row.context_status,
        "context_verification": context_verification if isinstance(context_verification, dict) else {},
        "version": row.version,
        "confirmed_at": row.confirmed_at.isoformat() if row.confirmed_at else None,
        "interpretation": interpretation.interpretation if interpretation else None,
        "interpretation_revision": interpretation.revision if interpretation else None,
        "ambiguity_items": interpretation.ambiguity_items if interpretation else [],
        "missing_context": interpretation.missing_context if interpretation else [],
        "conflicts": interpretation.conflicts if interpretation else [],
    }


@router.get("/policy")
def cuaf_policy(request: Request, db: Session = Depends(get_db)):
    _identity(request, db, "view_lcr")
    return {
        "policy_version": CUAF_POLICY_VERSION,
        "invariants": [
            "understanding_is_not_authorization",
            "authorization_is_not_execution",
            "execution_is_not_verified_completion",
        ],
        "operations": {
            key: {
                "risk_level": value["risk"],
                "authorization": value["approval"],
                "standing_permission_allowed": value["standing"],
            }
            for key, value in OPERATION_POLICIES.items()
        },
    }


@router.post("/interactions", status_code=201)
async def create_cuaf_interaction(payload: InteractionCreate, request: Request, db: Session = Depends(get_db)):
    person_id, caregiver_id = _identity(request, db, "view_lcr")
    if payload.subject_id is not None and payload.subject_id != person_id:
        raise HTTPException(status_code=422, detail="The proposed subject is outside the current care-recipient record.")
    interpretation, understanding_status, ambiguity_items, missing_context = await _propose_caregiver_understanding(
        payload.source_text, person_id=person_id, caregiver_id=caregiver_id,
        request_id=getattr(request.state, "request_id", None),
    )
    # A client-supplied subject identifier is never treated as caregiver
    # confirmation. The explicit confirmation endpoint binds the subject.
    row = create_interaction(
        db, person_id=person_id, caregiver_id=caregiver_id,
        channel=payload.channel, source_text=payload.source_text,
        intent=payload.intent, subject_id=None,
        interpretation=interpretation,
        understanding_status=understanding_status,
        ambiguity_items=ambiguity_items,
        missing_context=missing_context, conflicts=[],
    )
    db.commit()
    db.refresh(row)
    current = db.query(CuafInterpretation).filter(CuafInterpretation.id == row.current_interpretation_id).first()
    return _interaction_out(row, current, _latest_context_verification(db, row))


@router.get("/interactions/{interaction_id}")
def get_cuaf_interaction(interaction_id: str, request: Request, db: Session = Depends(get_db)):
    person_id, caregiver_id = _identity(request, db, "view_lcr")
    row = db.query(CuafInteraction).filter(
        CuafInteraction.id == interaction_id,
        CuafInteraction.person_id == person_id,
        CuafInteraction.caregiver_id == caregiver_id,
    ).first()
    if row is None:
        raise HTTPException(status_code=404, detail="Interaction not found")
    current = db.query(CuafInterpretation).filter(
        CuafInterpretation.id == row.current_interpretation_id,
        CuafInterpretation.person_id == person_id,
    ).first()
    return _interaction_out(row, current, _latest_context_verification(db, row))


@router.post("/interactions/{interaction_id}/confirm")
def confirm_cuaf_understanding(
    interaction_id: str, payload: UnderstandingDecision,
    request: Request, db: Session = Depends(get_db),
):
    person_id, caregiver_id = _identity(request, db, "view_lcr")
    row = db.query(CuafInteraction).filter(
        CuafInteraction.id == interaction_id,
        CuafInteraction.person_id == person_id,
        CuafInteraction.caregiver_id == caregiver_id,
    ).with_for_update().first()
    if row is None:
        raise HTTPException(status_code=404, detail="Interaction not found")
    updated = confirm_understanding(
        db, interaction=row, person_id=person_id, caregiver_id=caregiver_id,
        confirmed=payload.confirmed,
        corrected_interpretation=payload.corrected_interpretation,
        clarification_response=payload.clarification_response,
        subject_confirmed=payload.subject_confirmed,
    )
    db.commit()
    db.refresh(updated)
    current = db.query(CuafInterpretation).filter(CuafInterpretation.id == updated.current_interpretation_id).first()
    return _interaction_out(updated, current, _latest_context_verification(db, updated))


@router.post("/interactions/{interaction_id}/verify-context")
def verify_cuaf_context(interaction_id: str, request: Request, db: Session = Depends(get_db)):
    person_id, caregiver_id = _identity(request, db, "view_lcr")
    can_view_documents = True
    try:
        require_request_caregiver_permission(request, db, "view_documents")
    except HTTPException as exc:
        if exc.status_code != 403:
            raise
        can_view_documents = False
    interaction = db.query(CuafInteraction).filter(
        CuafInteraction.id == interaction_id,
        CuafInteraction.person_id == person_id,
        CuafInteraction.caregiver_id == caregiver_id,
    ).with_for_update().first()
    if interaction is None:
        raise HTTPException(status_code=404, detail="Interaction not found")
    verification = verify_interaction_context(
        db, interaction=interaction, person_id=person_id,
        caregiver_id=caregiver_id, can_view_documents=can_view_documents,
    )
    if verification.get("status") == "unavailable":
        db.rollback()
        return {
            "interaction_id": interaction_id,
            "context_status": "unavailable",
            "verification": verification,
            "can_propose_action": False,
        }
    db.commit()
    return {
        "interaction_id": interaction.id,
        "context_status": interaction.context_status,
        "verification": verification,
        "can_propose_action": interaction.context_status in {"retrieved_complete", "retrieved_partial"},
    }


@router.post("/actions", status_code=201)
def propose_cuaf_action(payload: ActionProposalCreate, request: Request, db: Session = Depends(get_db)):
    person_id, caregiver_id = _identity(request, db, "add_evidence")
    interaction = db.query(CuafInteraction).filter(
        CuafInteraction.id == payload.interaction_id,
        CuafInteraction.person_id == person_id,
        CuafInteraction.caregiver_id == caregiver_id,
    ).with_for_update().first()
    if interaction is None:
        raise HTTPException(status_code=404, detail="Interaction not found")
    proposal = create_action_proposal(
        db, interaction=interaction, person_id=person_id, caregiver_id=caregiver_id,
        operation=payload.operation, payload=payload.payload,
        idempotency_key=payload.idempotency_key,
    )
    db.commit()
    db.refresh(proposal)
    return {
        "id": proposal.id, "operation": proposal.operation,
        "risk_level": proposal.risk_level, "status": proposal.status,
        "payload": proposal.payload, "payload_sha256": proposal.payload_sha256,
        "policy_version": proposal.policy_version,
        "expires_at": proposal.expires_at.isoformat() if proposal.expires_at else None,
    }


@router.post("/actions/{proposal_id}/decision")
def decide_cuaf_action(
    proposal_id: str, payload: ActionDecision,
    request: Request, db: Session = Depends(get_db),
):
    person_id, caregiver_id = _identity(request, db, "add_evidence")
    proposal = db.query(CuafActionProposal).filter(
        CuafActionProposal.id == proposal_id,
        CuafActionProposal.person_id == person_id,
        CuafActionProposal.caregiver_id == caregiver_id,
    ).with_for_update().first()
    if proposal is None:
        raise HTTPException(status_code=404, detail="Action proposal not found")
    authorization = decide_action(
        db, proposal=proposal, person_id=person_id, caregiver_id=caregiver_id,
        decision=payload.decision, approved_payload_sha256=payload.approved_payload_sha256,
        reason=payload.reason,
    )
    db.commit()
    db.refresh(authorization)
    return {
        "proposal_id": proposal.id, "status": proposal.status,
        "decision": authorization.decision,
        "authorization_id": authorization.id,
        "approved_payload_sha256": authorization.approved_payload_sha256,
        "decided_at": authorization.decided_at.isoformat(),
    }


@router.get("/permissions")
def list_cuaf_permissions(request: Request, db: Session = Depends(get_db)):
    person_id, caregiver_id = _identity(request, db, "view_lcr")
    rows = db.query(CuafPermissionGrant).filter(
        CuafPermissionGrant.person_id == person_id,
        CuafPermissionGrant.caregiver_id == caregiver_id,
    ).order_by(CuafPermissionGrant.granted_at.desc()).limit(100).all()
    return {"items": [{
        "id": row.id, "integration": row.integration, "capability": row.capability,
        "resource_scope": row.resource_scope, "granted_at": row.granted_at.isoformat(),
        "expires_at": row.expires_at.isoformat() if row.expires_at else None,
        "revoked_at": row.revoked_at.isoformat() if row.revoked_at else None,
    } for row in rows]}


@router.post("/permissions", status_code=201, dependencies=[Depends(require_google_calendar_enabled)])
def grant_cuaf_permission(payload: PermissionGrantCreate, request: Request, db: Session = Depends(get_db)):
    person_id, caregiver_id = _identity(request, db, "manage_members")
    policy = OPERATION_POLICIES[payload.capability]
    if not policy["standing"]:
        raise HTTPException(status_code=422, detail="This operation cannot receive standing permission")
    if payload.expires_at and (payload.expires_at.tzinfo is None or payload.expires_at.utcoffset() is None):
        raise HTTPException(status_code=422, detail="Permission expiry must include a timezone offset")
    if payload.expires_at and payload.expires_at <= datetime.now(timezone.utc):
        raise HTTPException(status_code=422, detail="Permission expiry must be in the future")
    if payload.integration != "google_calendar":
        raise HTTPException(status_code=409, detail="This calendar integration is not active yet.")
    if payload.capability != "calendar.read":
        raise HTTPException(status_code=409, detail="Calendar import is not enabled; read-only calendar access is the only active standing capability.")
    if len(json.dumps(payload.resource_scope, ensure_ascii=False, default=str)) > 4000:
        raise HTTPException(status_code=413, detail="Permission scope is too large")
    allowed_scope_keys = {"calendar_id", "calendar_ids"}
    if not payload.resource_scope or set(payload.resource_scope) - allowed_scope_keys or len(payload.resource_scope) != 1:
        raise HTTPException(status_code=422, detail="Grant exactly one explicit calendar scope")
    calendar_id = payload.resource_scope.get("calendar_id")
    calendar_ids = payload.resource_scope.get("calendar_ids")
    if not (
        (isinstance(calendar_id, str) and calendar_id.strip() and len(calendar_id) <= 240)
        or (
            isinstance(calendar_ids, list) and 1 <= len(calendar_ids) <= 10
            and all(isinstance(item, str) and item.strip() and len(item) <= 240 for item in calendar_ids)
        )
    ):
        raise HTTPException(status_code=422, detail="Select one to ten specific calendars")
    row = CuafPermissionGrant(
        person_id=person_id, caregiver_id=caregiver_id,
        integration=payload.integration, capability=payload.capability,
        resource_scope=payload.resource_scope, granted_by_caregiver_id=caregiver_id,
        expires_at=payload.expires_at,
    )
    db.add(row)
    from app.models.cuaf import CuafAuditEvent
    db.add(CuafAuditEvent(
        person_id=person_id, caregiver_id=caregiver_id,
        event_type="permission.granted", outcome="granted",
        policy_version=CUAF_POLICY_VERSION,
        details={"integration": payload.integration, "capability": payload.capability, "scope": payload.resource_scope},
    ))
    db.commit()
    db.refresh(row)
    return {"id": row.id, "integration": row.integration, "capability": row.capability,
            "resource_scope": row.resource_scope, "expires_at": row.expires_at.isoformat() if row.expires_at else None}


@router.post("/permissions/{permission_id}/revoke")
def revoke_cuaf_permission(permission_id: str, request: Request, db: Session = Depends(get_db)):
    person_id, caregiver_id = _identity(request, db, "manage_members")
    row = db.query(CuafPermissionGrant).filter(
        CuafPermissionGrant.id == permission_id,
        CuafPermissionGrant.person_id == person_id,
        CuafPermissionGrant.caregiver_id == caregiver_id,
    ).with_for_update().first()
    if row is None:
        raise HTTPException(status_code=404, detail="Permission not found")
    if row.revoked_at is None:
        row.revoked_at = datetime.now(timezone.utc)
        row.revocation_reason = "caregiver_revoked"
        from app.models.cuaf import CuafAuditEvent
        db.add(CuafAuditEvent(
            person_id=person_id, caregiver_id=caregiver_id,
            event_type="permission.revoked", outcome="revoked",
            policy_version=CUAF_POLICY_VERSION,
            details={"permission_id": row.id, "integration": row.integration, "capability": row.capability},
        ))
    db.commit()
    return {"id": row.id, "revoked": True, "revoked_at": row.revoked_at.isoformat()}
