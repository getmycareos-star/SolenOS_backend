"""Append-only safety incident lifecycle journal built on safety_events.

The journal is deliberately separate from LCR facts: it records caregiver workflow
and review decisions, never promotes inferred text into accepted care observations.
"""
from __future__ import annotations

import json
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy.orm import Session

from app.core.safety_enums import SafetyEventType
from app.core.evidence_status import RETIRED_EVIDENCE_STATUSES, blocked_by_latest_source_reviews
from app.models.care import Evidence
from app.models.caregiver_access import CaregiverAccessGrant
from app.models.care_continuity import CareAssertion, EvidenceReviewRecord
from app.models.safety import SafetyEventModel
from app.services.assertion_currentness import load_current_assertion_ids

JOURNAL_PREFIX = "solenos_safety_incident_v1:"
VALID_CATEGORIES = {
    "fall_or_near_fall", "wandering_or_getting_lost",
    "mobility_or_transfer_change", "environmental_hazard",
    "supervision_or_left_alone", "injury_or_physical_harm",
    "other_unsafe_situation",
}
VALID_STATUSES = {"open", "under_review", "action_planned", "monitoring", "resolved", "dismissed"}
TRANSITIONS = {
    "open": {"under_review", "action_planned", "monitoring", "resolved", "dismissed"},
    "under_review": {"action_planned", "monitoring", "resolved", "dismissed", "open"},
    "action_planned": {"under_review", "monitoring", "resolved", "open"},
    "monitoring": {"under_review", "action_planned", "resolved", "open"},
    "resolved": {"open"},
    "dismissed": {"open"},
}


def _decode(event: SafetyEventModel) -> dict[str, Any] | None:
    if event.subject_type != "safety_incident" or not (event.description or "").startswith(JOURNAL_PREFIX):
        return None
    try:
        value = json.loads(event.description[len(JOURNAL_PREFIX):])
    except (TypeError, ValueError):
        return None
    if not isinstance(value, dict):
        return None
    action = value.get("action")
    expected_event_type = {
        "created": SafetyEventType.ESCALATION_CREATED,
        "status_changed": (
            SafetyEventType.ESCALATION_RESOLVED
            if value.get("status") in {"resolved", "dismissed"}
            else SafetyEventType.HUMAN_REVIEW_REQUESTED
        ),
        "hazard_mitigation_recorded": SafetyEventType.HUMAN_REVIEW_REQUESTED,
        "residual_risk_review_recorded": SafetyEventType.HUMAN_REVIEW_REQUESTED,
        "supervision_review_recorded": SafetyEventType.HUMAN_REVIEW_REQUESTED,
        "assignment_changed": SafetyEventType.HUMAN_REVIEW_REQUESTED,
        "evidence_linked": SafetyEventType.HUMAN_REVIEW_REQUESTED,
        "follow_up_recorded": SafetyEventType.HUMAN_REVIEW_REQUESTED,
        "follow_up_status_changed": SafetyEventType.HUMAN_REVIEW_REQUESTED,
        "follow_up_reassigned": SafetyEventType.HUMAN_REVIEW_REQUESTED,
    }.get(action)
    if expected_event_type is None or event.event_type != expected_event_type:
        return None
    if action == "created":
        if (
            value.get("category") not in VALID_CATEGORIES
            or not isinstance(value.get("summary"), str)
            or not value["summary"].strip()
            or len(value["summary"]) > 2000
        ):
            return None
        recorder_label = value.get("created_by_label")
        if recorder_label is not None and (
            not isinstance(recorder_label, str) or len(recorder_label) > 200
        ):
            return None
        reporter_label = value.get("reported_by_label")
        reporter_id = value.get("reported_by_caregiver_id")
        if reporter_label is not None and (
            not isinstance(reporter_label, str) or len(reporter_label) > 200
        ):
            return None
        if reporter_id is not None and (
            not isinstance(reporter_id, str) or not reporter_id.strip()
        ):
            return None
        source_ids = value.get("evidence_ids", [])
        if (
            not isinstance(source_ids, list)
            or any(not isinstance(item, str) or not item for item in source_ids)
            or len(set(source_ids)) != len(source_ids)
        ):
            return None
    elif action == "status_changed":
        if value.get("status") not in VALID_STATUSES:
            return None
        note = value.get("resolution_note")
        if value.get("status") in {"resolved", "dismissed"} and (not isinstance(note, str) or not note.strip()):
            return None
        if note is not None and (not isinstance(note, str) or len(note) > 2000):
            return None
    elif action == "hazard_mitigation_recorded":
        mitigation = value.get("mitigation")
        if not isinstance(mitigation, dict) or mitigation.get("status") not in {
            "planned", "in_progress", "reported_complete", "verified_complete", "not_effective"
        } or (
            not isinstance(mitigation.get("action_taken"), str)
            or not mitigation["action_taken"].strip()
            or len(mitigation["action_taken"]) > 2000
        ):
            return None
        verification_ids = mitigation.get("verification_evidence_ids", [])
        if (
            not isinstance(verification_ids, list)
            or any(not isinstance(item, str) or not item for item in verification_ids)
            or len(set(verification_ids)) != len(verification_ids)
        ):
            return None
        verification_note = mitigation.get("verification_note")
        if verification_note is not None and (not isinstance(verification_note, str) or len(verification_note) > 2000):
            return None
        if mitigation.get("status") == "verified_complete" and (
            not verification_ids or not str(verification_note or "").strip()
        ):
            return None
    elif action == "residual_risk_review_recorded":
        review = value.get("review")
        if not isinstance(review, dict) or review.get("outcome") not in {"risk_persists", "risk_reduced", "no_current_hazard_observed", "unable_to_assess"}:
            return None
        if not isinstance(review.get("review_note"), str) or not review["review_note"].strip() or len(review["review_note"]) > 2000:
            return None
        if not isinstance(review.get("reviewed_by_caregiver_id"), str) or not review["reviewed_by_caregiver_id"].strip():
            return None
        if review.get("risk_automatically_cleared") is not False:
            return None
        review_ids = review.get("evidence_ids")
        if not isinstance(review_ids, list) or not review_ids or len(review_ids) > 100 or any(not isinstance(item, str) or not item for item in review_ids) or len(set(review_ids)) != len(review_ids):
            return None
        start_raw, end_raw = review.get("observation_window_start"), review.get("observation_window_end")
        if bool(start_raw) != bool(end_raw):
            return None
        if start_raw:
            start, end = _parse_aware_timestamp(start_raw), _parse_aware_timestamp(end_raw)
            if start is None or end is None or end <= start or (end - start).total_seconds() > 31 * 86400:
                return None
    elif action == "supervision_review_recorded":
        review = value.get("review")
        if not isinstance(review, dict):
            return None
        if review.get("review_id") is not None and not isinstance(review.get("review_id"), str):
            return None
        if review.get("supersedes_review_id") is not None and not isinstance(review.get("supersedes_review_id"), str):
            return None
        if review.get("reported_by_label") is not None and (
            not isinstance(review.get("reported_by_label"), str) or len(review.get("reported_by_label")) > 200
        ):
            return None
        if review.get("supervision_need") not in {
            "independent", "periodic_check_ins", "continuous_presence", "unknown"
        } or review.get("coverage_status") not in {
            "confirmed", "unconfirmed", "gap", "unknown"
        } or review.get("left_alone_outcome") not in {
            "no_concern_reported", "concern_reported", "unsafe_situation_reported", "unknown"
        }:
            return None
        start_raw, end_raw = review.get("coverage_window_start"), review.get("coverage_window_end")
        if bool(start_raw) != bool(end_raw):
            return None
        if start_raw:
            start, end = _parse_aware_timestamp(start_raw), _parse_aware_timestamp(end_raw)
            if start is None or end is None or end <= start or (end - start).total_seconds() > 31 * 24 * 60 * 60:
                return None
        review_evidence = review.get("evidence_ids", [])
        if (
            not isinstance(review_evidence, list)
            or any(not isinstance(item, str) or not item for item in review_evidence)
            or len(set(review_evidence)) != len(review_evidence)
        ):
            return None
    elif action == "assignment_changed":
        assigned_to = value.get("assigned_to")
        if assigned_to is not None and not isinstance(assigned_to, str):
            return None
    elif action == "evidence_linked":
        linked_ids = value.get("evidence_ids")
        if (
            not isinstance(linked_ids, list)
            or any(not isinstance(item, str) or not item for item in linked_ids)
            or len(set(linked_ids)) != len(linked_ids)
        ):
            return None
    elif action == "follow_up_recorded":
        follow_up = value.get("follow_up")
        if not isinstance(follow_up, dict) or not isinstance(follow_up.get("follow_up_id"), str):
            return None
        if follow_up.get("status") not in {"awaiting_acceptance", "unassigned"}:
            return None
        related_review_id = follow_up.get("related_supervision_review_id")
        if related_review_id is not None and (
            not isinstance(related_review_id, str) or not related_review_id.strip()
        ):
            return None
        if (
            not isinstance(follow_up.get("next_step"), str)
            or not follow_up["next_step"].strip()
            or len(follow_up["next_step"]) > 1200
        ):
            return None
        assigned_to = follow_up.get("assigned_to")
        if assigned_to is not None and (not isinstance(assigned_to, str) or not assigned_to.strip()):
            return None
        if not isinstance(follow_up.get("created_by_caregiver_id"), str):
            return None
        if bool(assigned_to) != (follow_up.get("status") == "awaiting_acceptance"):
            return None
        if follow_up.get("due_at") and (
            not isinstance(follow_up.get("due_at"), str)
            or _parse_aware_timestamp(follow_up.get("due_at")) is None
        ):
            return None
        follow_up_evidence = follow_up.get("evidence_ids", [])
        if (
            not isinstance(follow_up_evidence, list)
            or any(not isinstance(item, str) or not item for item in follow_up_evidence)
        ):
            return None
        if len(set(follow_up_evidence)) != len(follow_up_evidence):
            return None
    elif action == "follow_up_status_changed":
        if (
            not isinstance(value.get("follow_up_id"), str)
            or not value["follow_up_id"].strip()
            or value.get("status") not in {
                "accepted", "in_progress", "completed", "blocked", "cancelled"
            }
        ):
            return None
        if not isinstance(value.get("updated_by_caregiver_id"), str) or not value["updated_by_caregiver_id"].strip():
            return None
        status_note = value.get("status_note")
        if status_note is not None and (not isinstance(status_note, str) or len(status_note) > 2000):
            return None
        if value.get("status") in {"completed", "blocked", "cancelled"} and not str(status_note or "").strip():
            return None
    elif action == "follow_up_reassigned":
        if (
            not isinstance(value.get("follow_up_id"), str) or not value["follow_up_id"].strip()
            or not isinstance(value.get("assigned_to"), str) or not value["assigned_to"].strip()
            or not isinstance(value.get("assignment_note"), str) or not value["assignment_note"].strip()
            or len(value["assignment_note"]) > 1000
            or not isinstance(value.get("updated_by_caregiver_id"), str)
        ):
            return None
    return value


