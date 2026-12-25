"""Evidence-bounded medication and treatment continuity assessment.

This module interprets existing LCR assertions and care events. It never writes
care records, selects a winning prescription, infers medication causality, or
turns missing administration documentation into a missed dose.
"""
from __future__ import annotations

from collections import defaultdict
import json
import re
from datetime import datetime, timezone
from typing import Any, Iterable

ENGINE_VERSION = "medication-treatment-continuity-v1"
TERMINAL_ASSERTION_STATES = {"rejected", "superseded", "retracted", "withdrawn"}
LIVE_ASSERTION_STATES = {"reported", "review_required", "accepted", "caregiver_reviewed"}
FIELD_ALIASES = {
    "name": "medication_name",
    "medication_name": "medication_name",
    "status": "medication_status",
    "medication_status": "medication_status",
    "dose": "dose",
    "medication_dose": "dose",
    "prescribed_dose": "dose",
    "strength": "strength",
    "medication_strength": "strength",
    "formulation": "formulation",
    "route": "route",
    "frequency": "frequency",
    "schedule": "schedule",
    "administration_time": "schedule",
    "prescriber": "prescriber",
    "prescribing_professional": "prescriber",
    "effective_from": "effective_from",
    "start_date": "effective_from",
    "effective_to": "effective_to",
    "end_date": "effective_to",
    "pharmacy": "pharmacy",
    "medication_formulation": "formulation",
    "medication_route": "route",
    "medication_frequency": "frequency",
    "medication_schedule": "schedule",
    "medication_prescriber": "prescriber",
    "prescribing_professional": "prescriber",
    "medication_pharmacy": "pharmacy",
}
REQUIRED_IDENTITY_FIELDS = ("medication_name", "medication_status")
INSTRUCTION_FIELDS = ("dose", "strength", "formulation", "route", "frequency", "schedule", "prescriber")


def _value(row: Any, key: str, default: Any = None) -> Any:
    if isinstance(row, dict):
        return row.get(key, default)
    return getattr(row, key, default)


def _normal(value: Any) -> str:
    return " ".join(str(value or "").casefold().split())


def normalize_medication_assertion_value(field: Any, value: Any) -> str:
    """Normalize dose/strength formatting without guessing unit conversions."""
    canonical_field = FIELD_ALIASES.get(_normal(field), _normal(field))
    normalized = _normal(value)
    if canonical_field not in {"dose", "strength"}:
        return normalized
    pattern = r"(?<![a-z0-9.])(\d+(?:\.\d+)?)\s*(mcg|μg|ug|mg|g|ml|units?)\b"
    matches = re.findall(pattern, normalized)
    if len(matches) != 1:
        return normalized
    amount, unit = matches[0]
    unit = {"μg": "mcg", "ug": "mcg", "unit": "units"}.get(unit, unit)
    try:
        from decimal import Decimal, InvalidOperation
        amount = format(Decimal(amount).normalize(), "f")
    except (InvalidOperation, ValueError):
        return normalized
    remainder = re.sub(pattern, " ", normalized, count=1)
    remainder = re.sub(r"\bper\b", " ", remainder)
    remainder = re.sub(r"[^a-z0-9]+", " ", remainder).strip()
    return " ".join(part for part in (amount, unit, remainder) if part)


