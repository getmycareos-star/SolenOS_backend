"""Provider-neutral, non-authoritative appointment proposal generation.

This endpoint creates a reviewable proposal only. It never writes appointments,
changes lifecycle state, confirms provider availability, or writes to the LCR.
"""
from __future__ import annotations

import json
import uuid
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.orm import Session

from app.api.v1 import _require_full_record_access, _require_session_scope
from app.core.database import get_db
from app.models.time_location import Appointment, Location
from app.services.appointment_protocol import (
    APPOINTMENT_MODEL_INSTRUCTIONS,
    validate_appointment_model_proposal,
)
from app.services.caregiver_permissions import require_request_caregiver_permission
from app.services.conversation_orchestrator import execute_conversation_turn
from app.services.conversation_provider import get_conversation_provider

router = APIRouter(prefix="/appointment-proposals", tags=["appointment-proposals"])


class AppointmentProposalGenerationRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    request_text: str = Field(min_length=2, max_length=4000)
    target_appointment_id: Optional[str] = Field(default=None, min_length=1, max_length=36)


def _appointment_context(appointment: Appointment) -> dict:
    """Expose only the minimum existing appointment fields needed for a proposal."""
    return {
        "id": str(appointment.id),
        "title": appointment.title,
        "purpose": getattr(appointment, "purpose", None),
        "scheduled_at": appointment.scheduled_at.isoformat() if appointment.scheduled_at else None,
        "scheduled_date": appointment.scheduled_date.isoformat() if getattr(appointment, "scheduled_date", None) else None,
        "time_precision": getattr(appointment, "time_precision", None) or "unknown",
        "timezone": getattr(appointment, "scheduled_at_timezone", None),
        "location": getattr(appointment, "location", None),
        "provider_name": getattr(appointment, "provider", None),
        "facility_name": getattr(appointment, "healthcare_org", None),
        "status": appointment.status,
        "booking_status": getattr(appointment, "booking_status", None) or "not_booked",
        "booking_confirmation_method": getattr(appointment, "booking_confirmation_method", None),
        "booking_contact": getattr(appointment, "booking_contact", None),
        "booking_instructions": getattr(appointment, "booking_instructions", None),
    }


def _known_provider_candidates(db: Session, person_id: str) -> list[dict]:
    """Resolve only providers already recorded for this care recipient.

    This is not provider discovery. It deliberately does not infer contact
    details, availability, insurance acceptance, or a booking channel.
    """
    candidates: list[dict] = []
    seen: set[tuple[str, str]] = set()

    appointments = (
        db.query(Appointment)
        .filter(Appointment.person_id == str(person_id))
        .order_by(Appointment.created_at.desc())
        .limit(25)
        .all()
    )
    for appointment in appointments:
        provider_name = (getattr(appointment, "provider", None) or "").strip()
        facility_name = (getattr(appointment, "healthcare_org", None) or "").strip()
        if not provider_name and not facility_name:
            continue
        key = (provider_name.casefold(), facility_name.casefold())
        if key in seen:
            continue
        seen.add(key)
        candidates.append({
            "source_id": "appointment_provider:" + str(appointment.id),
            "provider_name": provider_name or None,
            "facility_name": facility_name or None,
            "location": getattr(appointment, "location", None),
            "timezone": getattr(appointment, "scheduled_at_timezone", None),
            "prior_appointment_title": getattr(appointment, "title", None),
            "source_kind": "previous_appointment",
        })

    locations = (
        db.query(Location)
        .filter(Location.person_id == str(person_id))
        .order_by(Location.created_at.desc())
        .limit(20)
        .all()
    )
    for location in locations:
        provider_name = (getattr(location, "provider", None) or "").strip()
        healthcare_org = (getattr(location, "healthcare_org", None) or "").strip()
        specialties = getattr(location, "specialists", None) or []
        location_type = (getattr(location, "location_type", None) or "").casefold()
        is_healthcare_location = any(
            marker in location_type
            for marker in ("health", "clinic", "hospital", "medical", "provider", "specialist", "pharmacy", "laboratory")
        )
        if not provider_name and not healthcare_org and not specialties and not is_healthcare_location:
            # A generic home or personal location is not a provider destination.
            continue
        facility_name = healthcare_org or (
            (getattr(location, "name", None) or "").strip()
            if specialties or is_healthcare_location else ""
        )
        key = (provider_name.casefold(), facility_name.casefold())
        if key in seen:
            continue
        seen.add(key)
        locality = ", ".join(
            part for part in (
                getattr(location, "city", None),
                getattr(location, "state", None),
                getattr(location, "country", None),
            ) if part
        )
        location_value = (
            getattr(location, "address", None) or locality or None
        ) if healthcare_org or specialties or is_healthcare_location else None
        candidates.append({
            "source_id": "care_location_provider:" + str(location.id),
            "provider_name": provider_name or None,
            "facility_name": facility_name or None,
            "location": location_value,
            "timezone": getattr(location, "timezone", None),
            "specialties": specialties,
            "source_kind": "care_recipient_location",
        })
    return candidates