def list_incidents(db: Session, person_id: str, *, include_closed: bool = True) -> list[dict[str, Any]]:
    rows = (
        db.query(SafetyEventModel)
        .filter(SafetyEventModel.person_id == person_id, SafetyEventModel.subject_type == "safety_incident")
        .order_by(SafetyEventModel.timestamp.asc(), SafetyEventModel.id.asc())
        .all()
    )
    projections: dict[str, dict[str, Any]] = {}
    integrity_warnings: dict[str, list[dict[str, Any]]] = {}
    for event in rows:
        incident_id = str(event.subject_id or "")
        if not incident_id:
            continue
        payload = _decode(event)
        if not payload:
            integrity_warnings.setdefault(incident_id, []).append({
                "action": "journal_integrity_warning",
                "at": event.timestamp.isoformat() if event.timestamp else None,
                "caregiver_id": None,
                "details": {
                    "event_id": str(event.id),
                    "event_type": str(event.event_type),
                    "reason": "event_payload_or_type_failed_validation",
                },
            })
            continue
        projection = projections.get(incident_id)
        if payload.get("action") == "created":
            if projection is not None:
                integrity_warnings.setdefault(incident_id, []).append({
                    "action": "journal_integrity_warning",
                    "at": event.timestamp.isoformat() if event.timestamp else None,
                    "caregiver_id": event.created_by_caregiver_id,
                    "details": {
                        "event_id": str(event.id),
                        "event_type": str(event.event_type),
                        "reason": "duplicate_incident_creation_event",
                    },
                })
                continue
            projection = {
                "id": incident_id, "person_id": person_id,
                "category": payload["category"], "summary": payload["summary"],
                "event_occurred_at": payload.get("event_occurred_at"),
                "event_time_precision": payload.get("event_time_precision", "unknown"),
                "base_evidence_ids": list(payload.get("evidence_ids", [])),
                "manual_evidence_ids": [],
                "evidence_ids": list(payload.get("evidence_ids", [])),
                "status": "open", "resolution_note": None,
                "hazard_mitigation": None, "residual_risk_reviews": [], "assigned_to": None,
                "assignment_note": None,
                "supervision_reviews": [],
                "follow_ups": [],
                "created_at": event.timestamp.isoformat() if event.timestamp else None,
                "updated_at": event.timestamp.isoformat() if event.timestamp else None,
                "created_by_caregiver_id": event.created_by_caregiver_id,
                "recorded_by_caregiver_id": event.created_by_caregiver_id,
                "created_by_label": payload.get("created_by_label"),
                "reported_by_caregiver_id": payload.get("reported_by_caregiver_id"),
                "reported_by_label": payload.get("reported_by_label"),
                "history": [],
            }
            projections[incident_id] = projection
        elif projection is None:
            integrity_warnings.setdefault(incident_id, []).append({
                "action": "journal_integrity_warning",
                "at": event.timestamp.isoformat() if event.timestamp else None,
                "caregiver_id": event.created_by_caregiver_id,
                "details": {
                    "event_id": str(event.id),
                    "event_type": str(event.event_type),
                    "reason": "orphan_update_without_valid_creation_event",
                },
            })
            continue
        if projection is None:
            continue
        action = payload.get("action")
        if action != "created":
            if action == "status_changed":
                projection["status"] = payload["status"]
                projection["resolution_note"] = payload.get("resolution_note")
            elif action == "hazard_mitigation_recorded":
                projection["hazard_mitigation"] = payload["mitigation"]
            elif action == "residual_risk_review_recorded":
                projection["residual_risk_reviews"].append(payload["review"])
            elif action == "supervision_review_recorded":
                review = payload["review"]
                projection["supervision_reviews"].append(review)
            elif action == "assignment_changed":
                projection["assigned_to"] = payload.get("assigned_to")
                projection["assignment_note"] = payload.get("assignment_note")
            elif action == "evidence_linked":
                projection["manual_evidence_ids"] = sorted(
                    set(projection["manual_evidence_ids"]) | set(payload.get("evidence_ids", []))
                )
            elif action == "follow_up_recorded":
                projection["follow_ups"].append(payload["follow_up"])
            elif action == "follow_up_status_changed":
                for follow_up in projection["follow_ups"]:
                    if follow_up.get("follow_up_id") == payload["follow_up_id"]:
                        follow_up["status"] = payload["status"]
                        follow_up["status_note"] = payload.get("status_note")
                        follow_up["updated_by_caregiver_id"] = payload.get("updated_by_caregiver_id")
                        follow_up["updated_at"] = event.timestamp.isoformat() if event.timestamp else None
                        break
            elif action == "follow_up_reassigned":
                for follow_up in projection["follow_ups"]:
                    if follow_up.get("follow_up_id") == payload["follow_up_id"]:
                        follow_up["assigned_to"] = payload["assigned_to"]
                        follow_up["status"] = "awaiting_acceptance"
                        follow_up["assignment_note"] = payload["assignment_note"]
                        follow_up["updated_by_caregiver_id"] = payload.get("updated_by_caregiver_id")
                        follow_up["updated_at"] = event.timestamp.isoformat() if event.timestamp else None
                        break
            projection["updated_at"] = event.timestamp.isoformat() if event.timestamp else None
        projection["history"].append({
            "action": action, "at": event.timestamp.isoformat() if event.timestamp else None,
            "caregiver_id": event.created_by_caregiver_id,
            "details": {k: v for k, v in payload.items() if k != "action"},
        })
    for incident_id, warnings in integrity_warnings.items():
        projection = projections.get(incident_id)
        if projection is None:
            ordered_warnings = sorted(warnings, key=lambda item: item.get("at") or "")
            projections[incident_id] = {
                "id": incident_id,
                "person_id": person_id,
                "category": "unknown",
                "summary": "A safety record could not be fully read. Review its history before relying on it.",
                "event_occurred_at": None,
                "event_time_precision": "unknown",
                "base_evidence_ids": [],
                "manual_evidence_ids": [],
                "evidence_ids": [],
                "status": "under_review",
                "resolution_note": None,
                "hazard_mitigation": None,
                "assigned_to": None,
                "assignment_note": None,
                "supervision_reviews": [],
                "follow_ups": [],
                "created_at": ordered_warnings[0].get("at"),
                "updated_at": ordered_warnings[-1].get("at"),
                "created_by_caregiver_id": None,
                "created_by_label": None,
                "history": ordered_warnings,
                "journal_integrity_status": "review_required",
                "journal_integrity_warning_count": len(ordered_warnings),
            }
        else:
            projection["journal_integrity_status"] = "review_required"
            projection["journal_integrity_warning_count"] = len(warnings)
            projection["history"].extend(warnings)
            latest_warning_at = max((item.get("at") or "" for item in warnings), default="")
            if latest_warning_at > (projection.get("updated_at") or ""):
                projection["updated_at"] = latest_warning_at

    result = list(projections.values())
    for item in result:
        item.setdefault("journal_integrity_status", "current")
        item.setdefault("journal_integrity_warning_count", 0)
        item["history"].sort(
            key=lambda entry: (
                entry.get("at") or "",
                str((entry.get("details") or {}).get("event_id") or ""),
            )
        )
        reviews = list(item.get("supervision_reviews") or [])
        superseded_review_ids = {
            review.get("supersedes_review_id")
            for review in reviews if review.get("supersedes_review_id")
        }
        current_reviews = [
            review for review in reviews
            if not review.get("review_id") or review.get("review_id") not in superseded_review_ids
        ]
        mitigation = item.get("hazard_mitigation") or {}
        effective_evidence_ids = set(item.get("base_evidence_ids") or [])
        effective_evidence_ids.update(item.get("manual_evidence_ids") or [])
        effective_evidence_ids.update(mitigation.get("verification_evidence_ids") or [])
        for review in current_reviews:
            effective_evidence_ids.update(review.get("evidence_ids") or [])
        for residual_review in item.get("residual_risk_reviews") or []:
            effective_evidence_ids.update(residual_review.get("evidence_ids") or [])
        for follow_up in item.get("follow_ups") or []:
            effective_evidence_ids.update(follow_up.get("evidence_ids") or [])
        item["evidence_ids"] = sorted(effective_evidence_ids)
        item["current_supervision_reviews"] = current_reviews
    assigned_follow_up_owner_ids = {
        str(follow_up.get("assigned_to"))
        for item in result for follow_up in (item.get("follow_ups") or [])
        if follow_up.get("assigned_to")
    }
    eligible_follow_up_owner_ids = set()
    if assigned_follow_up_owner_ids:
        grants = db.query(CaregiverAccessGrant).filter(
            CaregiverAccessGrant.person_id == person_id,
            CaregiverAccessGrant.caregiver_id.in_(sorted(assigned_follow_up_owner_ids)),
            CaregiverAccessGrant.status == "active",
            CaregiverAccessGrant.revoked_at.is_(None),
            CaregiverAccessGrant.access_scope == "full_record",
        ).all()
        eligible_follow_up_owner_ids = {
            str(grant.caregiver_id) for grant in grants
            if "manage_handoffs" in (grant.permissions or [])
        }
    for item in result:
        for follow_up in item.get("follow_ups") or []:
            owner_id = follow_up.get("assigned_to")
            follow_up["owner_access_status"] = (
                "unassigned" if not owner_id
                else "active" if str(owner_id) in eligible_follow_up_owner_ids
                else "inactive_or_ineligible"
            )
    all_evidence_ids = sorted({
        evidence_id for item in result for evidence_id in item["evidence_ids"]
    })
    evidence_rows = []
    if all_evidence_ids:
        evidence_rows = db.query(Evidence).filter(
            Evidence.person_id == person_id,
            Evidence.id.in_(all_evidence_ids),
        ).all()
    evidence_by_id = {str(row.id): row for row in evidence_rows}
    review_rows = (
        db.query(EvidenceReviewRecord)
        .filter(
            EvidenceReviewRecord.person_id == person_id,
            EvidenceReviewRecord.evidence_id.in_(all_evidence_ids),
        )
        .all()
        if all_evidence_ids else []
    )
    blocked_sources = blocked_by_latest_source_reviews(review_rows, all_evidence_ids)
    verified_hazard_evidence_ids = {
        str(evidence_id)
        for item in result
        for evidence_id in ((item.get("hazard_mitigation") or {}).get("verification_evidence_ids") or [])
    }
    accepted_hazard_evidence_ids = set()
    accepted_assertion_lookup_truncated = False
    if verified_hazard_evidence_ids:
        current_assertion_ids, currentness_established = load_current_assertion_ids(db, person_id)
        if not currentness_established:
            accepted_assertion_lookup_truncated = True
        accepted_assertion_rows = db.query(CareAssertion.evidence_ids).filter(
            CareAssertion.person_id == person_id,
            CareAssertion.id.in_(sorted(current_assertion_ids)) if currentness_established else CareAssertion.id == "__no_current_assertions__",
            CareAssertion.assertion_status.in_(("accepted", "caregiver_reviewed")),
            CareAssertion.epistemic_state.in_(("reported", "observed", "verified")),
            CareAssertion.field.in_(("care_observation", "hazard_mitigation")),
            CareAssertion.subject_type.in_(("person", "environment", "home", "safety")),
        ).limit(5001).all()
        if len(accepted_assertion_rows) > 5000:
            accepted_assertion_lookup_truncated = True
        else:
            accepted_hazard_evidence_ids = {
                str(evidence_id)
                for row in accepted_assertion_rows
                for evidence_id in (row[0] or [])
                if evidence_id
            }
    for item in result:
        linked = []
        requires_review = False
        for evidence_id in item["evidence_ids"]:
            evidence = evidence_by_id.get(str(evidence_id))
            if evidence is None:
                state = "missing_or_not_accessible"
                requires_review = True
            else:
                status = str(evidence.evidence_status or "active").casefold()
                if status in RETIRED_EVIDENCE_STATUSES:
                    state = "retired_or_withdrawn"
                    requires_review = True
                elif str(evidence_id) in blocked_sources:
                    state = "blocked_by_source_review"
                    requires_review = True
                else:
                    state = status
            linked.append({"evidence_id": str(evidence_id), "state": state})
        mitigation = item.get("hazard_mitigation") or {}
        for verification_id in mitigation.get("verification_evidence_ids") or []:
            verification_id = str(verification_id)
            if accepted_assertion_lookup_truncated or verification_id not in accepted_hazard_evidence_ids:
                existing = next(
                    (source for source in linked if source["evidence_id"] == verification_id),
                    None,
                )
                if existing is None:
                    linked.append({
                        "evidence_id": verification_id,
                        "state": "not_in_current_accepted_care_record",
                    })
                elif existing["state"] not in {
                    "retired_or_withdrawn",
                    "missing_or_not_accessible",
                    "blocked_by_source_review",
                }:
                    existing["state"] = "not_in_current_accepted_care_record"
                requires_review = True
        item["linked_evidence"] = linked
        item["source_review_state"] = (
            "review_required" if requires_review
            else "linked_sources_current" if linked
            else "no_linked_source"
        )
        for follow_up in item.get("follow_ups") or []:
            follow_up_sources = []
            follow_up_requires_review = False
            for evidence_id in follow_up.get("evidence_ids") or []:
                evidence = evidence_by_id.get(str(evidence_id))
                if evidence is None:
                    state = "missing_or_not_accessible"
                    follow_up_requires_review = True
                else:
                    status = str(evidence.evidence_status or "active").casefold()
                    if status in RETIRED_EVIDENCE_STATUSES:
                        state = "retired_or_withdrawn"
                        follow_up_requires_review = True
                    elif str(evidence_id) in blocked_sources:
                        state = "blocked_by_source_review"
                        follow_up_requires_review = True
                    else:
                        state = status
                follow_up_sources.append({"evidence_id": str(evidence_id), "state": state})
            follow_up["linked_evidence"] = follow_up_sources
            follow_up["source_review_state"] = (
                "review_required" if follow_up_requires_review
                else "linked_sources_current" if follow_up_sources
                else "no_linked_source"
            )
        # Historical incident workflow is retained. Source withdrawal/correction
        # invalidates reliance, not the historical fact that the report was made.
    if not include_closed:
        result = [item for item in result if item["status"] not in {"resolved", "dismissed"}]
    return sorted(result, key=lambda item: item.get("updated_at") or "", reverse=True)


