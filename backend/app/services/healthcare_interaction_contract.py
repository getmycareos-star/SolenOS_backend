"""Validation for structured healthcare interaction data stored in appointment workspaces.

This is deliberately a payload contract, not a second clinical record. The
appointment workspace remains the caregiver-authored source; accepted LCR
assertions and Open Loops continue to be written by their existing workflows.
"""
from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
from typing import Any

from fastapi import HTTPException


_INTERACTION_TYPES = {
    "consultation", "emergency_visit", "hospital_admission",
    "hospital_discharge", "specialist_visit", "referral", "other",
}
_INVESTIGATION_STATUSES = {
    "recommended", "ordered", "scheduled", "collected", "pending",
    "result_available", "reviewed", "action_documented", "cancelled", "unknown",
}
_REFERRAL_STATUSES = {
    "recommended", "issued", "sent", "receipt_confirmed", "scheduled",
    "completed", "declined", "cancelled", "unknown",
}
_RECOMMENDATION_STATUSES = {"reported", "accepted", "declined", "unclear", "unknown"}
_QUESTION_STATUSES = {"open", "awaiting_response", "answered", "unable_to_confirm", "withdrawn", "unknown"}
_MAX_ITEMS = 100
_MAX_TEXT = 4000


def _text(value: Any, field: str, *, required: bool = False) -> str | None:
    if value is None and not required:
        return None
    if not isinstance(value, str):
        raise HTTPException(status_code=422, detail=f"{field} must be text")
    value = value.strip()
    if required and not value:
        raise HTTPException(status_code=422, detail=f"{field} is required")
    if len(value) > _MAX_TEXT:
        raise HTTPException(status_code=422, detail=f"{field} exceeds {_MAX_TEXT} characters")
    return value or None


def _aware_datetime(value: Any, field: str) -> None:
    if value is None:
        return
    if not isinstance(value, str) or not value.strip():
        raise HTTPException(status_code=422, detail=f"{field} must be an ISO-8601 timestamp with a timezone")
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        raise HTTPException(status_code=422, detail=f"{field} must be a valid ISO-8601 timestamp")
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise HTTPException(status_code=422, detail=f"{field} must include a timezone")


def _validate_timestamp_order(items: Any, field: str, ordered_keys: tuple[str, ...]) -> None:
    """Reject impossible event ordering while allowing omitted intermediate events."""
    if not isinstance(items, list):
        return
    for index, item in enumerate(items):
        if not isinstance(item, dict):
            continue
        previous_key = None
        previous_value = None
        for key in ordered_keys:
            raw = item.get(key)
            if raw is None:
                continue
            parsed = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
            if previous_value is not None and parsed < previous_value:
                raise HTTPException(
                    status_code=422,
                    detail=f"{field}[{index}].{key} cannot occur before {previous_key}",
                )
            previous_key = key
            previous_value = parsed


def _validate_items(items: Any, field: str, *, required_text: str, statuses: set[str] | None = None) -> None:
    if items is None:
        return
    if not isinstance(items, list) or len(items) > _MAX_ITEMS:
        raise HTTPException(status_code=422, detail=f"{field} must be a list of at most {_MAX_ITEMS} items")
    seen_ids: set[str] = set()
    for index, item in enumerate(items):
        prefix = f"{field}[{index}]"
        if not isinstance(item, dict):
            raise HTTPException(status_code=422, detail=f"{prefix} must be an object")
        _text(item.get(required_text), f"{prefix}.{required_text}", required=True)
        raw_id = item.get("id")
        if raw_id is not None:
            if not isinstance(raw_id, str) or not raw_id.strip() or len(raw_id.strip()) > 200:
                raise HTTPException(status_code=422, detail=f"{prefix}.id must be a non-empty string of at most 200 characters")
            if raw_id.strip() in seen_ids:
                raise HTTPException(status_code=422, detail=f"{field} contains duplicate item IDs")
            seen_ids.add(raw_id.strip())
        if "follow_up_required" in item and not isinstance(item.get("follow_up_required"), bool):
            raise HTTPException(status_code=422, detail=f"{prefix}.follow_up_required must be a boolean")
        timezone_value = item.get("timezone")
        if timezone_value is not None:
            if not isinstance(timezone_value, str) or not timezone_value.strip():
                raise HTTPException(status_code=422, detail=f"{prefix}.timezone must be a valid IANA timezone")
            try:
                ZoneInfo(timezone_value.strip())
            except (ZoneInfoNotFoundError, ValueError):
                raise HTTPException(status_code=422, detail=f"{prefix}.timezone must be a valid IANA timezone")
        if statuses is not None:
            status = item.get("status", "unknown")
            if not isinstance(status, str) or status.strip().casefold() not in statuses:
                raise HTTPException(status_code=422, detail=f"{prefix}.status is not supported")
        for key in ("recommended_at", "ordered_at", "collected_at", "result_received_at", "reviewed_at", "due_at", "issued_at", "sent_at", "completed_at"):
            if key in item:
                _aware_datetime(item.get(key), f"{prefix}.{key}")
        evidence_ids = item.get("evidence_ids")
        if evidence_ids is not None:
            if (
                not isinstance(evidence_ids, list)
                or any(not isinstance(value, str) or not value.strip() for value in evidence_ids)
                or len({value.strip() for value in evidence_ids if isinstance(value, str)}) != len(evidence_ids)
            ):
                raise HTTPException(status_code=422, detail=f"{prefix}.evidence_ids must contain unique non-empty strings")
        for key in ("owner", "owner_role", "provider", "facility", "result_summary", "next_action", "source_quote", "source_document_id", "intended_answerer_role", "intended_answerer_label"):
            if key in item:
                _text(item.get(key), f"{prefix}.{key}")


