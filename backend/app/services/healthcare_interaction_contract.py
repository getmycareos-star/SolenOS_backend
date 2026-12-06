"""Validation for structured healthcare interaction data stored in appointment workspaces.

This is deliberately a payload contract, not a second clinical record. The
appointment workspace remains the caregiver-authored source; accepted LCR
assertions and Open Loops continue to be written by their existing workflows.
"""
from __future__ import annotations

from datetime import datetime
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


def _validate_items(items: Any, field: str, *, required_text: str, statuses: set[str] | None = None) -> None:
    if items is None:
        return
    if not isinstance(items, list) or len(items) > _MAX_ITEMS:
        raise HTTPException(status_code=422, detail=f"{field} must be a list of at most {_MAX_ITEMS} items")
    for index, item in enumerate(items):
        prefix = f"{field}[{index}]"
        if not isinstance(item, dict):
            raise HTTPException(status_code=422, detail=f"{prefix} must be an object")
        _text(item.get(required_text), f"{prefix}.{required_text}", required=True)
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
                or len(set(evidence_ids)) != len(evidence_ids)
            ):
                raise HTTPException(status_code=422, detail=f"{prefix}.evidence_ids must contain unique non-empty strings")
        for key in ("owner", "owner_role", "provider", "facility", "result_summary", "next_action", "source_quote"):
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
    for key in ("provider", "facility", "summary", "reason", "source_document_id"):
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
    _validate_items(
        interaction.get("referrals"), "healthcareInteraction.referrals",
        required_text="specialty_or_provider", statuses=_REFERRAL_STATUSES,
    )
    _validate_items(
        interaction.get("discharge_instructions"), "healthcareInteraction.discharge_instructions",
        required_text="text",
    )
    return payload