def append_incident_event(
    db: Session, *, person_id: str, caregiver_id: str, incident_id: str,
    payload: dict[str, Any], event_type: SafetyEventType,
    evidence_ids: list[str] | None = None,
) -> dict[str, Any]:
    encoded = JOURNAL_PREFIX + json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    timestamp = datetime.now(timezone.utc)
    latest_timestamp = (
        db.query(SafetyEventModel.timestamp)
        .filter(
            SafetyEventModel.person_id == person_id,
            SafetyEventModel.subject_type == "safety_incident",
            SafetyEventModel.subject_id == incident_id,
        )
        .order_by(SafetyEventModel.timestamp.desc(), SafetyEventModel.id.desc())
        .first()
    )
    if latest_timestamp and latest_timestamp[0]:
        previous = latest_timestamp[0]
        if previous.tzinfo is None:
            previous = previous.replace(tzinfo=timezone.utc)
        else:
            previous = previous.astimezone(timezone.utc)
        if timestamp <= previous:
            timestamp = previous + timedelta(microseconds=1)
    row = SafetyEventModel(
        id=str(uuid.uuid4()), event_type=event_type, person_id=person_id,
        subject_type="safety_incident", subject_id=incident_id,
        description=encoded, evidence_ids=evidence_ids or [],
        input_claims=[], violations=[], policy_references=["safety-incident-lifecycle.v1"],
        timestamp=timestamp, created_by_caregiver_id=caregiver_id,
    )
    db.add(row)
    db.flush()
    return row