def validate_healthcare_interaction_payload(payload: dict[str, Any]) -> dict[str, Any]:
    """Validate optional structured interaction data without promoting it to fact."""
    if not isinstance(payload, dict):
        raise HTTPException(status_code=422, detail="Appointment workspace payload must be an object")
    interaction = payload.get("healthcareInteraction")
    if interaction is None:
        return payload
    if not isinstance(interaction, dict):
        raise HTTPException(status_code=422, detail="healthcareInteraction must be an object")

    interaction_type = interaction.get("type", "other")
    if not isinstance(interaction_type, str) or interaction_type.strip().casefold() not in _INTERACTION_TYPES:
        raise HTTPException(status_code=422, detail="healthcareInteraction.type is not supported")
    _aware_datetime(interaction.get("occurred_at"), "healthcareInteraction.occurred_at")
    _aware_datetime(interaction.get("admitted_at"), "healthcareInteraction.admitted_at")
    _aware_datetime(interaction.get("discharged_at"), "healthcareInteraction.discharged_at")
    if interaction.get("admitted_at") is not None and interaction.get("discharged_at") is not None:
        admitted_at = datetime.fromisoformat(interaction["admitted_at"].strip().replace("Z", "+00:00"))
        discharged_at = datetime.fromisoformat(interaction["discharged_at"].strip().replace("Z", "+00:00"))
        if discharged_at < admitted_at:
            raise HTTPException(status_code=422, detail="healthcareInteraction.discharged_at cannot occur before admitted_at")
    for key in ("provider", "facility", "summary", "reason", "admission_reason", "discharge_destination", "source_document_id"):
        if key in interaction:
            _text(interaction.get(key), f"healthcareInteraction.{key}")

    _validate_items(
        interaction.get("recommendations"), "healthcareInteraction.recommendations",
        required_text="text", statuses=_RECOMMENDATION_STATUSES,
    )
    _validate_items(
        interaction.get("investigations"), "healthcareInteraction.investigations",
        required_text="name", statuses=_INVESTIGATION_STATUSES,
    )
    _validate_timestamp_order(
        interaction.get("investigations"), "healthcareInteraction.investigations",
        ("ordered_at", "collected_at", "result_received_at", "reviewed_at"),
    )
    _validate_items(
        interaction.get("referrals"), "healthcareInteraction.referrals",
        required_text="specialty_or_provider", statuses=_REFERRAL_STATUSES,
    )
    _validate_timestamp_order(
        interaction.get("referrals"), "healthcareInteraction.referrals",
        ("issued_at", "sent_at", "completed_at"),
    )
    _validate_items(
        interaction.get("discharge_instructions"), "healthcareInteraction.discharge_instructions",
        required_text="text",
    )
    _validate_items(
        interaction.get("questions"), "healthcareInteraction.questions",
        required_text="question", statuses=_QUESTION_STATUSES,
    )
    return payload


def validate_healthcare_interaction_evidence_references(db, person_id: str, payload: dict[str, Any]) -> set[str]:
    """Ensure every nested source-evidence reference belongs to this person."""
    from app.models.care import Evidence

    interaction = payload.get("healthcareInteraction") if isinstance(payload, dict) else None
    if not isinstance(interaction, dict):
        return set()
    evidence_ids: set[str] = set()
    top_level_source_document_id = interaction.get("source_document_id")
    if isinstance(top_level_source_document_id, str) and top_level_source_document_id.strip():
        evidence_ids.add(top_level_source_document_id.strip())
    for collection in ("recommendations", "investigations", "referrals", "discharge_instructions", "questions"):
        items = interaction.get(collection)
        if not isinstance(items, list):
            continue
        for item in items:
            if not isinstance(item, dict):
                continue
            for raw_id in item.get("evidence_ids") or []:
                evidence_ids.add(raw_id.strip())
            raw_source_document_id = item.get("source_document_id")
            if isinstance(raw_source_document_id, str) and raw_source_document_id.strip():
                evidence_ids.add(raw_source_document_id.strip())
    if not evidence_ids:
        return set()
    found = {
        str(row[0]) for row in db.query(Evidence.id).filter(
            Evidence.person_id == str(person_id),
            Evidence.id.in_(sorted(evidence_ids)),
        ).all()
    }
    if found != evidence_ids:
        raise HTTPException(
            status_code=404,
            detail="Healthcare interaction evidence must belong to this care record",
        )
    return evidence_ids