def _iso(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        parsed = value
    else:
        try:
            parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        except (TypeError, ValueError, OverflowError):
            return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.isoformat()


def assess_medication_continuity(
    assertions: Iterable[Any],
    events: Iterable[Any] = (),
    *,
    now: datetime | None = None,
    reviewed_at_by_assertion: dict[str, datetime] | None = None,
) -> dict[str, Any]:
    """Return explainable discrepancies and information gaps from supplied LCR rows."""
    now = now or datetime.now(timezone.utc)
    reviewed_at_by_assertion = reviewed_at_by_assertion or {}
    grouped: dict[str, list[Any]] = defaultdict(list)
    for row in assertions:
        if _normal(_value(row, "subject_type")) not in {"medication", "medications"}:
            continue
        if _normal(_value(row, "assertion_kind")) != "current_state":
            continue
        if _normal(_value(row, "assertion_status")) in TERMINAL_ASSERTION_STATES:
            continue
        grouped[str(_value(row, "subject_id") or "")].append(row)

    medications: list[dict[str, Any]] = []
    discrepancies: list[dict[str, Any]] = []
    information_gaps: list[dict[str, Any]] = []
    for subject_id, rows in grouped.items():
        by_field: dict[str, list[Any]] = defaultdict(list)
        for row in rows:
            raw_field = _normal(_value(row, "field"))
            field = FIELD_ALIASES.get(raw_field, raw_field)
            if field:
                by_field[field].append(row)

        conflicts = []
        resolved_fields: dict[str, Any] = {}
        field_review_states: dict[str, str] = {}
        field_review_timestamp_sources: dict[str, str] = {}
        for field, claims in by_field.items():
            live = [r for r in claims if _normal(_value(r, "assertion_status")) in LIVE_ASSERTION_STATES]
            distinct: dict[str, Any] = {}
            for claim in live:
                raw = _value(claim, "asserted_value")
                if raw is not None and str(raw).strip():
                    distinct.setdefault(normalize_medication_assertion_value(field, raw), raw)
            if len(distinct) > 1:
                conflict = {
                    "medication_id": subject_id,
                    "field": field,
                    "reported_values": [str(v)[:240] for v in distinct.values()],
                    "assertion_ids": [str(_value(r, "id")) for r in live],
                    "status": "unresolved",
                    "reason": "Different live reports exist for the same medication field. SolenOS does not choose a winner by recency.",
                }
                conflicts.append(conflict)
                discrepancies.append(conflict)
                field_review_states[field] = "conflicting_reports_need_confirmation"
            elif len(distinct) == 1:
                resolved_fields[field] = next(iter(distinct.values()))
                accepted = [
                    claim for claim in live
                    if _normal(_value(claim, "assertion_status")) in {"accepted", "caregiver_reviewed"}
                ]
                if not accepted:
                    field_review_states[field] = "reported_not_caregiver_reviewed"
                else:
                    review_claim = max(
                        accepted,
                        key=lambda claim: (
                            _iso(reviewed_at_by_assertion.get(str(_value(claim, "id"))))
                            or _iso(_value(claim, "observed_at"))
                            or _iso(_value(claim, "recorded_at"))
                            or ""
                        ),
                    )
                    explicit_review_at = reviewed_at_by_assertion.get(str(_value(review_claim, "id")))
                    observed_at = _value(review_claim, "observed_at")
                    recorded_at = _value(review_claim, "recorded_at")
                    review_reference = explicit_review_at or observed_at or recorded_at
                    field_review_timestamp_sources[field] = (
                        "explicit_caregiver_review_revision" if explicit_review_at
                        else "observed_at_fallback" if observed_at
                        else "recorded_at_fallback" if recorded_at
                        else "unavailable"
                    )
                    review_days = _value(review_claim, "review_after_days")
                    normalized_reference = _iso(review_reference)
                    parsed_reference = datetime.fromisoformat(normalized_reference) if normalized_reference else None
                    age_days = max(0, (now - parsed_reference).days) if parsed_reference else None
                    if review_days is None or age_days is None or age_days > int(review_days):
                        field_review_states[field] = "caregiver_review_expired_needs_confirmation"
                    else:
                        field_review_states[field] = "caregiver_reviewed_within_review_window"

        name = resolved_fields.get("medication_name")
        status = resolved_fields.get("medication_status")
        if not name:
            information_gaps.append({
                "medication_id": subject_id, "field": "medication_name",
                "reason": "Medication identity is not established in the available assertions.",
            })
        if not status:
            information_gaps.append({
                "medication_id": subject_id, "field": "medication_status",
                "reason": "No unambiguous medication status is recorded.",
            })
        elif _normal(status) == "active":
            for field in INSTRUCTION_FIELDS:
                if field not in resolved_fields:
                    information_gaps.append({
                        "medication_id": subject_id, "field": field,
                        "reason": "This instruction detail is not present in the available LCR assertions. Missing information does not mean the prescription lacks the instruction.",
                    })

        claim_states = {_normal(_value(r, "assertion_status")) for r in rows}
        if conflicts:
            review_state = "conflicting_instructions_need_confirmation"
        elif any(value == "caregiver_review_expired_needs_confirmation" for value in field_review_states.values()):
            review_state = "caregiver_review_expired_needs_confirmation"
        elif claim_states and claim_states.issubset({"accepted", "caregiver_reviewed"}):
            review_state = "caregiver_reviewed_report"
        else:
            review_state = "contains_unreviewed_reports"
        medications.append({
            "medication_id": subject_id,
            "name": str(name)[:240] if name is not None else None,
            "reported_status": str(status)[:80] if status is not None else None,
            "reported_instructions": {
                key: str(value)[:240] for key, value in resolved_fields.items()
                if key not in {"medication_name", "medication_status"}
            },
            "review_state": review_state,
            "field_review_states": field_review_states,
            "field_review_timestamp_sources": field_review_timestamp_sources,
            "conflict_count": len(conflicts),
            "assertion_ids": [str(_value(r, "id")) for r in rows],
            "assertion_sources": [
                {
                    "assertion_id": str(_value(row, "id")),
                    "field": FIELD_ALIASES.get(_normal(_value(row, "field")), _normal(_value(row, "field"))),
                    "asserted_value": str(_value(row, "asserted_value") or "")[:240],
                    "source_label": str(_value(row, "source_label") or "Source not labelled")[:120],
                    "source_evidence_ids": [str(value) for value in (_value(row, "evidence_ids") or []) if value][:20],
                    "epistemic_state": str(_value(row, "epistemic_state") or "unknown"),
                    "assertion_status": str(_value(row, "assertion_status") or "unknown"),
                    "observed_at": _iso(_value(row, "observed_at")),
                    "recorded_at": _iso(_value(row, "recorded_at")),
                    "created_by_caregiver_id": str(_value(row, "created_by_caregiver_id") or "") or None,
                }
                for row in rows
            ],
            "interpretation_limit": "A caregiver-reviewed report is not independent clinical verification or proof that a medicine was administered.",
        })

    medication_events: list[dict[str, Any]] = []
    administration: list[dict[str, Any]] = []
    given: list[dict[str, Any]] = []
    missed: list[dict[str, Any]] = []
    withheld: list[dict[str, Any]] = []
    refusals: list[dict[str, Any]] = []
    uncertain_administration: list[dict[str, Any]] = []
    scheduled_doses: list[dict[str, Any]] = []
    other_medication_reports: list[dict[str, Any]] = []
    side_effects: list[dict[str, Any]] = []
    availability: list[dict[str, Any]] = []
    treatment_changes: list[dict[str, Any]] = []
    known_subjects_by_name: dict[str, set[str]] = defaultdict(set)
    for medication_id, claims in grouped.items():
        for claim in claims:
            field = FIELD_ALIASES.get(_normal(_value(claim, "field")), _normal(_value(claim, "field")))
            if field == "medication_name" and _normal(_value(claim, "assertion_status")) in LIVE_ASSERTION_STATES:
                name_key = _normal(_value(claim, "asserted_value"))
                if name_key:
                    known_subjects_by_name[name_key].add(medication_id)
    for event in events:
        event_type = _normal(_value(event, "event_type"))
        event_type_words = event_type.replace("_", " ")
        title = str(_value(event, "title") or "")
        description = str(_value(event, "description") or "")
        text = (title + " " + description).strip()
        text_norm = _normal(text).replace("_", " ")
        structured_items: list[dict[str, Any]] = []
        structured_medication_array_present = False
        structured_capture_notes = ""
        if description:
            try:
                parsed_description = json.loads(description)
                if isinstance(parsed_description, dict):
                    capture_detail = parsed_description.get("original_capture")
                    capture_detail = capture_detail if isinstance(capture_detail, dict) else parsed_description
                    candidate_items = capture_detail.get("medications")
                    structured_capture_notes = str(capture_detail.get("notes") or "")
                    if isinstance(candidate_items, list):
                        structured_medication_array_present = True
                        structured_items = [item for item in candidate_items[:12] if isinstance(item, dict)]
            except (TypeError, ValueError):
                structured_items = []
        if structured_items:
            for entry_index, raw in enumerate(structured_items):
                status = _normal(raw.get("status"))
                medication_name = str(raw.get("medication_name") or raw.get("name") or "").strip()
                selected_id = str(raw.get("medication_id") or "").strip()
                if selected_id not in grouped:
                    name_matches = known_subjects_by_name.get(_normal(medication_name), set())
                    selected_id = next(iter(name_matches)) if len(name_matches) == 1 else ""
                entry_time = (
                    raw.get("administered_at")
                    or raw.get("scheduled_for")
                    or _value(event, "occurred_at")
                )
                item = {
                    "event_id": str(_value(event, "id") or ""),
                    "medication_entry_index": entry_index,
                    "medication_id": selected_id or None,
                    "medication_link_status": (
                        "linked_to_same_person_medication_assertion"
                        if selected_id else "not_linked_to_a_unique_current_medication_record"
                    ),
                    "medication_name": medication_name[:160] or None,
                    "reported_dose": str(raw.get("dose") or "")[:120] or None,
                    "reported_status": status or "unknown",
                    "title": title[:240],
                    "note": str(raw.get("note") or "")[:500] or None,
                    "occurred_at": _iso(entry_time),
                    "event_time_kind": (
                        "administered_at" if raw.get("administered_at")
                        else "scheduled_for" if raw.get("scheduled_for")
                        else "reported_event_time"
                    ),
                    "recorded_at": _iso(_value(event, "recorded_at")),
                    "reported_by_caregiver_id": str(_value(event, "reported_by_caregiver_id") or "") or None,
                    "reported_by_label": _value(event, "reported_by_label"),
                    "recorded_by_caregiver_id": str(_value(event, "created_by_caregiver_id") or "") or None,
                    "evidence_ids": list(_value(event, "evidence_ids") or [])[:20],
                    "event_time_precision": (
                        "exact" if raw.get("administered_at") or raw.get("scheduled_for")
                        else str(_value(event, "occurred_at_precision") or "unknown")
                    ),
                }
                medication_events.append({**item, "classification": "structured_caregiver_medication_report"})
                if status in {"given", "administered", "missed", "not_given", "withheld", "refused", "uncertain"}:
                    administration.append({**item, "classification": "reported_administration_status"})
                if status in {"given", "administered"}:
                    given.append({**item, "classification": "explicitly_reported_given"})
                if status in {"missed", "not_given"}:
                    missed.append({**item, "classification": "explicitly_reported_missed_or_not_taken"})
                if status == "withheld":
                    withheld.append({**item, "classification": "explicitly_reported_withheld"})
                if status == "refused":
                    refusals.append({**item, "classification": "explicitly_reported_refusal"})
                if status == "uncertain":
                    uncertain_administration.append({**item, "classification": "administration_status_uncertain"})
                if status == "scheduled":
                    scheduled_doses.append({**item, "classification": "scheduled_not_confirmed_as_given"})
                note_norm = _normal(item.get("note")).replace("_", " ")
                if status in {"running_low", "out_of_stock", "refill_requested", "pharmacy_unavailable"} or any(
                    term in note_norm for term in ("out of stock", "running low", "unavailable", "refill", "shortage", "supply issue", "no supply", "could not supply", "unable to supply", "could not obtain", "unable to obtain", "not available")
                ):
                    availability.append({**item, "classification": "reported_availability_issue"})
                if status == "possible_side_effect" or any(term in note_norm for term in ("side effect", "adverse effect", "reaction after")):
                    side_effects.append({
                        **item,
                        "classification": "reported_possible_side_effect",
                        "causation_established": False,
                    })
                if status in {"treatment_changed", "discontinued", "stopped", "started", "dose_changed", "instructions_changed"} or any(term in note_norm for term in (
                    "medication started", "medicine started", "prescription started",
                    "medication stopped", "medicine stopped", "discontinued",
                    "dose changed", "dose was changed", "changed the dose", "new dose",
                    "dose increased", "dose decreased", "dose reduced", "dose lowered",
                    "dose raised", "dose adjusted", "strength changed", "changed medication",
                    "medication changed", "medicine changed", "prescription changed",
                    "frequency changed", "new prescription", "treatment changed",
                )):
                    treatment_changes.append({
                        **item,
                        "classification": "reported_treatment_change",
                        "requires_confirmation": True,
                    })
                if status == "other":
                    other_medication_reports.append({**item, "classification": "other_caregiver_medication_report"})
            continue
        if structured_medication_array_present and not structured_items and "medication" not in event_type_words:
            notes_norm = _normal(structured_capture_notes).replace("_", " ")
            if not any(term in notes_norm for term in ("medication", "medicine", "prescription", "dose")):
                continue
        if not ("medication" in event_type_words or "medicine" in text_norm or "medication" in text_norm or "prescription" in text_norm or "dose" in text_norm):
            continue
        item = {
            "event_id": str(_value(event, "id") or ""),
            "event_type": event_type,
            "title": title[:240],
            "description": description[:800],
            "occurred_at": _iso(_value(event, "occurred_at")),
            "recorded_at": _iso(_value(event, "recorded_at")),
            "reported_by_caregiver_id": str(_value(event, "reported_by_caregiver_id") or "") or None,
                    "reported_by_label": _value(event, "reported_by_label"),
                    "recorded_by_caregiver_id": str(_value(event, "created_by_caregiver_id") or "") or None,
            "evidence_ids": list(_value(event, "evidence_ids") or [])[:20],
            "event_time_precision": str(_value(event, "occurred_at_precision") or "unknown"),
        }
        medication_events.append({**item, "classification": "reported_medication_event"})
        is_missed = any(term in event_type_words or term in text_norm for term in ("missed dose", "dose missed", "not taken", "not given", "not administered"))
        is_withheld = any(term in event_type_words or term in text_norm for term in ("withheld dose", "dose withheld", "medication withheld"))
        is_refused = any(term in event_type_words or term in text_norm for term in ("refused dose", "dose refused", "medication refused", "refused to take"))
        is_uncertain = any(term in event_type_words or term in text_norm for term in ("uncertain administration", "uncertain whether given", "uncertain if taken", "unsure whether given", "unsure if taken", "not sure whether given", "not sure if taken"))
        is_given = not (is_missed or is_withheld or is_refused or is_uncertain) and any(
            term in event_type_words or term in text_norm
            for term in ("dose given", "dose administered", "medication taken", "medicine taken", "administered")
        )
        is_administration_report = is_missed or is_withheld or is_refused or is_uncertain or is_given
        reported_status = (
            "missed" if is_missed else "withheld" if is_withheld else
            "refused" if is_refused else "uncertain" if is_uncertain else
            "given" if is_given else None
        )
        if is_administration_report:
            administration.append({**item, "reported_status": reported_status, "classification": "reported_administration_status"})
        if is_given:
            given.append({**item, "reported_status": "given", "classification": "explicitly_reported_given"})
        if is_missed:
            missed.append({**item, "reported_status": "missed", "classification": "explicitly_reported_missed_or_not_taken"})
        if is_withheld:
            withheld.append({**item, "reported_status": "withheld", "classification": "explicitly_reported_withheld"})
        if is_refused:
            refusals.append({**item, "reported_status": "refused", "classification": "explicitly_reported_refusal"})
        if is_uncertain:
            uncertain_administration.append({**item, "reported_status": "uncertain", "classification": "administration_status_uncertain"})
        if any(term in event_type_words or term in text_norm for term in ("side effect", "adverse effect", "reaction after")):
            side_effects.append({**item, "classification": "reported_possible_side_effect", "causation_established": False})
        if any(term in event_type_words or term in text_norm for term in ("out of stock", "running low", "unavailable", "refill", "shortage", "supply issue")):
            availability.append({**item, "classification": "reported_availability_issue"})
        if any(term in event_type_words or term in text_norm for term in (
            "medication started", "medicine started", "prescription started",
            "medication stopped", "medicine stopped", "discontinued",
            "medication changed", "prescription changed", "dose changed",
            "dose was changed", "changed the dose", "new dose",
            "dose increased", "dose decreased", "dose reduced", "dose lowered",
            "dose raised", "dose adjusted", "dose modified", "medication adjusted",
            "prescription modified", "treatment changed", "new prescription",
            "medication discontinued", "prescription discontinued",
        )):
            treatment_changes.append({**item, "classification": "reported_treatment_change", "requires_confirmation": True})

    medication_list = sorted(
        medications,
        key=lambda item: ((item["name"] or "").casefold(), item["medication_id"]),
    )
    active_records_by_name: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for medication in medication_list:
        if medication.get("reported_status") == "active" and medication.get("name"):
            active_records_by_name[_normal(medication["name"])].append(medication)
    possible_duplicate_records = [
        {
            "name": records[0]["name"],
            "medication_ids": [record["medication_id"] for record in records],
            "strengths": [record["reported_instructions"].get("strength") for record in records],
            "doses": [record["reported_instructions"].get("dose") for record in records],
            "reason": (
                "More than one active medication record uses this name. These may be separate prescriptions "
                "or duplicate entries. Confirm before combining, changing, or removing any record."
            ),
            "requires_confirmation": True,
        }
        for records in active_records_by_name.values()
        if len(records) > 1
    ]

    return {
        "engine": ENGINE_VERSION,
        "as_of": _iso(now),
        "status": "assessed" if grouped or medication_events else "insufficient_recorded_information",
        "medications": medication_list,
        "possible_duplicate_medication_records": possible_duplicate_records,
        "discrepancies": discrepancies,
        "information_gaps": information_gaps,
        "reported_medication_events": medication_events,
        "reported_administration_events": administration,
        "reported_given_doses": given,
        "reported_missed_or_not_taken_doses": missed,
        "reported_withheld_doses": withheld,
        "reported_refusals": refusals,
        "reported_uncertain_administration": uncertain_administration,
        "scheduled_doses_not_confirmed_as_given": scheduled_doses,
        "other_medication_reports": other_medication_reports,
        "reported_treatment_changes": treatment_changes,
        "reported_possible_side_effects": side_effects,
        "reported_availability_issues": availability,
        "counts": {
            "medications": len(medications),
            "possible_duplicate_medication_records": len(possible_duplicate_records),
            "discrepancies": len(discrepancies),
            "information_gaps": len(information_gaps),
            "medication_events": len(medication_events),
            "administration_events": len(administration),
            "reported_given_doses": len(given),
            "reported_missed_or_not_taken_doses": len(missed),
            "reported_withheld_doses": len(withheld),
            "reported_refusals": len(refusals),
            "reported_uncertain_administration": len(uncertain_administration),
            "scheduled_doses_not_confirmed_as_given": len(scheduled_doses),
            "other_medication_reports": len(other_medication_reports),
            "reported_treatment_changes": len(treatment_changes),
            "reported_possible_side_effects": len(side_effects),
            "reported_availability_issues": len(availability),
        },
        "safety_boundaries": {
            "prescription_changes_made": False,
            "dosage_recommendations_made": False,
            "medication_causality_inferred": False,
            "missing_administration_record_means_missed_dose": False,
            "recency_used_to_resolve_conflicts": False,
            "clinical_verification_implied": False,
        },
        "limitations": [
            "This is a read-only assessment of recorded information, not a medication safety check or clinical reconciliation.",
            "Caregiver review does not establish that a prescription was independently verified.",
            "An absent administration event is unknown, not proof that a dose was missed.",
            "Reported symptoms or side effects are not attributed to a medication.",
            "A clinician or pharmacist must confirm conflicting or unclear treatment instructions before anyone acts on them.",
        ],
    }