def validate_incident_creation(payload: dict[str, Any]) -> dict[str, Any]:
    raw_category = payload.get("category")
    raw_summary = payload.get("summary")
    category = raw_category if isinstance(raw_category, str) else ""
    summary = raw_summary.strip() if isinstance(raw_summary, str) else ""
    if category not in VALID_CATEGORIES:
        raise ValueError("Unsupported safety incident category")
    if not summary or len(summary) > 2000:
        raise ValueError("A summary between 1 and 2000 characters is required")
    event_time = payload.get("event_occurred_at")
    precision = str(payload.get("event_time_precision") or ("unknown" if not event_time else "exact"))
    if precision not in {"exact", "approximate", "date_only", "unknown"}:
        raise ValueError("Invalid event time precision")
    if precision == "unknown" and event_time:
        raise ValueError("Unknown event time cannot include a timestamp")
    if precision != "unknown" and not event_time:
        raise ValueError("A stated event time precision requires an event time")
    if event_time:
        if len(str(event_time)) > 64:
            raise ValueError("Event time is invalid")
        try:
            if precision == "date_only":
                datetime.strptime(str(event_time), "%Y-%m-%d")
            else:
                datetime.fromisoformat(str(event_time).replace("Z", "+00:00"))
        except ValueError:
            raise ValueError("Event time must be a valid ISO 8601 date or timestamp")
    evidence_ids = payload.get("evidence_ids") or []
    if (
        not isinstance(evidence_ids, list)
        or len(evidence_ids) > 100
        or any(not isinstance(item, str) or not item for item in evidence_ids)
    ):
        raise ValueError("Evidence references must be a list of at most 100 IDs")
    if len(set(evidence_ids)) != len(evidence_ids):
        raise ValueError("Duplicate evidence references are not allowed")
    reporter_kind = payload.get("reporter_kind", "unsure")
    if reporter_kind not in {"self", "family_member", "healthcare_professional", "other", "unsure"}:
        raise ValueError("Choose a valid original reporter")
    reporter_label = payload.get("reporter_label")
    if reporter_label is not None and (
        not isinstance(reporter_label, str) or len(reporter_label) > 120
    ):
        raise ValueError("Reporter description must be 120 characters or fewer")
    return {
        "category": category, "summary": summary,
        "event_occurred_at": str(event_time) if event_time else None,
        "event_time_precision": precision, "evidence_ids": evidence_ids,
        "reporter_kind": reporter_kind,
        "reporter_label": reporter_label.strip() if isinstance(reporter_label, str) and reporter_label.strip() else None,
    }


def validate_status_change(current: str, payload: dict[str, Any]) -> dict[str, Any]:
    target = str(payload.get("status") or "")
    if target not in VALID_STATUSES or target not in TRANSITIONS.get(current, set()):
        raise ValueError("That incident status transition is not allowed")
    raw_note = payload.get("resolution_note")
    if raw_note is not None and not isinstance(raw_note, str):
        raise ValueError("The resolution note must be text")
    note = raw_note.strip() if isinstance(raw_note, str) else None
    note = note or None
    if target in {"resolved", "dismissed"} and not note:
        raise ValueError("A resolution or dismissal note is required")
    if note and len(note) > 2000:
        raise ValueError("The resolution note is too long")
    return {"action": "status_changed", "status": target, "resolution_note": note}