@router.post("/generate")
def generate_appointment_proposal(
    payload: AppointmentProposalGenerationRequest,
    request: Request,
    db: Session = Depends(get_db),
):
    """Generate an untrusted appointment proposal for explicit caregiver review."""
    session = _require_session_scope(request, db, None)
    _require_full_record_access(request)
    require_request_caregiver_permission(request, db, "correct_records")

    target = None
    if payload.target_appointment_id:
        target = db.query(Appointment).filter(
            Appointment.id == payload.target_appointment_id,
            Appointment.person_id == str(session.person_id),
        ).first()
        if target is None:
            # Do not reveal whether an identifier belongs to another care space.
            raise HTTPException(status_code=404, detail="Appointment not found")

    request_source_id = "caregiver_request:" + str(uuid.uuid4())
    known_provider_candidates = _known_provider_candidates(db, str(session.person_id))
    authorized_source_ids = {request_source_id}
    for candidate in known_provider_candidates:
        authorized_source_ids.add(candidate["source_id"])
    context = {
        "caregiver_request": {
            "source_id": request_source_id,
            "text": payload.request_text,
            "reported_by": "authenticated_caregiver",
            "source_kind": "current_request",
        },
        "existing_appointment": None,
        "existing_appointment_source_id": None,
        "known_provider_candidates": known_provider_candidates,
    }
    if target is not None:
        appointment_source_id = "appointment_record:" + str(target.id)
        authorized_source_ids.add(appointment_source_id)
        context["existing_appointment"] = _appointment_context(target)
        context["existing_appointment_source_id"] = appointment_source_id

    messages = [
        {"role": "system", "content": APPOINTMENT_MODEL_INSTRUCTIONS},
        {
            "role": "system",
            "content": (
                "AUTHORIZED APPOINTMENT PROPOSAL CONTEXT (JSON):\n"
                + json.dumps(context, ensure_ascii=False, separators=(",", ":"), default=str)
                + "\nReturn exactly one solenos.appointment.v1 JSON object. "
                "Use only the source_id values shown above. The caregiver request "
                "is evidence of what the caregiver asked, not proof that a provider "
                "accepted, a slot exists, or a booking was made. Existing appointment "
                "data is read-only context. Known provider candidates are caregiver-"
                "recorded context, not proof of current affiliation, availability, "
                "eligibility, or booking access. If one clearly matches the request, "
                "you may propose it and cite its exact source_id in source_refs and "
                "field_source_refs. Never invent a provider or booking destination. "
                "If no suitable provider is present, leave provider_name unset and "
                "include provider/facility selection in unresolved_fields. If the "
                "request does not clearly specify a change to the supplied target "
                "appointment, use suggest/create only when it clearly requests a new "
                "appointment; otherwise preserve uncertainty in unresolved_fields."
            ),
        },
        {"role": "user", "content": payload.request_text},
    ]
    try:
        provider = get_conversation_provider()
        response_format = "json" if provider.capabilities.structured_output else None
        result = execute_conversation_turn(
            messages=messages,
            requested_model=None,
            options={"temperature": 0.0, "num_predict": 900},
            audit_context={
                "operation": "appointment_proposal_generation",
                "person_id": str(session.person_id),
                "caregiver_id": str(session.caregiver_id),
                "session_id": str(session.id),
            },
            timeout_seconds=12.0,
            queue_timeout_seconds=2.0,
            response_format=response_format,
        )
        proposal = validate_appointment_model_proposal(
            result.content,
            authorized_source_ids=authorized_source_ids,
        )
    except HTTPException:
        raise
    except (ValueError, TypeError) as exc:
        raise HTTPException(
            status_code=502,
            detail={
                "code": "appointment_proposal_invalid",
                "message": "The AI service did not produce a source-grounded appointment proposal. No appointment was changed.",
            },
        ) from exc

    if target is None and proposal["operation"] in {"update", "reschedule", "cancel"}:
        raise HTTPException(
            status_code=422,
            detail="A change to an existing appointment requires a server-verified target appointment.",
        )
    if target is not None and proposal.get("target_appointment_id") not in {None, str(target.id)}:
        raise HTTPException(
            status_code=502,
            detail="The AI service returned an appointment target outside the authorized request.",
        )
    if target is not None and proposal["operation"] in {"update", "reschedule", "cancel"}:
        proposal["target_appointment_id"] = str(target.id)

    provider_field_refs = set(proposal.get("field_source_refs", {}).get("provider_name", []))
    selected_provider_candidate = next((
        candidate for candidate in known_provider_candidates
        if candidate["source_id"] in provider_field_refs
        and proposal.get("provider_name")
        and candidate.get("provider_name") == proposal.get("provider_name")
    ), None)
    if proposal.get("provider_name") and provider_field_refs.intersection(
        candidate["source_id"] for candidate in known_provider_candidates
    ) and selected_provider_candidate is None:
        raise HTTPException(
            status_code=502,
            detail="The proposed provider does not match the care-record provider cited as its source.",
        )
    provider_named_in_request = request_source_id in provider_field_refs
    location_field_refs = set(proposal.get("field_source_refs", {}).get("location", []))
    location_candidates = [
        candidate for candidate in known_provider_candidates
        if candidate["source_id"] in location_field_refs
    ]
    if proposal.get("location") and location_candidates and not any(
        candidate.get("location") == proposal.get("location")
        for candidate in location_candidates
    ):
        raise HTTPException(
            status_code=502,
            detail="The proposed provider location does not match the care-record location cited as its source.",
        )

    # No ORM object is created and no transaction is committed here. The
    # proposal remains untrusted until a separate, explicit review action.
    return {
        "proposal": proposal,
        "review_required": True,
        "persisted": False,
        "appointment_changed": False,
        "lcr_written": False,
        "provider_availability": "not_checked",
        "confirmation_required": True,
        "source_context": {
            "caregiver_request_source_id": request_source_id,
            "existing_appointment_included": target is not None,
            "known_provider_candidate_count": len(known_provider_candidates),
        },
        "provider_resolution": {
            "mode": "existing_care_record_only",
            "candidates": known_provider_candidates,
            "selected_candidate_source_id": selected_provider_candidate["source_id"] if selected_provider_candidate else None,
            "caregiver_selection_required": not bool(proposal.get("provider_name")) and not provider_named_in_request,
            "provider_name_source": "existing_care_record" if selected_provider_candidate else ("caregiver_request" if provider_named_in_request else "not_resolved"),
            "booking_channel": "not_resolved",
            "availability": "not_checked",
        },
    }