def build_incident_recurrence(incidents: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Summarize caregiver incident reports without using recorded time as event time."""
    grouped: dict[str, list[dict[str, Any]]] = {}
    for incident in incidents:
        category = incident.get("category")
        if category not in VALID_CATEGORIES:
            continue
        precision = incident.get("event_time_precision") or "unknown"
        raw_event_time = incident.get("event_occurred_at")
        event_date = None
        if precision == "date_only" and raw_event_time:
            try:
                event_date = datetime.strptime(str(raw_event_time), "%Y-%m-%d").date().isoformat()
            except ValueError:
                event_date = None
        elif precision == "exact" and raw_event_time:
            occurred = _parse_aware_timestamp(raw_event_time)
            event_date = occurred.date().isoformat() if occurred else None
        grouped.setdefault(category, []).append({
            "incident_id": incident["id"],
            "summary": incident.get("summary"),
            "reported_by_caregiver_id": incident.get("reported_by_caregiver_id"),
            "reported_by_label": incident.get("reported_by_label"),
            "recorded_at": incident.get("created_at"),
            "event_date": event_date,
            "event_time_precision": precision,
            "status": incident.get("status"),
            "source_review_state": incident.get("source_review_state", "unknown"),
            "journal_integrity_status": incident.get("journal_integrity_status", "unknown"),
        })

    patterns = []
    for category, records in sorted(grouped.items()):
        records.sort(
            key=lambda item: (
                item["event_date"] is not None,
                item["event_date"] or "",
                item["incident_id"],
            ),
            reverse=True,
        )
        event_days = sorted({item["event_date"] for item in records if item["event_date"]})
        active_count = sum(item["status"] not in {"resolved", "dismissed"} for item in records)
        patterns.append({
            "category": category,
            "incident_count": len(records),
            "active_incident_count": active_count,
            "unresolved_incident_count": sum(
                item["status"] in {"open", "under_review", "action_planned"}
                for item in records
            ),
            "distinct_event_days": len(event_days),
            "first_event_date": event_days[0] if event_days else None,
            "latest_event_date": event_days[-1] if event_days else None,
            "event_date_unknown_count": sum(item["event_date"] is None for item in records),
            "recurrence_status": (
                "repeated_on_distinct_days" if len(event_days) >= 2
                else "single_observed_day" if len(event_days) == 1
                else "event_time_unknown"
            ),
            "caregiver_review_required": any(
                item["source_review_state"] == "review_required"
                or item["journal_integrity_status"] != "current"
                for item in records
            ),
            "records": records[:100],
            "records_truncated": len(records) > 100,
            "recorded_time_used_as_event_time": False,
        })
    return patterns


def incident_follow_up_resolution_block_reason(incident: dict[str, Any]) -> str | None:
    open_follow_ups = [
        item for item in (incident.get("follow_ups") or [])
        if item.get("status") not in {"completed", "cancelled"}
    ]
    if open_follow_ups:
        return (
            f"{len(open_follow_ups)} safety follow-up(s) are still open. "
            "Complete or cancel each follow-up before resolving or dismissing the incident."
        )
    return None


def follow_up_source_block_reason(follow_up: dict[str, Any]) -> str | None:
    if follow_up.get("source_review_state") == "review_required":
        return "The evidence supporting this follow-up needs review before it can be accepted, started, or completed"
    return None


def hazard_resolution_block_reason(incident: dict[str, Any]) -> str | None:
    mitigation = incident.get("hazard_mitigation") or {}
    if mitigation.get("status") != "verified_complete":
        return "An environmental hazard requires verified mitigation before it can be resolved"
    if not mitigation.get("verification_evidence_ids"):
        return "Hazard verification must retain linked evidence before resolution"
    if incident.get("source_review_state") != "linked_sources_current":
        return "Hazard verification sources need review before this incident can be resolved"
    return None


def incident_resolution_block_reason(incident: dict[str, Any]) -> str | None:
    if incident.get("journal_integrity_status") == "review_required":
        return "This safety history needs an integrity review before the incident can be resolved"
    if incident.get("source_review_state") == "review_required":
        return "Linked safety evidence needs review before the incident can be resolved"
    follow_up_reason = incident_follow_up_resolution_block_reason(incident)
    if follow_up_reason:
        return follow_up_reason

    if "current_supervision_reviews" in incident:
        supervision_reviews = list(incident.get("current_supervision_reviews") or [])
    else:
        raw_supervision_reviews = list(incident.get("supervision_reviews") or [])
        superseded_review_ids = {
            item.get("supersedes_review_id")
            for item in raw_supervision_reviews if item.get("supersedes_review_id")
        }
        supervision_reviews = [
            item for item in raw_supervision_reviews
            if not item.get("review_id") or item.get("review_id") not in superseded_review_ids
        ]
    if _supervision_report_variances(supervision_reviews):
        return (
            "Caregiver reports differ for an overlapping supervision period. "
            "Correct or reconcile the reports before resolving this incident."
        )
    supervision_gaps = [
        item for item in supervision_reviews
        if item.get("coverage_status") == "gap"
        or item.get("left_alone_outcome") == "unsafe_situation_reported"
    ]
    follow_ups = list(incident.get("follow_ups") or [])
    for review in supervision_gaps:
        review_id = review.get("review_id")
        if not review_id or not any(
            item.get("related_supervision_review_id") == review_id
            and item.get("status") == "completed"
            for item in follow_ups
        ):
            return (
                "A reported supervision gap still needs a completed follow-up "
                "linked to that specific report before the incident can be resolved."
            )

    if incident.get("category") == "environmental_hazard":
        return hazard_resolution_block_reason(incident)
    return None




def validate_residual_risk_review(payload: dict[str, Any], caregiver_id: str) -> dict[str, Any]:
    """Record a bounded human reassessment; mitigation completion never implies risk removal."""
    outcome = payload.get("outcome")
    allowed = {"risk_persists", "risk_reduced", "no_current_hazard_observed", "unable_to_assess"}
    if outcome not in allowed:
        raise ValueError("Choose a supported residual-risk review outcome")
    note = payload.get("review_note")
    note = note.strip() if isinstance(note, str) else ""
    if not note or len(note) > 2000:
        raise ValueError("A review note between 1 and 2000 characters is required")
    evidence_ids = payload.get("evidence_ids") or []
    if not isinstance(evidence_ids, list) or not evidence_ids or len(evidence_ids) > 100:
        raise ValueError("Link 1 to 100 evidence records for a residual-risk review")
    if any(not isinstance(item, str) or not item for item in evidence_ids) or len(set(evidence_ids)) != len(evidence_ids):
        raise ValueError("Residual-risk evidence IDs must be unique non-empty strings")
    start_raw, end_raw = payload.get("observation_window_start"), payload.get("observation_window_end")
    if bool(start_raw) != bool(end_raw):
        raise ValueError("Provide both observation-window boundaries or neither")
    if start_raw:
        start, end = _parse_aware_timestamp(start_raw), _parse_aware_timestamp(end_raw)
        if start is None or end is None or end <= start or (end - start).total_seconds() > 31 * 86400:
            raise ValueError("The observation window must be valid, ordered, and no longer than 31 days")
    return {"action": "residual_risk_review_recorded", "review": {
        "outcome": outcome, "review_note": note, "evidence_ids": evidence_ids,
        "observation_window_start": start_raw, "observation_window_end": end_raw,
        "reviewed_by_caregiver_id": caregiver_id,
        "reviewed_at": datetime.now(timezone.utc).isoformat(),
        "risk_automatically_cleared": False,
    }}


def validate_hazard_mitigation(payload: dict[str, Any]) -> dict[str, Any]:
    raw_action = payload.get("action_taken")
    action = raw_action.strip() if isinstance(raw_action, str) else ""
    status = str(payload.get("status") or "")
    if not action or len(action) > 2000:
        raise ValueError("Describe the mitigation action (up to 2000 characters)")
    if status not in {"planned", "in_progress", "reported_complete", "verified_complete", "not_effective"}:
        raise ValueError("Invalid mitigation status")
    raw_verifier_note = payload.get("verification_note")
    if raw_verifier_note is not None and not isinstance(raw_verifier_note, str):
        raise ValueError("The verification note must be text")
    verifier_note = raw_verifier_note.strip() if isinstance(raw_verifier_note, str) else None
    verifier_note = verifier_note or None
    evidence_ids = payload.get("evidence_ids") or []
    if not isinstance(evidence_ids, list) or len(evidence_ids) > 100:
        raise ValueError("Verification evidence must be a list of at most 100 IDs")
    if any(not isinstance(value, str) or not value for value in evidence_ids):
        raise ValueError("Verification evidence must contain unique IDs")
    if len(set(evidence_ids)) != len(evidence_ids):
        raise ValueError("Verification evidence must contain unique IDs")
    if status == "verified_complete" and (not verifier_note or not evidence_ids):
        raise ValueError("A verification note and linked evidence are required before marking mitigation verified")
    return {
        "action": "hazard_mitigation_recorded",
        "mitigation": {
            "action_taken": action, "status": status,
            "verification_note": verifier_note,
            "verification_evidence_ids": evidence_ids,
            "verified_by_caregiver_id": payload.get("verified_by_caregiver_id"),
            "recorded_at": datetime.now(timezone.utc).isoformat(),
        },
    }


def lock_incident_journal(db: Session, person_id: str, incident_id: str) -> bool:
    """Serialize concurrent updates against the latest journal row on PostgreSQL."""
    row = (
        db.query(SafetyEventModel.id)
        .filter(
            SafetyEventModel.person_id == person_id,
            SafetyEventModel.subject_type == "safety_incident",
            SafetyEventModel.subject_id == incident_id,
        )
        .order_by(SafetyEventModel.timestamp.desc(), SafetyEventModel.id.desc())
        .with_for_update()
        .first()
    )
    return row is not None


SUPPORT_REVIEW_CATEGORIES = {
    "fall_or_near_fall", "wandering_or_getting_lost",
    "mobility_or_transfer_change", "supervision_or_left_alone",
    "environmental_hazard", "injury_or_physical_harm",
}


def _parse_aware_timestamp(value: Any) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    if parsed.tzinfo is None:
        return None
    return parsed.astimezone(timezone.utc)


def _supervision_report_variances(reviews: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Find disagreements only across overlapping or explicitly matching report windows."""
    comparable = []
    for review in reviews:
        start = _parse_aware_timestamp(review.get("coverage_window_start"))
        end = _parse_aware_timestamp(review.get("coverage_window_end"))
        if start and end and end > start:
            comparable.append(("window", start, end, None, review))
            continue

        precision = review.get("event_time_precision")
        raw_event_time = review.get("event_occurred_at")
        if precision == "exact":
            point = _parse_aware_timestamp(raw_event_time)
            if point:
                comparable.append(("point", point, point + timedelta(microseconds=1), None, review))
        elif precision == "date_only" and raw_event_time:
            try:
                event_date = datetime.strptime(str(raw_event_time), "%Y-%m-%d").date()
                comparable.append(("date_only", None, None, event_date, review))
            except ValueError:
                continue

    variances = []
    fields = ("supervision_need", "coverage_status", "left_alone_outcome")
    seen = set()
    for index, (kind_a, start_a, end_a, date_a, first) in enumerate(comparable):
        for kind_b, start_b, end_b, date_b, second in comparable[index + 1:]:
            reporter_a = first.get("reported_by_caregiver_id")
            reporter_b = second.get("reported_by_caregiver_id")
            if not reporter_a or not reporter_b:
                continue

            if kind_a == "date_only" or kind_b == "date_only":
                if kind_a != "date_only" or kind_b != "date_only" or date_a != date_b:
                    continue
                overlap_start = overlap_end = date_a.isoformat()
                comparison_basis = "same_reported_event_date"
            else:
                overlap_start_dt = max(start_a, start_b)
                overlap_end_dt = min(end_a, end_b)
                if overlap_end_dt <= overlap_start_dt:
                    continue
                overlap_start = overlap_start_dt.isoformat()
                overlap_end = overlap_end_dt.isoformat()
                if kind_a == "window" and kind_b == "window":
                    comparison_basis = "overlapping_coverage_windows"
                elif kind_a == "point" and kind_b == "point":
                    comparison_basis = "same_explicit_event_time"
                else:
                    comparison_basis = "event_time_within_coverage_window"

            differences = {}
            for field in fields:
                value_a, value_b = first.get(field), second.get(field)
                if (
                    value_a not in {None, "unknown"}
                    and value_b not in {None, "unknown"}
                    and value_a != value_b
                ):
                    differences[field] = [
                        {
                            "caregiver_id": reporter_a,
                            "reporter_label": first.get("reported_by_label"),
                            "reported_value": value_a,
                            "context": first.get("context"),
                            "event_occurred_at": first.get("event_occurred_at"),
                            "coverage_window_start": first.get("coverage_window_start"),
                            "coverage_window_end": first.get("coverage_window_end"),
                        },
                        {
                            "caregiver_id": reporter_b,
                            "reporter_label": second.get("reported_by_label"),
                            "reported_value": value_b,
                            "context": second.get("context"),
                            "event_occurred_at": second.get("event_occurred_at"),
                            "coverage_window_start": second.get("coverage_window_start"),
                            "coverage_window_end": second.get("coverage_window_end"),
                        },
                    ]
            if not differences:
                continue
            review_ids = sorted(
                str(item) for item in (first.get("review_id"), second.get("review_id")) if item
            )
            key = (
                min(str(reporter_a), str(reporter_b)),
                max(str(reporter_a), str(reporter_b)),
                overlap_start,
                overlap_end,
                tuple(sorted(differences)),
            )
            if key in seen:
                continue
            seen.add(key)
            variances.append({
                "overlap_start": overlap_start,
                "overlap_end": overlap_end,
                "comparison_basis": comparison_basis,
                "review_ids": review_ids,
                "status": "caregiver_reports_differ_review_required",
                "differences": differences,
                "automatic_winner_selected": False,
                "care_plan_changed": False,
            })
    return variances

def build_incident_downstream_signals(incidents: list[dict[str, Any]]) -> dict[str, Any]:
    """Produce review candidates for Adaptation/Coordination; never apply changes."""
    support_reviews = []
    coordination_reviews = []
    supervision_report_variances = []
    for incident in incidents:
        active = incident.get("status") not in {"resolved", "dismissed"}
        if not active:
            continue
        evidence_ids = list(incident.get("evidence_ids") or [])
        source_review_state = incident.get("source_review_state", "unknown")
        if "current_supervision_reviews" in incident:
            current_supervision_reviews = list(incident.get("current_supervision_reviews") or [])
        else:
            raw_supervision_reviews = list(incident.get("supervision_reviews") or [])
            superseded_review_ids = {
                item.get("supersedes_review_id")
                for item in raw_supervision_reviews if item.get("supersedes_review_id")
            }
            current_supervision_reviews = [
                item for item in raw_supervision_reviews
                if not item.get("review_id") or item.get("review_id") not in superseded_review_ids
            ]
        supervision_report_variances.extend([
            {"incident_id": incident["id"], **item}
            for item in _supervision_report_variances(current_supervision_reviews)
        ])
        latest_supervision = current_supervision_reviews[-1] if current_supervision_reviews else None
        supervision_gap_reports = [
            item for item in current_supervision_reviews
            if item.get("coverage_status") == "gap"
            or item.get("left_alone_outcome") == "unsafe_situation_reported"
        ]
        supervision_gap = bool(supervision_gap_reports)
        if incident.get("category") in SUPPORT_REVIEW_CATEGORIES or supervision_gap:
            support_reviews.append({
                "incident_id": incident["id"],
                "category": incident["category"],
                "incident_status": incident["status"],
                "reason": (
                    "A reported change may affect the level or type of support needed; "
                    "a caregiver must review the underlying report."
                ),
                "evidence_ids": evidence_ids,
                "source_review_state": source_review_state,
                "latest_supervision_review": latest_supervision,
                "reported_supervision_gaps": supervision_gap_reports,
                "review_required": True,
                "support_requirement_changed": False,
                "automatic_support_change_applied": False,
            })
        residual_reviews = list(incident.get("residual_risk_reviews") or [])
        latest_residual_review = residual_reviews[-1] if residual_reviews else None
        residual_review_evidence_ids = sorted({
            str(evidence_id)
            for review in residual_reviews
            for evidence_id in (review.get("evidence_ids") or [])
            if evidence_id
        })
        if latest_residual_review and incident.get("category") == "environmental_hazard":
            existing_support_review = next(
                (candidate for candidate in support_reviews if candidate.get("incident_id") == incident["id"]),
                None,
            )
            if existing_support_review is None:
                existing_support_review = {
                    "incident_id": incident["id"],
                    "category": incident["category"],
                    "incident_status": incident["status"],
                    "reason": "A caregiver has recorded a residual-risk reassessment after mitigation; review the observation and current evidence before changing support.",
                    "source_review_state": source_review_state,
                    "review_required": True,
                    "support_requirement_changed": False,
                    "automatic_support_change_applied": False,
                }
                support_reviews.append(existing_support_review)
            existing_support_review["evidence_ids"] = sorted(set(existing_support_review.get("evidence_ids") or []) | set(residual_review_evidence_ids))
            existing_support_review["latest_residual_risk_review"] = latest_residual_review
            existing_support_review["review_required"] = True
            existing_support_review["support_requirement_changed"] = False
            existing_support_review["automatic_support_change_applied"] = False
        follow_ups = list(incident.get("follow_ups") or [])
        open_follow_ups = [
            item for item in follow_ups
            if item.get("status") not in {"completed", "cancelled"}
        ]
        coordination_reviews.append({
            "incident_id": incident["id"],
            "category": incident["category"],
            "incident_status": incident["status"],
            "journal_integrity_status": incident.get("journal_integrity_status", "current"),
            "journal_integrity_warning_count": incident.get("journal_integrity_warning_count", 0),
            "evidence_ids": evidence_ids,
            "source_review_state": source_review_state,
            "follow_ups": follow_ups,
            "open_follow_up_count": len(open_follow_ups),
            "awaiting_follow_up_acceptance_count": sum(
                1 for item in open_follow_ups if item.get("status") == "awaiting_acceptance"
            ),
            "blocked_follow_up_count": sum(
                1 for item in open_follow_ups if item.get("status") == "blocked"
            ),
            "unassigned_follow_up_count": sum(
                1 for item in open_follow_ups if item.get("owner_access_status") == "unassigned"
            ),
            "ineligible_follow_up_owner_count": sum(
                1 for item in open_follow_ups if item.get("owner_access_status") == "inactive_or_ineligible"
            ),
            "follow_up_owner_reassignment_required": any(
                item.get("owner_access_status") in {"unassigned", "inactive_or_ineligible"}
                for item in open_follow_ups
            ),
            "follow_up_review_required": True,
            "responsible_person_id": incident.get("assigned_to"),
            "owner_assignment_status": "assigned" if incident.get("assigned_to") else "unassigned",
            "assignment_note": incident.get("assignment_note"),
            "next_step": "not_recorded",
            "latest_supervision_review": latest_supervision,
            "supervision_coverage_review_required": any(
                item.get("coverage_status") in {"gap", "unconfirmed", "unknown"}
                or item.get("left_alone_outcome") in {"concern_reported", "unsafe_situation_reported", "unknown"}
                for item in current_supervision_reviews
            ),
            "handoff_created": False,
        })
    return {
        "adaptation_review_candidates": support_reviews,
        "coordination_follow_up_candidates": coordination_reviews,
        "supervision_report_variances": supervision_report_variances,
        "automatic_adaptation_changes": 0,
        "automatic_handoffs_created": 0,
        "interpretation": (
            "These are evidence-linked review prompts, not confirmed changes in care needs "
            "or assigned tasks."
        ),
    }



def validate_supervision_review(payload: dict[str, Any], caregiver_id: str) -> dict[str, Any]:
    """Validate a caregiver-authored snapshot; never infer capacity or coverage."""
    need = str(payload.get("supervision_need") or "unknown")
    coverage = str(payload.get("coverage_status") or "unknown")
    outcome = str(payload.get("left_alone_outcome") or "unknown")
    if need not in {"independent", "periodic_check_ins", "continuous_presence", "unknown"}:
        raise ValueError("Unsupported supervision requirement")
    if coverage not in {"confirmed", "unconfirmed", "gap", "unknown"}:
        raise ValueError("Unsupported supervision coverage status")
    if outcome not in {"no_concern_reported", "concern_reported", "unsafe_situation_reported", "unknown"}:
        raise ValueError("Unsupported left-alone outcome")
    raw_context = payload.get("context")
    if raw_context is not None and not isinstance(raw_context, str):
        raise ValueError("Supervision context must be text")
    context = raw_context.strip() if isinstance(raw_context, str) else ""
    if len(context) > 1200:
        raise ValueError("Supervision context is too long")
    duration = payload.get("exposure_duration_minutes")
    if duration is not None and (
        isinstance(duration, bool) or not isinstance(duration, int) or not 0 <= duration <= 10080
    ):
        raise ValueError("Exposure duration must be between 0 and 10,080 minutes")
    event_time = payload.get("event_occurred_at")
    precision = str(payload.get("event_time_precision") or ("unknown" if not event_time else "approximate"))
    if precision not in {"exact", "approximate", "date_only", "unknown"}:
        raise ValueError("Invalid event time precision")
    if (precision == "unknown") != (not event_time):
        raise ValueError("Event time and precision do not agree")
    if event_time:
        try:
            if precision == "date_only":
                datetime.strptime(str(event_time), "%Y-%m-%d")
            else:
                datetime.fromisoformat(str(event_time).replace("Z", "+00:00"))
        except ValueError:
            raise ValueError("Event time must be a valid ISO 8601 date or timestamp")
    window_start_raw = payload.get("coverage_window_start")
    window_end_raw = payload.get("coverage_window_end")
    if bool(window_start_raw) != bool(window_end_raw):
        raise ValueError("Provide both coverage window start and end")
    window_start = _parse_aware_timestamp(window_start_raw) if window_start_raw else None
    window_end = _parse_aware_timestamp(window_end_raw) if window_end_raw else None
    if window_start_raw and (window_start is None or window_end is None or window_end <= window_start):
        raise ValueError("Coverage window must use timezone-aware ISO 8601 timestamps with end after start")
    if window_start and (window_end - window_start).total_seconds() > 31 * 24 * 60 * 60:
        raise ValueError("A supervision coverage window cannot exceed 31 days")
    supersedes_review_id = payload.get("supersedes_review_id")
    if supersedes_review_id is not None and (
        not isinstance(supersedes_review_id, str) or not supersedes_review_id.strip()
    ):
        raise ValueError("A corrected supervision report must reference a valid prior review ID")
    evidence_ids = payload.get("evidence_ids") or []
    if not isinstance(evidence_ids, list) or len(evidence_ids) > 50:
        raise ValueError("Evidence references must be a list of at most 50 IDs")
    if any(not isinstance(value, str) or not value for value in evidence_ids):
        raise ValueError("Evidence references must contain unique IDs")
    if len(set(evidence_ids)) != len(evidence_ids):
        raise ValueError("Evidence references must contain unique IDs")
    return {
        "action": "supervision_review_recorded",
        "review": {
            "review_id": str(uuid.uuid4()),
            "supersedes_review_id": payload.get("supersedes_review_id"),
            "supervision_need": need,
            "coverage_status": coverage,
            "left_alone_outcome": outcome,
            "exposure_duration_minutes": duration,
            "context": context or None,
            "event_occurred_at": str(event_time) if event_time else None,
            "event_time_precision": precision,
            "coverage_window_start": payload.get("coverage_window_start"),
            "coverage_window_end": payload.get("coverage_window_end"),
            "evidence_ids": evidence_ids,
            "reported_by_caregiver_id": caregiver_id,
            "recorded_at": datetime.now(timezone.utc).isoformat(),
            "review_status": "caregiver_report_not_independently_verified",
        },
    }



FOLLOW_UP_TRANSITIONS = {
    "awaiting_acceptance": {"accepted", "blocked", "cancelled"},
    "unassigned": {"cancelled"},
    "accepted": {"in_progress", "blocked", "completed", "cancelled"},
    "in_progress": {"blocked", "completed", "cancelled"},
    "blocked": {"in_progress", "cancelled"},
    "completed": set(),
    "cancelled": set(),
}


def validate_follow_up_creation(payload: dict[str, Any], creator_id: str) -> dict[str, Any]:
    raw_next_step = payload.get("next_step")
    next_step = raw_next_step.strip() if isinstance(raw_next_step, str) else ""
    if not next_step or len(next_step) > 1200:
        raise ValueError("Describe the specific safety follow-up (up to 1,200 characters)")
    assigned_to = payload.get("assigned_to")
    if assigned_to is not None and (not isinstance(assigned_to, str) or not assigned_to.strip()):
        raise ValueError("A follow-up owner must be a valid caregiver ID or null")
    due_at_raw = payload.get("due_at")
    due_at = _parse_aware_timestamp(due_at_raw) if due_at_raw else None
    if due_at_raw and due_at is None:
        raise ValueError("Follow-up due time must be a timezone-aware ISO 8601 timestamp")
    evidence_ids = payload.get("evidence_ids") or []
    if not isinstance(evidence_ids, list) or len(evidence_ids) > 50:
        raise ValueError("Follow-up evidence must be a list of at most 50 IDs")
    if any(not isinstance(value, str) or not value for value in evidence_ids):
        raise ValueError("Follow-up evidence references must be unique IDs")
    if len(set(evidence_ids)) != len(evidence_ids):
        raise ValueError("Follow-up evidence references must be unique IDs")
    follow_up = {
        "follow_up_id": str(uuid.uuid4()),
        "next_step": next_step,
        "assigned_to": assigned_to,
        "status": "awaiting_acceptance" if assigned_to else "unassigned",
        "related_supervision_review_id": payload.get("related_supervision_review_id"),
        "due_at": due_at.isoformat() if due_at else None,
        "evidence_ids": evidence_ids,
        "created_by_caregiver_id": creator_id,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "status_note": None,
    }
    return {"action": "follow_up_recorded", "follow_up": follow_up}


def validate_follow_up_reassignment(
    follow_up: dict[str, Any], payload: dict[str, Any], actor_id: str,
) -> dict[str, Any]:
    if follow_up.get("status") in {"completed", "cancelled"}:
        raise ValueError("A completed or cancelled follow-up cannot be reassigned")
    assigned_to = payload.get("assigned_to")
    if not isinstance(assigned_to, str) or not assigned_to.strip():
        raise ValueError("Choose a caregiver to receive the follow-up")
    if assigned_to == follow_up.get("assigned_to"):
        raise ValueError("Choose a different caregiver for reassignment")
    raw_note = payload.get("assignment_note")
    note = raw_note.strip() if isinstance(raw_note, str) else ""
    if not note or len(note) > 1000:
        raise ValueError("Explain why this follow-up is being reassigned")
    return {
        "action": "follow_up_reassigned",
        "follow_up_id": follow_up["follow_up_id"],
        "assigned_to": assigned_to,
        "assignment_note": note,
        "updated_by_caregiver_id": actor_id,
    }


def validate_follow_up_status_change(
    follow_up: dict[str, Any], payload: dict[str, Any], actor_id: str,
) -> dict[str, Any]:
    target = str(payload.get("status") or "")
    current = str(follow_up.get("status") or "")
    if target in {"accepted", "in_progress", "completed"}:
        source_block_reason = follow_up_source_block_reason(follow_up)
        if source_block_reason:
            raise ValueError(source_block_reason)
    if target not in FOLLOW_UP_TRANSITIONS.get(current, set()):
        raise ValueError("That follow-up status transition is not allowed")
    if target in {"accepted", "in_progress", "completed", "blocked"} and actor_id != follow_up.get("assigned_to"):
        raise ValueError("Only the assigned caregiver can accept or update this follow-up")
    if target == "cancelled" and actor_id not in {
        follow_up.get("assigned_to"), follow_up.get("created_by_caregiver_id")
    }:
        raise ValueError("Only the follow-up creator or assigned caregiver can cancel it")
    raw_note = payload.get("note")
    if raw_note is not None and not isinstance(raw_note, str):
        raise ValueError("The follow-up note must be text")
    note = raw_note.strip() if isinstance(raw_note, str) else ""
    if target in {"completed", "blocked", "cancelled"} and not note:
        raise ValueError("Record a completion, blocker, or cancellation note")
    if len(note) > 2000:
        raise ValueError("The follow-up note is too long")
    return {
        "action": "follow_up_status_changed",
        "follow_up_id": follow_up["follow_up_id"],
        "status": target,
        "status_note": note or None,
        "updated_by_caregiver_id": actor_id,
    }


def validate_incident_assignment(payload: dict[str, Any]) -> dict[str, Any]:
    caregiver_id = payload.get("caregiver_id")
    if caregiver_id is not None and (not isinstance(caregiver_id, str) or not caregiver_id.strip()):
        raise ValueError("A caregiver ID must be a non-empty string or null")
    raw_note = payload.get("assignment_note")
    if raw_note is not None and not isinstance(raw_note, str):
        raise ValueError("The assignment note must be text")
    note = raw_note.strip() if isinstance(raw_note, str) else ""
    if len(note) > 1000:
        raise ValueError("The assignment note is too long")
    if caregiver_id is None and not note:
        raise ValueError("Explain why the incident owner is being cleared")
    return {
        "action": "assignment_changed",
        "assigned_to": caregiver_id,
        "assignment_note": note or None,
    }
