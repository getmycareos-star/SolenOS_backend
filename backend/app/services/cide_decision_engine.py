"""Evidence-grounded Care Intelligence Decision Engine (CIDE).

CIDE converts persisted, source-linked change findings into auditable operational
care decisions. It is deterministic, advisory-only, and never diagnoses or
writes accepted clinical facts into the Living Care Record.
"""
from __future__ import annotations

import hashlib
import logging
import json
import re
import uuid
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import MetaData, Table, case, func, insert, or_, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.evidence_status import (
    RETIRED_EVIDENCE_STATUSES,
    blocked_by_latest_source_reviews,
    latest_unique_rows_by_scope,
)
from app.models.care import CareEvent, Evidence
from app.models.care_continuity import CareAssertion, EvidenceObservation, EvidenceReviewRecord, CareRecordRelationship, CareDependencyReassessment
from app.models.change import Baseline, Change, Pattern, Situation
from app.models.uncertainty import Contradiction, InformationGap, OpenQuestion
from app.services.assertion_currentness import load_current_assertion_ids
from app.services.care_dependency_reassessment_lifecycle import reviewed_reassessment_ancestor_ids

logger = logging.getLogger(__name__)

ENGINE_VERSION = "cide.deterministic.v1"

# These are conservative safety-screening phrases, not diagnostic criteria.
# The output tells the caregiver to seek emergency assessment; it does not
# infer a condition. Keep this list clinically reviewed before production use.
_EMERGENCY_PHRASES = (
    ("one-sided weakness", "new one-sided weakness"),
    ("weakness on one side", "new weakness on one side"),
    ("face drooping", "facial drooping"),
    ("facial droop", "facial drooping"),
    ("slurred speech", "slurred speech"),
    ("difficulty speaking suddenly", "sudden difficulty speaking"),
    ("sudden confusion", "sudden confusion"),
    ("suddenly confused", "sudden confusion"),
    ("new confusion", "new confusion"),
    ("acute confusion", "acute confusion"),
    ("difficulty breathing", "difficulty breathing"),
    ("trouble breathing", "difficulty breathing"),
    ("cannot breathe", "unable to breathe"),
    ("can't breathe", "unable to breathe"),
    ("severe shortness of breath", "severe shortness of breath"),
    ("unresponsive", "unresponsive"),
    ("unconscious", "unconscious"),
    ("having a seizure", "seizure"),
    ("seizure activity", "seizure"),
    ("choking and unable to breathe", "choking with breathing difficulty"),
)
_NEGATION = re.compile(
    r"\b(no|not|denies|denied|without|never|negative for|absence of)\b",
    re.IGNORECASE,
)
_HISTORICAL_OR_HYPOTHETICAL = re.compile(
    r"\b(history of|previously|used to|last year|in the past|resolved|"
    r"no longer|watch for|signs of|risk of|if this happens|if they develop)\b",
    re.IGNORECASE,
)
_RETIRED_EVENT_STATES = {"deleted", "withdrawn", "rejected", "cancelled", "canceled", "retracted"}


def _value(value: Any) -> str:
    return str(getattr(value, "value", value) or "").strip().casefold()


def _iso(value: Any) -> str | None:
    return value.isoformat() if isinstance(value, datetime) else None


def _json_safe(value: Any) -> Any:
    if isinstance(value, datetime):
        return value.isoformat()
    if hasattr(value, "value"):
        return value.value
    if isinstance(value, dict):
        return {str(k): _json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [_json_safe(v) for v in value]
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    return str(value)


def _is_negated(text: str, start: int, end: int) -> bool:
    before = text[max(0, start - 100):start]
    after = text[end:min(len(text), end + 80)]
    # Only nearby negation is considered; a negation elsewhere in a long
    # narrative must not suppress an unrelated positive symptom report.
    return bool(
        re.search(
            r"\b(no|not|denies|denied|without|never|absence of|doesn't|isn't|aren't|wasn't|weren't)\b"
            r"(?:\s+(?:currently|any|a|an|the|is|are|was|were|have|has|had|having|experiencing|showing|evidence|signs|of|longer)){0,6}\s*$",
            before, re.I,
        )
        or re.match(r"^\W*(no longer|not present|has resolved|resolved|was denied)\b", after, re.I)
        or re.search(r"\b(history of|previously|used to|last year|in the past|watch for|risk of)\b", before[-90:], re.I)
        or re.search(r"\b(if|when|should|in case of)\b(?:\W+\w+){0,6}\W*$", before[-90:], re.I)
        or re.search(r"\b(if this happens|if they develop|signs of)\b", before[-90:], re.I)
    )


def detect_emergency_phrases(text: str) -> list[str]:
    """Return explicit, non-negated safety phrases; never infer from a diagnosis."""
    if not isinstance(text, str) or not text.strip():
        return []
    normalized = re.sub(r"\s+", " ", text.casefold())
    found: list[str] = []
    for phrase, label in _EMERGENCY_PHRASES:
        start = 0
        while True:
            index = normalized.find(phrase, start)
            if index < 0:
                break
            end = index + len(phrase)
            if not _is_negated(normalized, index, end):
                found.append(label)
                break
            start = end
    return sorted(set(found))


def _fingerprint(candidate: dict[str, Any]) -> str:
    canonical = json.dumps({
        "engine": ENGINE_VERSION,
        "person_id": candidate["person_id"],
        "scope": candidate["decision_scope_key"],
        "classification": candidate["classification"],
        "urgency": candidate["urgency"],
        "severity": candidate["severity"],
        "confidence": candidate["confidence"],
        "baseline_comparison": candidate["baseline_comparison"],
        "evidence_assessment": candidate["evidence_assessment"],
        "temporal_assessment": candidate["temporal_assessment"],
        "contextual_factors": candidate["contextual_factors"],
        "known_information": candidate["known_information"],
        "missing_information": candidate["missing_information"],
        "conflicting_information": candidate["conflicting_information"],
        "recommended_action": candidate["recommended_action"],
        "escalation_reason": candidate["escalation_reason"],
        "source_snapshot": candidate["source_snapshot"],
        "evidence_ids": sorted(candidate["evidence_ids"]),
    }, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()



def _decision_instance_fingerprint(content_fingerprint: str, previous_decision_id: str | None) -> str:
    if not previous_decision_id:
        return content_fingerprint
    return hashlib.sha256(
        f"{content_fingerprint}|supersedes:{previous_decision_id}".encode("utf-8")
    ).hexdigest()


def _make_candidate(
    person_id: str, scope: str, classification: str, urgency: str,
    title: str, text: str, action: str, source_type: str, source_id: str,
    evidence_ids: list[str], source_event_ids: list[str], snapshot: dict[str, Any],
    *, severity: str = "not_clinically_scored", confidence: float | None = None,
    escalation_reason: str | None = None, baseline: dict[str, Any] | None = None,
    evidence_assessment: dict[str, Any] | None = None,
    temporal_assessment: dict[str, Any] | None = None,
    contextual_factors: list[Any] | None = None,
    known_information: list[Any] | None = None,
    missing_information: list[Any] | None = None,
    conflicting_information: list[Any] | None = None,
) -> dict[str, Any]:
    candidate = {
        "person_id": str(person_id),
        "decision_scope_key": scope[:180],
        "classification": classification,
        "urgency": urgency,
        "severity": severity,
        "confidence": confidence if confidence is not None and 0 <= confidence <= 1 else None,
        "title": title[:240],
        "decision_text": text,
        "recommended_action": action,
        "escalation_reason": escalation_reason,
        "source_type": source_type,
        "source_id": str(source_id),
        "evidence_ids": sorted({str(x) for x in evidence_ids if x}),
        "source_event_ids": sorted({str(x) for x in source_event_ids if x}),
        "source_snapshot": _json_safe(snapshot),
        "baseline_comparison": _json_safe(baseline or {}),
        "evidence_assessment": _json_safe(evidence_assessment or {}),
        "temporal_assessment": _json_safe(temporal_assessment or {}),
        "contextual_factors": _json_safe(contextual_factors or []),
        "known_information": _json_safe(known_information or []),
        "missing_information": _json_safe(missing_information or []),
        "conflicting_information": _json_safe(conflicting_information or []),
    }
    candidate["decision_fingerprint"] = _fingerprint(candidate)
    return candidate



def _load_source_record_lookup(
    db: Session, person_id: str, source_ids: list[str],
) -> dict[str, dict[str, Any]]:
    """Batch-resolve source references only within this person's care record."""
    ids = sorted({str(value) for value in source_ids if value})
    if not ids:
        return {}
    lookup: dict[str, dict[str, Any]] = {}

    evidence_rows = db.query(Evidence).filter(
        Evidence.person_id == person_id, Evidence.id.in_(ids),
    ).all()
    evidence_review_rows = db.query(EvidenceReviewRecord).filter(
        EvidenceReviewRecord.person_id == person_id,
        EvidenceReviewRecord.evidence_id.in_(ids),
        EvidenceReviewRecord.review_type.in_(("quality", "reliability")),
    ).all()
    review_blocked_ids = blocked_by_latest_source_reviews(
        evidence_review_rows, [row.id for row in evidence_rows]
    )
    latest_reviews, ambiguous_review_scopes = latest_unique_rows_by_scope(
        evidence_review_rows, ("evidence_id", "review_type"), "created_at"
    )
    for row in evidence_rows:
        lifecycle_status = _value(row.evidence_status).casefold()
        epistemic_status = _value(row.epistemic_status).casefold()
        retired = lifecycle_status in RETIRED_EVIDENCE_STATUSES
        epistemic_blocked = epistemic_status in {
            "inferred", "assumed", "unsupported", "conflicting", "conflicted",
        }
        review_blocked = str(row.id) in review_blocked_ids
        latest_source_reviews = {}
        for review_type in ("quality", "reliability"):
            scope = (str(row.id), review_type)
            if scope in ambiguous_review_scopes:
                latest_source_reviews[review_type] = {"status": "ambiguous_latest_review"}
            elif scope in latest_reviews:
                review = latest_reviews[scope]
                latest_source_reviews[review_type] = {
                    "status": "reviewed",
                    "outcome": _value(review.outcome),
                    "recorded_at": _iso(review.created_at),
                }
            else:
                latest_source_reviews[review_type] = {"status": "not_reviewed"}
        lookup[str(row.id)] = {
            "record_type": "evidence",
            "source_id": str(row.id),
            "eligible": not retired and not epistemic_blocked and not review_blocked,
            "retired": retired,
            "review_blocked": review_blocked,
            "source_review_state": (
                "blocked_by_latest_review" if review_blocked else
                "blocked_by_epistemic_inference" if epistemic_blocked else
                "no_adverse_latest_review"
            ),
            "latest_source_reviews": latest_source_reviews,
            "source_type": row.source_type,
            "evidence_kind": row.evidence_kind,
            "epistemic_status": row.epistemic_status,
            "source_excerpt": (row.source_text or "")[:600],
            "reported_by": row.reported_by_label,
            "reported_by_caregiver_id": row.reported_by_caregiver_id,
            "occurred_at": _iso(row.occurred_at),
            "reported_at": _iso(row.reported_at),
            "collected_at": _iso(row.collected_at),
            "uploaded_at": _iso(row.uploaded_at),
            "occurred_at_precision": row.occurred_at_precision,
            "time_provenance": row.time_provenance,
            "evidence_status": row.evidence_status,
            "epistemic_status": row.epistemic_status,
            "source_span_start": row.source_span_start,
            "source_span_end": row.source_span_end,
        }

    eligible_assertion_ids, assertion_currentness_complete = load_current_assertion_ids(db, person_id)
    assertion_rows = []
    if assertion_currentness_complete and eligible_assertion_ids:
        assertion_rows = db.query(CareAssertion).filter(
            CareAssertion.person_id == person_id,
            CareAssertion.id.in_(ids),
            CareAssertion.id.in_(sorted(eligible_assertion_ids)),
            CareAssertion.assertion_status.in_(("reported", "accepted")),
        ).all()
    for row in assertion_rows:
        source_context = row.source_context if isinstance(row.source_context, dict) else {}
        epistemic_state = _value(row.epistemic_state).casefold()
        ai_inference = source_context.get("source_kind") == "ai_interpretation"
        epistemic_blocked = (
            ai_inference
            or epistemic_state in {
                "uncertain", "unknown", "missing", "inferred", "assumed",
                "unsupported", "conflicting", "conflicted",
            }
        )
        lookup[str(row.id)] = {
            "record_type": "care_statement",
            "source_id": str(row.id),
            "eligible": not epistemic_blocked,
            "retired": False,
            "epistemic_blocked": epistemic_blocked,
            "source_review_state": "ai_or_unsupported_inference" if epistemic_blocked else "reported_or_reviewed_statement",
            "field": row.field,
            "assertion_kind": row.assertion_kind,
            "epistemic_status": row.epistemic_state,
            "source_excerpt": " ".join(filter(None, (row.source_text, row.asserted_value)))[:600],
            "reported_by": row.source_label,
            "occurred_at": _iso(row.observed_at),
            "recorded_at": _iso(row.recorded_at),
            "event_time_text": row.event_time_text,
            "source_context": row.source_context,
        }

    event_rows = db.query(CareEvent).filter(
        CareEvent.person_id == person_id,
        CareEvent.id.in_(ids),
        ~func.lower(CareEvent.status).in_(tuple(_RETIRED_EVENT_STATES)),
    ).all()
    for row in event_rows:
        lookup[str(row.id)] = {
            "record_type": "care_event",
            "source_id": str(row.id),
            "eligible": True,
            "retired": False,
            "event_type": row.event_type,
            "source_excerpt": " ".join(filter(None, (row.title, row.description)))[:600],
            "occurred_at": _iso(row.occurred_at),
            "recorded_at": _iso(row.recorded_at),
            "occurred_at_precision": row.occurred_at_precision,
            "time_provenance": row.time_provenance,
            "status": row.status,
        }
    return lookup


def _source_record_snapshots(
    source_ids: list[str], source_lookup: dict[str, dict[str, Any]] | None = None,
) -> tuple[list[dict[str, Any]], list[str], list[str], list[str], bool]:
    ids = sorted({str(value) for value in source_ids if value})
    lookup = source_lookup or {}
    records = [lookup[source_id] for source_id in ids if source_id in lookup]
    eligible_ids = sorted(source_id for source_id in ids if source_id in lookup and lookup[source_id]["eligible"])
    retired_ids = sorted(source_id for source_id in ids if source_id in lookup and lookup[source_id]["retired"])
    review_blocked_ids = sorted(
        source_id for source_id in ids
        if source_id in lookup and lookup[source_id].get("review_blocked") is True
    )
    unresolved_ids = sorted(
        set(ids) - set(eligible_ids) - set(retired_ids) - set(review_blocked_ids)
    )
    records.sort(key=lambda item: (item["record_type"], item["source_id"]))
    records_truncated = len(records) > 20
    return records[:20], eligible_ids, retired_ids, unresolved_ids, records_truncated


def _baseline_is_usable(change: Change, baseline_row: Baseline | None) -> bool:
    if baseline_row is None:
        return False
    return bool(
        _value(baseline_row.confidence) in {"high", "moderate"}
        and _value(baseline_row.coverage_status) == "covered"
        and _value(baseline_row.history_completeness) == "complete"
        and baseline_row.is_active is True
        and baseline_row.is_stable is True
        and baseline_row.superseded_by_baseline_id is None
        and not bool(baseline_row.documentation_bias_flag)
        and _value(change.current_coverage_status) == "covered"
    )


def _change_candidate(db: Session, change: Change, now: datetime, baseline_lookup: dict[str, Baseline] | None = None, source_lookup: dict[str, dict[str, Any]] | None = None) -> dict[str, Any] | None:
    verdict = _value(change.significance_verdict)
    change_type = _value(change.change_type)
    direction = _value(change.change_direction)
    confirmation = _value(change.confirmation_status)
    baseline_row = (baseline_lookup.get(str(change.baseline_id)) if baseline_lookup is not None else db.get(Baseline, change.baseline_id)) if change.baseline_id else None
    baseline_status = _value(baseline_row.confidence) if baseline_row else "not_established"
    baseline_coverage = _value(baseline_row.coverage_status) if baseline_row else "unknown"
    baseline_history = _value(baseline_row.history_completeness) if baseline_row else "unknown"
    current_coverage = _value(change.current_coverage_status) or "unknown"
    baseline_usable = _baseline_is_usable(change, baseline_row)
    baseline_comparison = {
        "baseline_id": str(change.baseline_id) if change.baseline_id else None,
        "baseline_confidence": baseline_status,
        "baseline_coverage_status": baseline_coverage,
        "baseline_history_completeness": baseline_history,
        "current_coverage_status": current_coverage,
        "previous_state": change.previous_state,
        "current_state": change.current_state,
        "change_type": change_type,
        "direction": direction,
        "persistence_days": change.persistence_days,
        "is_persistent": change.is_persistent,
    }
    if confirmation in {"rejected", "resolved"}:
        return None
    if confirmation in {"conflicting", "disputed", "contradictory"}:
        classification, urgency = "conflicting_evidence", "unknown"
        action = "The reports do not agree. Review the original observations and clarify what happened before treating this as an established change."
        missing = ["Which observation best reflects what happened, and when?"]
        conflicts = [change.explanation or "The change has an explicitly conflicting confirmation state."]
    elif confirmation in {"inconclusive", "awaiting_confirmation"}:
        classification, urgency = "clarification_required", "unknown"
        action = "This change has not been confirmed. Review the linked notes and clarify what happened before treating it as established."
        missing, conflicts = ["A caregiver review is still needed to confirm what happened."], []
    elif verdict == "insufficient_evidence" or ((verdict == "meaningful_candidate" or change_type == "recovery") and not baseline_usable):
        if not (bool(change.attention_candidate) or bool(change.follow_up_candidate)):
            return None
        classification, urgency = "clarification_required", "unknown"
        action = "A reliable comparison is not available yet. Clarify the missing details before treating this as a confirmed change."
        missing = []
        if not baseline_row:
            missing.append("The person's usual level of functioning for this area is not established.")
        elif not baseline_usable:
            missing.append("The personal baseline or recent observation coverage is not strong enough for a reliable comparison.")
        if not change.evidence_ids:
            missing.append("Supporting observations are not linked to this finding.")
        if not missing:
            missing.append("More consistent observations are needed to interpret this change.")
        conflicts = []
    elif verdict != "meaningful_candidate" and not (change_type == "recovery"):
        return None
    elif change_type == "recovery":
        classification, urgency = "positive_change", "routine"
        action = "Record the observations supporting this improvement and continue comparing with the person's usual functioning. Do not assume recovery is complete."
        missing, conflicts = [], []
    elif verdict == "meaningful_candidate":
        if bool(change.attention_candidate) or bool(change.follow_up_candidate):
            classification, urgency = "prompt_professional_attention", "prompt"
            action = "Contact the person's healthcare professional for advice and share the dated observations supporting this change. Seek urgent help sooner if symptoms become sudden or severe."
        else:
            classification, urgency = "emerging_pattern", "routine"
            action = "Review the supporting observations and continue monitoring. Contact the person's healthcare professional if the change persists, worsens or affects safety."
        missing, conflicts = [], []
    else:
        return None

    source_ids = [str(x) for x in (change.evidence_ids or []) if x]
    resolved_source_lookup = source_lookup
    if resolved_source_lookup is None and hasattr(db, "query"):
        resolved_source_lookup = _load_source_record_lookup(
            db, str(change.person_id), source_ids,
        )
    evidence_records, eligible_source_ids, retired_source_ids, unresolved_source_ids, evidence_records_truncated = _source_record_snapshots(
        source_ids, resolved_source_lookup,
    )
    review_blocked_source_ids = sorted(
        source_id for source_id in source_ids
        if resolved_source_lookup
        and resolved_source_lookup.get(source_id, {}).get("review_blocked") is True
    )
    epistemic_blocked_source_ids = sorted(
        source_id for source_id in source_ids
        if resolved_source_lookup
        and resolved_source_lookup.get(source_id, {}).get("epistemic_blocked") is True
    )
    if classification not in {"clarification_required", "conflicting_evidence"} and not eligible_source_ids:
        classification, urgency = "clarification_required", "unknown"
        action = "There is not enough linked source information to support this change yet. Review the original care notes before treating it as established."
        missing.append("No eligible supporting care record could be linked to this change.")
        escalation_reason = None
    if retired_source_ids:
        missing.append("Some linked records are no longer eligible to support the current assessment.")
    if review_blocked_source_ids:
        missing.append("A current quality or reliability review blocks some linked records from supporting this decision.")
    if epistemic_blocked_source_ids:
        missing.append("AI-generated or otherwise unsupported inferences cannot be used as source evidence for this decision.")
    if unresolved_source_ids:
        missing.append("Some linked source references could not be found in this person's care record.")
    snapshot = {
        "source_type": "change",
        "source_id": str(change.id),
        "raw_evidence_ids": source_ids,
        "evidence_records": evidence_records,
        "evidence_records_truncated": evidence_records_truncated,
        "retired_source_ids": retired_source_ids,
        "review_blocked_source_ids": review_blocked_source_ids,
        "epistemic_blocked_source_ids": epistemic_blocked_source_ids,
        "unresolved_source_ids": unresolved_source_ids,
        "subject_type": change.subject_type,
        "subject_id": change.subject_id,
        "change_type": change_type,
        "direction": direction,
        "previous_state": change.previous_state,
        "current_state": change.current_state,
        "explanation": change.explanation,
        "significance_verdict": verdict,
        "attention_candidate": bool(change.attention_candidate),
        "follow_up_candidate": bool(change.follow_up_candidate),
        "evidence_ids": source_ids,
        "created_at": _iso(change.created_at),
    }
    return _make_candidate(
        str(change.person_id), f"change:{change.id}", classification, urgency,
        f"Change in {str(change.subject_type or 'care information').replace('_', ' ')}",
        change.explanation or "A change was identified in the person's care information.",
        action, "change", str(change.id), eligible_source_ids, [],
        snapshot, confidence=change.confidence,
        escalation_reason="The existing change assessment marked this finding for attention or follow-up."
        if urgency == "prompt" else None,
        baseline=baseline_comparison,
        evidence_assessment={
            "evidence_count": len(eligible_source_ids),
            "evidence_records": evidence_records,
            "evidence_records_truncated": evidence_records_truncated,
            "retired_source_ids": retired_source_ids,
            "review_blocked_source_ids": review_blocked_source_ids,
            "epistemic_blocked_source_ids": epistemic_blocked_source_ids,
            "unresolved_source_ids": unresolved_source_ids,
            "change_confidence": change.confidence,
            "significance_verdict": verdict,
            "confirmation_status": confirmation or "not_confirmed",
            "limitations": ["CIDE does not independently verify caregiver reports or establish a diagnosis."],
        },
        temporal_assessment={
            "comparison_window_start": _iso(change.comparison_window_start),
            "comparison_window_end": _iso(change.comparison_window_end),
            "persistence_days": change.persistence_days,
            "is_persistent": change.is_persistent,
            "finding_created_at": _iso(change.created_at),
            "evaluated_at": _iso(now),
        },
        known_information=[
            value for value in (change.explanation, change.previous_state, change.current_state) if value
        ],
        missing_information=missing,
        conflicting_information=conflicts,
    )


def _situation_candidate(situation: Situation, now: datetime, change_lookup: dict[str, Change] | None = None, source_lookup: dict[str, dict[str, Any]] | None = None, baseline_lookup: dict[str, Baseline] | None = None) -> dict[str, Any] | None:
    state = _value(situation.state)
    kind = _value(situation.situation_type)
    if state == "improving" or kind == "recovery_trajectory":
        classification, urgency = "positive_change", "routine"
        action = "Keep the supporting observations in the care history and continue monitoring. Improvement in one area does not establish overall recovery."
    elif state == "worsening" or kind == "decline_trajectory":
        classification, urgency = "prompt_professional_attention", "prompt"
        action = "Contact the person's healthcare professional for review and share the dated observations behind this change. Seek emergency help if a sudden or severe warning sign appears."
    elif state == "stable" or kind == "stable_state":
        classification, urgency = "continue_monitoring", "routine"
        action = "Continue the current level of observation. This finding does not prove that no other health or care concern is present."
    elif state == "unknown":
        classification, urgency = "clarification_required", "unknown"
        action = "The available information does not establish what is happening. Review the original reports and clarify the missing details."
    else:
        return None

    change_ids = sorted({str(x) for x in (situation.change_ids or []) if x})
    linked_changes = [
        change_lookup[change_id] for change_id in change_ids
        if change_lookup is not None and change_id in change_lookup
    ]
    raw_evidence_ids = sorted({
        str(source_id)
        for source_id in (
            [value for value in (situation.signal_ids or [])]
            + [
                evidence_id
                for change in linked_changes
                for evidence_id in (change.evidence_ids or [])
            ]
        )
        if source_id
    })
    evidence_records, evidence_ids, retired_source_ids, unresolved_source_ids, evidence_records_truncated = _source_record_snapshots(
        raw_evidence_ids, source_lookup,
    )
    pattern_ids = sorted({str(x) for x in (situation.pattern_ids or []) if x})
    usable_baseline_changes = [
        change for change in linked_changes
        if baseline_lookup is not None and _baseline_is_usable(
            change, baseline_lookup.get(str(change.baseline_id)) if change.baseline_id else None,
        )
    ]
    if (
        baseline_lookup is not None
        and (state == "improving" or kind == "recovery_trajectory")
        and not usable_baseline_changes
    ):
        classification, urgency = "clarification_required", "unknown"
        action = "Some reports describe improvement, but there is not yet a reliable personal baseline to compare them with. Keep recording what the person can do; do not assume recovery."
    elif (
        baseline_lookup is not None
        and (state == "worsening" or kind == "decline_trajectory")
        and not usable_baseline_changes
    ):
        classification, urgency = "emerging_pattern", "unknown"
        action = "The reports suggest a possible pattern, but SolenOS cannot confirm deterioration without a reliable personal baseline. Review the dated notes and contact the person's healthcare professional if the change is continuing, worsening, or affecting safety."
    if change_lookup is not None and classification != "clarification_required" and not evidence_ids:
        classification, urgency = "clarification_required", "unknown"
        action = "There are not enough linked care records to support this change yet. Review the original notes before treating it as established."
    snapshot = {
        "source_type": "situation",
        "source_id": str(situation.id),
        "raw_evidence_ids": raw_evidence_ids,
        "evidence_records": evidence_records,
        "evidence_records_truncated": evidence_records_truncated,
        "retired_source_ids": retired_source_ids,
        "unresolved_source_ids": unresolved_source_ids,
        "supporting_changes": [
            {
                "change_id": str(change.id),
                "explanation": change.explanation,
                "previous_state": change.previous_state,
                "current_state": change.current_state,
                "evidence_ids": [str(x) for x in (change.evidence_ids or []) if x],
                "baseline_id": str(change.baseline_id) if change.baseline_id else None,
                "baseline_usable": change in usable_baseline_changes,
                "created_at": _iso(change.created_at),
            } for change in linked_changes
        ],
        "situation_type": kind,
        "state": state,
        "title": situation.title,
        "description": situation.description,
        "signal_ids": [str(x) for x in (situation.signal_ids or []) if x],
        "evidence_ids": evidence_ids,
        "change_ids": change_ids,
        "pattern_ids": pattern_ids,
        "temporal_start": _iso(situation.temporal_start),
        "temporal_end": _iso(situation.temporal_end),
        "alternatives": situation.alternative_interpretations or [],
    }
    return _make_candidate(
        str(situation.person_id), f"situation:{situation.id}", classification, urgency,
        situation.title or "Care situation", situation.description or situation.explanation or "A care situation was identified.",
        action, "situation", str(situation.id), evidence_ids, [], snapshot,
        confidence=situation.confidence,
        escalation_reason="The existing situation assessment indicates worsening." if urgency == "prompt" else None,
        evidence_assessment={
            "linked_evidence_count": len(evidence_ids),
            "evidence_records": evidence_records,
            "evidence_records_truncated": evidence_records_truncated,
            "retired_source_ids": retired_source_ids,
            "unresolved_source_ids": unresolved_source_ids,
            "linked_change_count": len(linked_changes),
            "linked_pattern_count": len(pattern_ids),
            "confidence": situation.confidence,
            "limitations": ["Situation confidence is not a clinically validated probability."],
        },
        temporal_assessment={
            "temporal_start": _iso(situation.temporal_start),
            "temporal_end": _iso(situation.temporal_end),
            "evaluated_at": _iso(now),
        },
        contextual_factors={
            "reported_context": situation.context if isinstance(situation.context, (list, dict)) else [],
            "possible_explanations": situation.alternative_interpretations or [],
        },
        known_information=[
            value for value in (
                situation.description or situation.explanation,
                *[change.explanation for change in linked_changes if change.explanation],
            ) if value
        ],
        missing_information=(
            ["The cause of this change has not been established."]
            if state in {"worsening", "improving"} else []
        ) + (
            ["A reliable personal baseline is not yet available for this comparison."]
            if baseline_lookup is not None
            and (state in {"improving", "worsening"} or kind in {"recovery_trajectory", "decline_trajectory"})
            and not usable_baseline_changes else []
        ) + (
            ["Some linked source records are no longer eligible or could not be found."]
            if retired_source_ids or unresolved_source_ids else []
        ),
        conflicting_information=[],
    )


def _emergency_candidate(
    person_id: str, source_type: str, source_id: str, source_text: str,
    occurred_at: datetime | None, recorded_at: datetime | None,
    evidence_ids: list[str], source_event_ids: list[str], signals: list[str],
    now: datetime, source_provenance: dict[str, Any] | None = None,
) -> dict[str, Any]:
    classification, urgency = "immediate_safety_concern", "immediate"
    action = (
        "If this symptom is happening now, began suddenly, or the person may be in immediate danger, "
        "call local emergency services now. Do not wait for more observations or an AI response. "
        "If the symptom has passed, seek urgent medical advice about what happened. Follow the "
        "emergency dispatcher's instructions."
    )
    title = "A possible emergency warning sign was reported"
    reason = "The source contains wording associated with a potentially time-critical safety concern; current status must be established."
    snapshot = {
        "source_type": source_type, "source_id": source_id,
        "source_text_excerpt": source_text[:1600],
        "matched_safety_phrases": signals,
        "occurred_at": _iso(occurred_at), "recorded_at": _iso(recorded_at),
        "time_interpretation": "unknown" if occurred_at is None else "reported_event_time",
        "source_provenance": _json_safe(source_provenance or {}),
    }
    return _make_candidate(
        person_id, f"emergency:{source_type}:{source_id}", classification, urgency,
        title, "A reported symptom may need immediate safety attention. This is not a diagnosis.",
        action, source_type, source_id, evidence_ids, source_event_ids, snapshot,
        escalation_reason=reason,
        evidence_assessment={
            "matching_method": "deterministic_phrase_screen",
            "matched_phrases": signals,
            "epistemic_limit": "A phrase match is not clinical confirmation and may require caregiver clarification.",
            "clinical_validation_status": "requires_clinical_review_before_production",
            "source_provenance": _json_safe(source_provenance or {}),
        },
        temporal_assessment={
            "occurred_at": _iso(occurred_at), "recorded_at": _iso(recorded_at),
            "evaluated_at": _iso(now), "event_time_known": occurred_at is not None,
        },
        known_information=["The source wording contains a potential emergency warning sign."],
        missing_information=["Whether the symptom is happening now and whether emergency help has already been contacted."],
    )



def _deduplicate_emergency_candidates(candidates: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Merge source-linked emergency matches so one report does not create duplicate alerts."""
    groups: list[list[dict[str, Any]]] = []
    for candidate in candidates:
        refs = set(candidate["evidence_ids"]) | set(candidate["source_event_ids"])
        matches = [
            index for index, group in enumerate(groups)
            if any(
                refs & (set(item["evidence_ids"]) | set(item["source_event_ids"]))
                for item in group
            )
        ]
        if not matches:
            groups.append([candidate])
            continue
        first = matches[0]
        groups[first].append(candidate)
        for index in reversed(matches[1:]):
            groups[first].extend(groups.pop(index))

    merged: list[dict[str, Any]] = []
    for group in groups:
        if len(group) == 1:
            merged.append(group[0])
            continue
        evidence_ids = sorted({value for item in group for value in item["evidence_ids"]})
        event_ids = sorted({value for item in group for value in item["source_event_ids"]})
        snapshots = [item["source_snapshot"] for item in group]
        signals = sorted({
            phrase
            for snapshot in snapshots
            for phrase in snapshot.get("matched_safety_phrases", [])
        })
        person_id = group[0]["person_id"]
        stable_ref = evidence_ids[0] if evidence_ids else (event_ids[0] if event_ids else group[0]["source_id"])
        scope = f"emergency:source-thread:{stable_ref}"
        snapshot = {
            "source_type": "emergency_source_thread",
            "source_ids": sorted({str(item["source_id"]) for item in group}),
            "source_records": snapshots[:20],
            "source_records_total_count": len(snapshots),
            "source_records_truncated": len(snapshots) > 20,
            "matched_safety_phrases": signals,
            "evidence_ids": evidence_ids,
            "source_event_ids": event_ids,
        }
        merged.append(_make_candidate(
            person_id, scope, "immediate_safety_concern", "immediate",
            "A possible emergency warning sign was reported",
            "One or more linked care records contain wording that may need immediate safety attention. This is not a diagnosis.",
            (
                "If any of these symptoms is happening now, began suddenly, or the person may be in immediate danger, "
                "call local emergency services now. Do not wait for more observations or an AI response. "
                "If the symptom has passed, seek urgent medical advice about what happened. Follow the emergency dispatcher's instructions."
            ),
            "emergency_source_thread", stable_ref, evidence_ids, event_ids, snapshot,
            escalation_reason="One or more linked source records contain wording associated with a potentially time-critical safety concern.",
            evidence_assessment={
                "matching_method": "deterministic_phrase_screen",
                "matched_phrases": signals,
                "linked_source_count": len(snapshots),
                "clinical_validation_status": "requires_clinical_review_before_production",
            },
            temporal_assessment={"source_records": [
                {
                    "occurred_at": item.get("occurred_at"),
                    "recorded_at": item.get("recorded_at"),
                } for item in snapshots
            ]},
            known_information=["Linked source records contain potential emergency warning signs."],
            missing_information=["Whether any symptom is happening now and whether emergency help has already been contacted."],
        ))
    return merged


def _collect_emergency_candidates(db: Session, person_id: str, now: datetime) -> tuple[list[dict[str, Any]], bool]:
    candidates: list[dict[str, Any]] = []
    scan_truncated = False
    observations = (
        db.query(EvidenceObservation, Evidence)
        .join(Evidence, Evidence.id == EvidenceObservation.evidence_id)
        .filter(
            EvidenceObservation.person_id == person_id,
            Evidence.person_id == person_id,
            EvidenceObservation.epistemic_status.in_(("reported", "observed", "verified")),
            EvidenceObservation.negated.is_not(True),
            Evidence.evidence_status.is_(None) | (
                ~func.lower(Evidence.evidence_status).in_(tuple(RETIRED_EVIDENCE_STATUSES))
            ),
        )
        .order_by(EvidenceObservation.recorded_at.desc(), EvidenceObservation.id.asc())
        .limit(501).all()
    )
    if len(observations) > 500:
        scan_truncated = True
        observations = observations[:500]
    for observation, evidence in observations:
        source_text = " ".join(filter(None, (
            observation.attribute, observation.value_text, observation.normalized_value,
            observation.source_passage, observation.context,
        )))
        signals = detect_emergency_phrases(source_text)
        if not signals:
            continue
        candidates.append(_emergency_candidate(
            person_id, "evidence_observation", str(observation.id), source_text,
            observation.occurred_at or observation.observed_at,
            observation.recorded_at, [str(evidence.id)], [], signals, now,
            source_provenance={
                "observer_label": observation.observer_label,
                "observer_caregiver_id": str(observation.observer_caregiver_id) if observation.observer_caregiver_id else None,
                "observation_method": observation.observation_method,
                "extraction_method": observation.extraction_method,
                "extraction_version": observation.extraction_version,
                "epistemic_status": observation.epistemic_status,
                "negated": observation.negated,
                "hedge_marker": observation.hedge_marker,
                "ambiguity_note": observation.ambiguity_note,
                "evidence_type": evidence.type,
                "evidence_source_type": evidence.source_type,
                "evidence_epistemic_status": evidence.epistemic_status,
                "reported_by_label": evidence.reported_by_label,
                "occurred_at_precision": evidence.occurred_at_precision,
                "time_provenance": evidence.time_provenance,
                "evidence_status": evidence.evidence_status,
            },
        ))

    eligible_assertion_ids, assertion_currentness_complete = load_current_assertion_ids(db, person_id)
    assertions = []
    if not assertion_currentness_complete:
        scan_truncated = True
    elif eligible_assertion_ids:
        assertions = db.query(CareAssertion).filter(
            CareAssertion.person_id == person_id,
            CareAssertion.id.in_(sorted(eligible_assertion_ids)),
            CareAssertion.assertion_status.in_(("reported", "accepted")),
            CareAssertion.epistemic_state.in_(("reported", "observed", "verified", "uncertain")),
        ).order_by(CareAssertion.recorded_at.desc(), CareAssertion.id.asc()).limit(501).all()
    if len(assertions) > 500:
        scan_truncated = True
        assertions = assertions[:500]
    for assertion in assertions:
        source_text = " ".join(filter(None, (assertion.source_text, assertion.asserted_value)))
        signals = detect_emergency_phrases(source_text)
        if not signals:
            continue
        assertions_event_ids = [str(assertion.source_event_id)] if assertion.source_event_id else []
        candidates.append(_emergency_candidate(
            person_id, "care_assertion", str(assertion.id), source_text,
            assertion.observed_at, assertion.recorded_at,
            [str(x) for x in (assertion.evidence_ids or []) if x],
            assertions_event_ids, signals, now,
            source_provenance={
                "assertion_status": assertion.assertion_status,
                "epistemic_state": assertion.epistemic_state,
                "assertion_kind": assertion.assertion_kind,
                "field": assertion.field,
                "source_label": assertion.source_label,
                "source_context": assertion.source_context,
                "created_by_caregiver_id": str(assertion.created_by_caregiver_id) if assertion.created_by_caregiver_id else None,
                "source_event_id": str(assertion.source_event_id) if assertion.source_event_id else None,
                "source_conversation_id": str(assertion.source_conversation_id) if assertion.source_conversation_id else None,
                "source_message_id": str(assertion.source_message_id) if assertion.source_message_id else None,
                "event_time_text": assertion.event_time_text,
                "recorded_at": _iso(assertion.recorded_at),
            },
        ))

    events = db.query(CareEvent).filter(
        CareEvent.person_id == person_id,
        CareEvent.status.notin_(tuple(_RETIRED_EVENT_STATES)),
    ).order_by(CareEvent.recorded_at.desc(), CareEvent.id.asc()).limit(501).all()
    if len(events) > 500:
        scan_truncated = True
        events = events[:500]
    for event in events:
        source_text = " ".join(filter(None, (event.title, event.description)))
        signals = detect_emergency_phrases(source_text)
        if not signals:
            continue
        candidates.append(_emergency_candidate(
            person_id, "care_event", str(event.id), source_text,
            event.occurred_at, event.recorded_at,
            [str(x) for x in (event.evidence_ids or []) if x], [str(event.id)],
            signals, now,
            source_provenance={
                "event_status": event.status,
                "created_by_caregiver_id": str(event.created_by_caregiver_id) if event.created_by_caregiver_id else None,
                "occurred_at_precision": event.occurred_at_precision,
                "time_provenance": event.time_provenance,
                "evidence_ids": [str(x) for x in (event.evidence_ids or []) if x],
                "created_at": _iso(event.created_at),
            },
        ))
    return _deduplicate_emergency_candidates(candidates), scan_truncated



def _contradiction_candidate(item: Contradiction, source_lookup: dict[str, dict[str, Any]] | None = None) -> dict[str, Any] | None:
    status = _value(item.resolution_status)
    if status in {"resolved", "closed", "dismissed", "withdrawn", "superseded"}:
        return None
    raw_evidence_ids = [str(x) for x in (item.evidence_ids or []) if x]
    evidence_records, evidence_ids, retired_source_ids, unresolved_source_ids, evidence_records_truncated = _source_record_snapshots(raw_evidence_ids, source_lookup)
    event_ids = [str(item.event_id)] if item.event_id else []
    snapshot = {
        "source_type": "contradiction", "source_id": str(item.id),
        "subject_type": item.subject_type, "subject_id": item.subject_id,
        "field": item.field, "description": item.description,
        "resolution_status": status, "resolution_notes": item.resolution_notes,
        "unresolved_remainder": item.unresolved_remainder,
        "effective_from": _iso(item.effective_from), "effective_to": _iso(item.effective_to),
        "raw_evidence_ids": raw_evidence_ids,
        "evidence_ids": evidence_ids,
        "evidence_records": evidence_records,
        "retired_source_ids": retired_source_ids,
        "unresolved_source_ids": unresolved_source_ids,
        "source_assertion_ids": item.source_assertion_ids or [],
    }
    return _make_candidate(
        str(item.person_id), f"contradiction:{item.id}", "conflicting_evidence", "unknown",
        f"Conflicting information about {str(item.field or 'a care detail').replace('_', ' ')}",
        item.description or "The care record contains information that does not agree.",
        "Review the original reports and clarify what each person observed and when. Keep both reports visible until the difference is understood.",
        "contradiction", str(item.id), evidence_ids, event_ids, snapshot,
        escalation_reason="An unresolved conflict exists in the person's care information.",
        evidence_assessment={
            "evidence_count": len(evidence_ids), "evidence_records": evidence_records,
            "evidence_records_truncated": evidence_records_truncated,
            "retired_source_ids": retired_source_ids,
            "unresolved_source_ids": unresolved_source_ids,
            "resolution_status": status,
        },
        temporal_assessment={"effective_from": _iso(item.effective_from), "effective_to": _iso(item.effective_to)},
        known_information=[item.description] if item.description else [],
        missing_information=["Which report applies to the same time period and care detail?"] + (
            ["Some linked source records are no longer eligible or could not be found."]
            if retired_source_ids or unresolved_source_ids else []
        ),
        conflicting_information=[item.description] if item.description else ["The reports disagree."],
    )


def _information_gap_candidate(item: InformationGap, source_lookup: dict[str, dict[str, Any]] | None = None) -> dict[str, Any] | None:
    status = _value(item.lifecycle_status)
    if status not in {"open", "partially_resolved", "reopened"}:
        return None
    reason = _value(item.gap_reason)
    priority = _value(item.priority)
    # Do not turn every low-value missing field into another caregiver task.
    # Conflicts remain visible regardless of their assigned priority.
    if priority not in {"critical", "high"} and reason != "conflicting":
        return None
    classification = "conflicting_evidence" if reason == "conflicting" else "clarification_required"
    raw_evidence_ids = [str(x) for x in (item.evidence_ids or []) if x]
    evidence_records, evidence_ids, retired_source_ids, unresolved_source_ids, evidence_records_truncated = _source_record_snapshots(raw_evidence_ids, source_lookup)
    question = item.description or f"More information is needed about {item.field.replace('_', ' ')}."
    snapshot = {
        "source_type": "information_gap", "source_id": str(item.id),
        "subject_type": item.subject_type, "subject_id": item.subject_id,
        "field": item.field, "epistemic_state": _value(item.epistemic_state),
        "gap_reason": reason, "priority": _value(item.priority),
        "lifecycle_status": status, "description": item.description,
        "expected_by": _iso(item.expected_by), "raw_evidence_ids": raw_evidence_ids,
        "evidence_ids": evidence_ids, "evidence_records": evidence_records,
        "evidence_records_truncated": evidence_records_truncated,
        "retired_source_ids": retired_source_ids, "unresolved_source_ids": unresolved_source_ids,
        "context": item.context or [],
    }
    return _make_candidate(
        str(item.person_id), f"information_gap:{item.id}", classification, "unknown",
        f"More information needed about {str(item.field or 'care').replace('_', ' ')}",
        question,
        "Answer this only if you know. If you are unsure, leave it unanswered; SolenOS will keep the information marked as unknown.",
        "information_gap", str(item.id), evidence_ids, [], snapshot,
        evidence_assessment={
            "epistemic_state": _value(item.epistemic_state), "gap_reason": reason,
            "evidence_records": evidence_records,
            "retired_source_ids": retired_source_ids,
            "unresolved_source_ids": unresolved_source_ids,
        },
        temporal_assessment={"expected_by": _iso(item.expected_by), "created_at": _iso(item.created_at)},
        known_information=[item.description] if item.description else [],
        missing_information=[question] + (
            ["Some linked source records are no longer eligible or could not be found."]
            if retired_source_ids or unresolved_source_ids else []
        ),
        conflicting_information=[question] if classification == "conflicting_evidence" else [],
    )


def _open_question_candidate(item: OpenQuestion, source_lookup: dict[str, dict[str, Any]] | None = None) -> dict[str, Any] | None:
    status = _value(item.status)
    necessity = _value(item.necessity)
    if (
        status not in {"open", "pending", "asked", "awaiting_answer"}
        or item.answered_at is not None
        or necessity not in {"necessary", "required"}
    ):
        return None
    raw_evidence_ids = [str(x) for x in (item.evidence_ids or []) if x]
    evidence_records, evidence_ids, retired_source_ids, unresolved_source_ids, evidence_records_truncated = _source_record_snapshots(raw_evidence_ids, source_lookup)
    snapshot = {
        "source_type": "open_question", "source_id": str(item.id),
        "subject_type": item.subject_type, "subject_id": item.subject_id,
        "question": item.question, "necessity": _value(item.necessity),
        "priority": _value(item.priority), "status": status,
        "intended_answerer_role": item.intended_answerer_role,
        "intended_answerer_label": item.intended_answerer_label,
        "asked_at": _iso(item.asked_at), "raw_evidence_ids": raw_evidence_ids,
        "evidence_ids": evidence_ids, "evidence_records": evidence_records,
        "retired_source_ids": retired_source_ids, "unresolved_source_ids": unresolved_source_ids,
    }
    return _make_candidate(
        str(item.person_id), f"open_question:{item.id}", "clarification_required", "unknown",
        "A care detail still needs clarification", item.question,
        "Answer only if you know. If you are unsure, leave it open rather than guessing.",
        "open_question", str(item.id), evidence_ids, [], snapshot,
        evidence_assessment={
            "necessity": _value(item.necessity), "priority": _value(item.priority),
            "evidence_records": evidence_records,
            "retired_source_ids": retired_source_ids,
            "unresolved_source_ids": unresolved_source_ids,
        },
        temporal_assessment={"asked_at": _iso(item.asked_at)},
        missing_information=[item.question] + (
            ["Some linked source records are no longer eligible or could not be found."]
            if retired_source_ids or unresolved_source_ids else []
        ),
    )


def _persist_candidates(db: Session, candidates: list[dict[str, Any]], now: datetime) -> tuple[list[str], list[str]]:
    created_ids: list[str] = []
    existing_ids: list[str] = []
    if not candidates:
        return created_ids, existing_ids
    decisions = Table("care_decisions", MetaData(), autoload_with=db.get_bind())
    for candidate in candidates:
        decision_id, created = _persist_candidate(db, candidate, now, decisions)
        (created_ids if created else existing_ids).append(decision_id)
    db.flush()
    return created_ids, existing_ids


def screen_cide_emergency_safety(
    db: Session, person_id: str, reference_time: datetime | None = None,
) -> dict[str, Any]:
    """Run the deterministic safety phrase screen before ordinary change analysis."""
    now = reference_time or datetime.now(timezone.utc)
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("CIDE reference_time must be timezone-aware")
    candidates, scan_truncated = _collect_emergency_candidates(db, person_id, now)
    db.info["cide_emergency_scan_truncated"] = scan_truncated
    created, existing = _persist_candidates(db, candidates, now)
    return {
        "status": "incomplete" if scan_truncated else "complete",
        "candidate_count": len(candidates),
        "source_scan_truncated": scan_truncated,
        "created_count": len(created),
        "decision_ids": created + existing,
        "interpretation": (
            "Some saved records could not be checked. Do not treat this result as a clear safety screen; retry the review."
            if scan_truncated else
            "The configured phrase screen completed. It is not a medical assessment and cannot rule out an emergency."
        ),
        "automatic_actions_taken": [],
        "care_record_writes": 0,
    }


def _persist_candidate(db: Session, candidate: dict[str, Any], now: datetime, decisions: Table) -> tuple[str, bool]:
    content_fingerprint = candidate["decision_fingerprint"]
    if db.get_bind().dialect.name == "postgresql":
        db.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:lock_key, 0))"), {
            "lock_key": "cide-decision:" + candidate["person_id"] + ":" + candidate["decision_scope_key"],
        })
    superseded_ids = select(decisions.c.supersedes_decision_id).where(
        decisions.c.person_id == candidate["person_id"],
        decisions.c.decision_scope_key == candidate["decision_scope_key"],
        decisions.c.supersedes_decision_id.is_not(None),
    )
    previous = db.execute(select(
        decisions.c.id, decisions.c.decision_fingerprint, decisions.c.source_snapshot,
    ).where(
        decisions.c.person_id == candidate["person_id"],
        decisions.c.decision_scope_key == candidate["decision_scope_key"],
        decisions.c.decision_engine_version.is_not(None),
        ~decisions.c.id.in_(superseded_ids),
    ).order_by(decisions.c.created_at.desc(), decisions.c.id.desc()).limit(1)).first()
    previous_id = str(previous.id) if previous else None
    previous_snapshot = previous.source_snapshot if previous and isinstance(previous.source_snapshot, dict) else {}
    previous_content_fingerprint = previous_snapshot.get("decision_content_fingerprint")
    if previous and (
        previous_content_fingerprint == content_fingerprint
        or (previous_content_fingerprint is None and previous.decision_fingerprint == content_fingerprint)
    ):
        return previous_id, False

    fingerprint = _decision_instance_fingerprint(content_fingerprint, previous_id)
    existing = db.execute(select(decisions.c.id).where(
        decisions.c.person_id == candidate["person_id"],
        decisions.c.decision_fingerprint == fingerprint,
    )).first()
    if existing:
        return str(existing[0]), False
    source_snapshot = {
        **candidate["source_snapshot"],
        "decision_content_fingerprint": content_fingerprint,
        "source_type": candidate["source_type"],
        "source_id": candidate["source_id"],
        "source_event_ids": list(candidate.get("source_event_ids") or []),
        "source_evidence_ids": list(candidate.get("evidence_ids") or []),
    }

    values = {
        "id": str(uuid.uuid4()),
        "person_id": candidate["person_id"],
        "title": candidate["title"],
        "decision_text": candidate["decision_text"],
        "decision_status": "recorded",
        "decided_at": now,
        "recorded_at": now,
        "context": json.dumps(source_snapshot, sort_keys=True, ensure_ascii=False),
        "evidence_ids": candidate["evidence_ids"],
        "created_at": now,
        "decision_scope_key": candidate["decision_scope_key"],
        "decision_fingerprint": fingerprint,
        "decision_engine_version": ENGINE_VERSION,
        "classification": candidate["classification"],
        "urgency": candidate["urgency"],
        "severity": candidate["severity"],
        "confidence": candidate["confidence"],
        "baseline_comparison": candidate["baseline_comparison"],
        "evidence_assessment": candidate["evidence_assessment"],
        "temporal_assessment": candidate["temporal_assessment"],
        "contextual_factors": candidate["contextual_factors"],
        "known_information": candidate["known_information"],
        "missing_information": candidate["missing_information"],
        "conflicting_information": candidate["conflicting_information"],
        "recommended_action": candidate["recommended_action"],
        "escalation_reason": candidate["escalation_reason"],
        "source_snapshot": source_snapshot,
        "supersedes_decision_id": previous_id,
    }
    allowed = set(decisions.c.keys())
    try:
        # A savepoint keeps a concurrent idempotency collision from aborting
        # the caller's larger LCR transaction.
        with db.begin_nested():
            db.execute(insert(decisions).values(**{key: value for key, value in values.items() if key in allowed}))
        # Persist explicit prerequisite edges for every source event/evidence
        # used by this decision. Corrections can then invalidate the decision
        # through the same typed dependency graph as appointments and handoffs.
        dependency_candidates = [
            ("care_event", str(source_id), "supports_decision")
            for source_id in (candidate.get("source_event_ids") or [])
            if source_id
        ] + [
            ("evidence", str(evidence_id), "uses_as_evidence")
            for evidence_id in (candidate.get("evidence_ids") or [])
            if evidence_id
        ]
        source_record_type = str(candidate.get("source_type") or "").strip()
        source_record_id = str(candidate.get("source_id") or "").strip()
        if source_record_type in {
            "care_event", "care_assertion", "evidence", "change", "pattern",
            "situation", "open_question", "contradiction", "information_gap",
        } and source_record_id:
            dependency_candidates.append((
                source_record_type, source_record_id, "informed_by",
            ))
        for target_type, target_id, relationship_type in dependency_candidates:
            existing_link = db.query(CareRecordRelationship.id).filter(
                CareRecordRelationship.person_id == candidate["person_id"],
                CareRecordRelationship.source_type == "care_decision",
                CareRecordRelationship.source_id == values["id"],
                CareRecordRelationship.relationship_type == relationship_type,
                CareRecordRelationship.target_type == target_type,
                CareRecordRelationship.target_id == target_id,
            ).first()
            if existing_link is None:
                db.add(CareRecordRelationship(
                    person_id=candidate["person_id"],
                    source_type="care_decision",
                    source_id=values["id"],
                    relationship_type=relationship_type,
                    target_type=target_type,
                    target_id=target_id,
                    provenance="CIDE decision prerequisite captured from its persisted source snapshot.",
                ))
        db.flush()
        return values["id"], True
    except IntegrityError:
        existing = db.execute(select(decisions.c.id).where(
            decisions.c.person_id == candidate["person_id"],
            decisions.c.decision_fingerprint == fingerprint,
        )).first()
        if existing:
            return str(existing[0]), False
        raise



def load_current_cide_decision_context(
    db: Session, person_id: str, *, limit: int = 8,
) -> dict[str, Any]:
    """Return a small, caregiver-scoped CIDE summary for Companion explanations.

    This is a read-only projection. It never promotes a decision into LCR
    evidence and deliberately omits raw source snapshots and internal IDs.
    """
    try:
        metadata = MetaData()
        decisions = Table("care_decisions", metadata, autoload_with=db.get_bind())
        outcomes = Table("decision_outcomes", metadata, autoload_with=db.get_bind())
        required_decision_columns = {
            "id", "person_id", "decision_scope_key", "decision_engine_version",
            "classification", "urgency", "title", "decision_text",
            "recommended_action", "escalation_reason", "known_information",
            "missing_information", "conflicting_information", "baseline_comparison",
            "temporal_assessment", "evidence_ids", "source_snapshot", "created_at",
            "supersedes_decision_id",
        }
        if not required_decision_columns.issubset(decisions.c.keys()):
            return {
                "status": "unavailable", "decisions": [],
                "interpretation_limit": "The current care-decision schema is not available.",
            }
        dependency_review_rows = db.query(CareDependencyReassessment).filter(
            CareDependencyReassessment.person_id == str(person_id),
            or_(
                CareDependencyReassessment.dependent_type == "care_decision",
                (CareDependencyReassessment.dependent_type == "__all_consumers__")
                & (CareDependencyReassessment.dependent_id == "*"),
            ),
        ).limit(50001).all()
        if len(dependency_review_rows) > 50000:
            return {
                "status": "unavailable", "decisions": [],
                "interpretation_limit": "Dependency review history exceeded its safe scan bound; derived care decisions are withheld.",
            }
        reviewed_reassessment_ids = reviewed_reassessment_ancestor_ids(dependency_review_rows)
        review_required_decision_ids = {
            str(item.dependent_id)
            for item in dependency_review_rows
            if item.dependent_type == "care_decision"
            and item.outcome_status == "review_required"
            and str(item.id) not in reviewed_reassessment_ids
        }
        global_barrier_active = any(
            item.dependent_type == "__all_consumers__"
            and item.dependent_id == "*"
            and item.outcome_status == "review_required"
            and str(item.id) not in reviewed_reassessment_ids
            for item in dependency_review_rows
        )
        superseded_ids = select(decisions.c.supersedes_decision_id).where(
            decisions.c.person_id == str(person_id),
            decisions.c.decision_engine_version.is_not(None),
            decisions.c.supersedes_decision_id.is_not(None),
        )
        urgency_order = case(
            (decisions.c.urgency == "immediate", 0),
            (decisions.c.urgency == "prompt", 1),
            (decisions.c.urgency == "routine", 2),
            else_=3,
        )
        if global_barrier_active:
            rows = []
            review_required_decision_count = int(db.execute(
                select(func.count()).select_from(decisions).where(
                    decisions.c.person_id == str(person_id),
                    decisions.c.decision_engine_version.is_not(None),
                    ~decisions.c.id.in_(superseded_ids),
                )
            ).scalar_one() or 0)
        else:
            rows = db.execute(select(
                decisions.c.id, decisions.c.decision_scope_key, decisions.c.classification,
                decisions.c.urgency, decisions.c.title, decisions.c.decision_text,
                decisions.c.recommended_action, decisions.c.escalation_reason,
                decisions.c.known_information, decisions.c.missing_information,
                decisions.c.conflicting_information, decisions.c.baseline_comparison,
                decisions.c.temporal_assessment, decisions.c.evidence_ids,
                decisions.c.source_snapshot, decisions.c.created_at,
            ).where(
                decisions.c.person_id == str(person_id),
                decisions.c.decision_engine_version.is_not(None),
                ~decisions.c.id.in_(superseded_ids),
                *(
                    [~decisions.c.id.in_(review_required_decision_ids)]
                    if review_required_decision_ids else []
                ),
            ).order_by(
                urgency_order, decisions.c.created_at.desc(), decisions.c.id.desc(),
            ).limit(max(1, min(int(limit), 6)))).mappings().all()
            review_required_decision_count = len(review_required_decision_ids)

        scope_keys = list(dict.fromkeys(
            str(row["decision_scope_key"]) for row in rows if row["decision_scope_key"]
        ))
        grouped_outcomes: dict[str, list[dict[str, Any]]] = {}
        if scope_keys and {"decision_id", "person_id", "cide_event_type", "outcome_status", "created_at"}.issubset(outcomes.c.keys()):
            history_rows = db.execute(select(
                decisions.c.id, decisions.c.decision_scope_key,
            ).where(
                decisions.c.person_id == str(person_id),
                decisions.c.decision_engine_version.is_not(None),
                decisions.c.decision_scope_key.in_(scope_keys),
            )).mappings().all()
            id_to_scope = {
                str(item["id"]): str(item["decision_scope_key"])
                for item in history_rows if item["decision_scope_key"]
            }
            if id_to_scope:
                observed_at_column = outcomes.c.observed_at if "observed_at" in outcomes.c else outcomes.c.created_at
                outcome_rows = db.execute(select(
                    outcomes.c.decision_id, outcomes.c.cide_event_type,
                    outcomes.c.outcome_status, outcomes.c.description,
                    observed_at_column, outcomes.c.created_at,
                ).where(
                    outcomes.c.person_id == str(person_id),
                    outcomes.c.decision_id.in_(list(id_to_scope)),
                    outcomes.c.cide_event_type.is_not(None),
                ).order_by(outcomes.c.created_at.desc()).limit(120)).mappings().all()
                for outcome in outcome_rows:
                    scope = id_to_scope.get(str(outcome["decision_id"]))
                    if scope:
                        grouped_outcomes.setdefault(scope, []).append({
                            "decision_id": str(outcome["decision_id"]),
                            "cide_event_type": outcome["cide_event_type"],
                            "outcome_status": outcome["outcome_status"],
                            "description": str(outcome["description"] or "")[:400],
                            "observed_at": outcome["observed_at"],
                            "created_at": outcome["created_at"],
                            "evidence_ids": [],
                            "source_event_ids": [],
                        })

        summaries = []
        for row in rows:
            snapshot = row["source_snapshot"] if isinstance(row["source_snapshot"], dict) else {}
            scope = str(row["decision_scope_key"] or "")
            summaries.append({
                "classification": row["classification"],
                "urgency": row["urgency"],
                "title": str(row["title"] or "")[:180],
                "finding": str(row["decision_text"] or "")[:500],
                "recommended_action": str(row["recommended_action"] or "")[:500],
                "escalation_reason": str(row["escalation_reason"] or "")[:300],
                "known_information": [str(value)[:240] for value in (row["known_information"] or [])[:3]],
                "missing_information": [str(value)[:240] for value in (row["missing_information"] or [])[:3]],
                "conflicting_information": [str(value)[:240] for value in (row["conflicting_information"] or [])[:3]],
                "baseline_comparison": row["baseline_comparison"] or {},
                "temporal_assessment": row["temporal_assessment"] or {},
                "supporting_source_count": len(row["evidence_ids"] or []),
                "source_scan_truncated": snapshot.get("source_scan_truncated") is True,
                "created_at": _iso(row["created_at"]),
                "outcomes": [
                    {
                        "event_type": item["cide_event_type"],
                        "status": item["outcome_status"],
                        "description": item["description"],
                        "observed_at": _iso(item["observed_at"]),
                        "recorded_at": _iso(item["created_at"]),
                    }
                    for item in grouped_outcomes.get(scope, [])[:2]
                ],
                "lifecycle": project_cide_decision_lifecycle(
                    grouped_outcomes.get(scope, []),
                    current_decision_id=str(row["id"]),
                ),
            })
        return {
            "status": (
                "dependency_review_required" if global_barrier_active
                else "available" if summaries
                else "review_required_decisions_only" if review_required_decision_count
                else "no_current_decisions"
            ),
            "decisions": summaries,
            "review_required_decision_count": review_required_decision_count,
            "person_wide_dependency_barrier": global_barrier_active,
            "source_scan_truncated": any(item["source_scan_truncated"] for item in summaries),
            "interpretation_limit": (
                "These are advisory care decisions, not diagnoses or accepted LCR facts. "
                "Do not infer that an action caused a later outcome. Positive change is not proof of recovery. "
                "No current decision record does not establish that no concern exists. Do not treat missing evidence as reassurance."
            ),
        }
    except Exception:
        logger.exception("CIDE decision context could not be loaded for Companion person %s", person_id)
        return {
            "status": "unavailable", "decisions": [],
            "interpretation_limit": "CIDE decision context could not be checked. Do not imply that no care concerns exist.",
        }



CIDE_LIFECYCLE_EVENT_STATES = {
    "decision_partially_resolved": "partially_resolved",
    "decision_resolved": "resolved",
    "decision_reopened": "reopened",
}


def project_cide_decision_lifecycle(
    outcomes: list[dict[str, Any]], *, current_decision_id: str | None = None,
) -> dict[str, Any]:
    """Project append-only caregiver updates into a visible decision lifecycle.

    The original decision and every outcome remain immutable. This projection
    only describes the latest caregiver-recorded state; it does not infer that
    a concern is clinically resolved or that an action caused an outcome.
    """
    lifecycle_events = [
        item for item in outcomes
        if isinstance(item, dict)
        and item.get("cide_event_type") in CIDE_LIFECYCLE_EVENT_STATES
        and (
            current_decision_id is None
            or str(item.get("decision_id") or "") == str(current_decision_id)
        )
    ]
    lifecycle_events.sort(key=lambda item: (
        item.get("created_at") or datetime.min.replace(tzinfo=timezone.utc),
        str(item.get("id") or ""),
    ))
    state = "open"
    history: list[dict[str, Any]] = []
    for item in lifecycle_events:
        next_state = CIDE_LIFECYCLE_EVENT_STATES[item["cide_event_type"]]
        history.append({
            "from": state,
            "to": next_state,
            "event_type": item["cide_event_type"],
            "outcome_status": item.get("outcome_status"),
            "description": str(item.get("description") or "")[:4000],
            "observed_at": _iso(item.get("observed_at")),
            "recorded_at": _iso(item.get("created_at")),
            "evidence_count": len(item.get("evidence_ids") or []),
            "source_event_count": len(item.get("source_event_ids") or []),
        })
        state = next_state
    return {
        "status": state,
        "history": history,
        "last_updated_at": history[-1]["recorded_at"] if history else None,
        "is_caregiver_recorded": bool(history),
        "clinical_resolution_established": False,
    }

def _functional_independence_candidates_legacy(
    intelligence: dict[str, Any], now: datetime,
) -> list[dict[str, Any]]:
    """Translate functional findings into advisory CIDE decisions.

    Only explicit same-measure longitudinal changes or a recorded potential
    support gap create a candidate. Missing observations never create a
    deterioration candidate. This adapter does not diagnose, triage, or act.
    """
    candidates: list[dict[str, Any]] = []
    person_id = str(intelligence.get("person_id") or "")
    if not person_id:
        return candidates
    for profile in intelligence.get("profiles") or []:
        if not isinstance(profile, dict):
            continue
        activity = str(profile.get("activity") or "").strip()
        current = profile.get("current") or {}
        baseline = profile.get("baseline") or {}
        change = str(profile.get("change") or "unknown")
        support_gap = profile.get("potential_support_gap")
        decision_measure = str(profile.get("decision_measure") or "assistance_required")
        same_time_disagreements = profile.get("same_time_disagreements") or []
        if not activity:
            continue
        if same_time_disagreements:
            # Preserve both reports and ask for clarification. Never choose a
            # caregiver as more credible from ordering, role, or model output.
            conflict_evidence_ids_all = sorted({
                str(evidence_id)
                for disagreement in same_time_disagreements
                if isinstance(disagreement, dict)
                for evidence_id in (disagreement.get("evidence_ids") or [])
                if evidence_id
            })
            if not conflict_evidence_ids_all:
                continue
            conflict_evidence_ids = conflict_evidence_ids_all[:50]
            conflict_sources_truncated = any(
                isinstance(item, dict) and item.get("evidence_ids_truncated") is True
                for item in same_time_disagreements
            )
            conflict_provenance = _functional_source_provenance(
                conflict_evidence_ids, source_lookup,
                source_ids_total_count=len(conflict_evidence_ids_all),
            )
            if source_lookup is not None and not conflict_provenance.get("source_evidence_ids"):
                continue
            conflict_snapshot = {
                "source_type": "functional_independence",
                "activity": activity,
                "change": "conflicting_reports",
                "same_time_disagreements": same_time_disagreements[:5],
                **conflict_provenance,
                "truncated": intelligence.get("truncated") is True or len(conflict_evidence_ids_all) > 50 or conflict_sources_truncated,
                "source_evidence_ids_truncated": len(conflict_evidence_ids_all) > 50 or conflict_sources_truncated,
            }
            candidates.append(_make_candidate(
                person_id,
                f"functional_independence:{activity}",
                "clarification_required",
                "unknown",
                (
                    f"Reports differ about what the person could do during {activity.replace('_', ' ')}"
                    if decision_measure == "demonstrated_ability"
                    else f"Reports differ about help received during {activity.replace('_', ' ')}"
                    if decision_measure == "assistance_received"
                    else f"Reports differ about help needed for {activity.replace('_', ' ')}"
                ),
                (
                    (
                        f"Different source records describe what the person could do during {activity.replace('_', ' ')} "
                        if decision_measure == "demonstrated_ability"
                        else f"Different source records describe the help given during {activity.replace('_', ' ')} "
                        if decision_measure == "assistance_received"
                        else f"Different source records describe the help needed for {activity.replace('_', ' ')} "
                    )
                    + "within the same recorded date/time group. The record "
                    "does not establish which account is correct."
                ),
                (
                    "Review both original reports. Check whether they describe the same "
                    "occasion and ask the people involved to clarify. Keep both accounts "
                    "visible until the difference is understood."
                ),
                "functional_independence",
                activity,
                conflict_provenance.get("source_evidence_ids") or conflict_evidence_ids,
                [],
                conflict_snapshot,
                severity="not_clinically_scored",
                confidence=None,
                baseline=None,
                evidence_assessment={
                    "supporting_evidence_count": conflict_provenance.get("source_evidence_ids_total_count", len(conflict_evidence_ids_all)),
                    "distinct_source_count": conflict_provenance.get("source_evidence_ids_total_count", len(conflict_evidence_ids_all)),
                    "unresolved_source_count": conflict_provenance.get("unresolved_source_ids_total_count", 0),
                    "source_scan_truncated": intelligence.get("truncated") is True or len(conflict_evidence_ids_all) > 50 or conflict_sources_truncated or conflict_provenance.get("source_records_truncated") is True,
                    "limitations": [
                        "Different reports are not proof that either reporter is wrong.",
                        "The system has not established whether the reports describe the same occasion.",
                        "No clinical urgency or cause has been assessed.",
                    ],
                },
                temporal_assessment={
                    "conflict_times": [
                        item.get("occurred_at") for item in same_time_disagreements
                        if isinstance(item, dict)
                    ],
                    "evaluated_at": now.isoformat(),
                },
                known_information=["More than one source report is present."],
                missing_information=[
                    "Whether both reports describe the same occasion.",
                    "What each person directly observed.",
                    "Whether a correction or additional source record resolves the difference.",
                ],
                conflicting_information=[
                    f"The recorded {decision_measure.replace('_', ' ')} levels differ within the same date/time group; the exact occasion or ordering may be unknown."
                ],
            ))
            continue
        if not current:
            continue
        # Never convert insufficient evidence, unobserved activities, or
        # incomparable measures into an actionable deterioration finding.
        if change not in {
            "increased_assistance", "reduced_assistance",
            "variable_assistance", "no_change_observed",
        } and support_gap != "potential_support_gap":
            continue

        evidence_ids = sorted({
            str(value) for value in (profile.get("evidence_ids") or []) if value
        })
        if not evidence_ids:
            continue
        source_provenance = _functional_source_provenance(
            evidence_ids, source_lookup,
            source_ids_total_count=int(profile.get("evidence_ids_total_count", len(evidence_ids))),
        )
        if source_lookup is not None and not source_provenance.get("source_evidence_ids"):
            continue
        flags = profile.get("review_flags") or []
        material_change = any(
            isinstance(flag, dict) and flag.get("type") == "material_functional_change"
            for flag in flags
        )
        if support_gap == "potential_support_gap":
            classification, urgency = "clarification_required", "unknown"
            title = f"Review support for {activity.replace('_', ' ')}"
            finding = (
                f"The recorded assistance needed for {activity.replace('_', ' ')} "
                "appears greater than the assistance recorded as received."
            )
            action = (
                "Check the original reports with the caregiver. Confirm what help was needed, "
                "what help was actually available, and whether the person was safe. Do not "
                "assume support was unavailable from incomplete records."
            )
            missing = [
                "Confirm whether the recorded assistance levels describe the same activity and occasion.",
                "Confirm whether additional help was available from another person.",
            ]
        elif change == "increased_assistance":
            classification = "prompt_professional_attention" if material_change else "clarification_required"
            urgency = "prompt" if material_change else "routine"
            title = f"More help is being reported for {activity.replace('_', ' ')}"
            finding = (
                f"Recorded observations show an increase in assistance for "
                f"{activity.replace('_', ' ')} compared with the earliest available "
                "explicit observation. This reference is provisional."
            )
            action = (
                "Review the dated source observations and ask whether this change was sudden, "
                "whether it is still happening, and whether pain, illness, fatigue, environment "
                "or routine changes were reported. Consider contacting the person's healthcare "
                "professional, particularly for a sudden or marked change."
            )
            missing = [
                "Whether the change was sudden or gradual.",
                "Whether the increased assistance is continuing or fluctuating.",
                "Whether relevant physical, environmental or routine context is known.",
            ]
        elif change == "reduced_assistance":
            classification, urgency = "positive_change", "routine"
            title = f"Less help is being reported for {activity.replace('_', ' ')}"
            finding = (
                f"Recent observations record less assistance for {activity.replace('_', ' ')}. "
                "This may represent an improvement in this activity, but does not establish "
                "overall recovery."
            )
            action = (
                "Keep the dated observations visible and confirm that the person is managing "
                "comfortably and safely. Do not withdraw support solely because assistance "
                "appears to have reduced."
            )
            missing = ["Whether the change is sustained across more than one occasion."]
        elif change == "variable_assistance":
            classification, urgency = "clarification_required", "unknown"
            title = f"Help needed for {activity.replace('_', ' ')} varies"
            finding = (
                f"Reports about assistance for {activity.replace('_', ' ')} vary over time. "
                "The available sequence does not support a simple improving or worsening label."
            )
            action = (
                "Review the different occasions and note any known differences in time of day, "
                "health, pain, fatigue, environment, routine or caregiver approach. Do not "
                "assume a cause."
            )
            missing = ["Which circumstances differ between the reported occasions."]
        else:
            classification, urgency = "continue_monitoring", "routine"
            title = f"Continue observing {activity.replace('_', ' ')}"
            finding = (
                f"The available comparable reports show no change in recorded assistance "
                f"for {activity.replace('_', ' ')} during the observed period."
            )
            action = (
                "Continue recording meaningful changes when they occur. This finding does not "
                "prove that the person's ability is unchanged outside the observed occasions."
            )
            missing = ["Whether the observations cover the person's usual range of daily situations."]

        snapshot = {
            "source_type": "functional_independence",
            "activity": activity,
            "change": change,
            "baseline": baseline,
            "current": current,
            "latest_help_received": profile.get("latest_help_received"),
            "observation_count": profile.get("observation_count"),
            "distinct_source_count": profile.get("distinct_source_count"),
            "potential_support_gap": support_gap,
            "review_flags": flags,
            **source_provenance,
            "truncated": intelligence.get("truncated") is True or source_provenance.get("source_records_truncated") is True,
        }
        candidates.append(_make_candidate(
            person_id,
            f"functional_independence:{activity}",
            classification,
            urgency,
            title,
            finding,
            action,
            "functional_independence",
            activity,
            source_provenance.get("source_evidence_ids") or evidence_ids,
            [],
            snapshot,
            severity="not_clinically_scored",
            confidence=None,
            escalation_reason=(
                "A substantial assistance increase is recorded and warrants human review; "
                "clinical urgency has not been assessed."
            ) if material_change and change == "increased_assistance" else None,
            baseline={
                "level": baseline.get("level"),
                "label": baseline.get("label"),
                "basis": baseline.get("basis"),
                "provisional": baseline.get("provisional", True),
                "comparison": change,
            },
            evidence_assessment={
                "supporting_evidence_count": source_provenance.get("source_evidence_ids_total_count", profile.get("evidence_ids_total_count", len(evidence_ids))),
                "distinct_source_count": source_provenance.get("source_evidence_ids_total_count", profile.get("distinct_source_count", 0)),
                "unresolved_source_count": source_provenance.get("unresolved_source_ids_total_count", 0),
                "source_scan_truncated": intelligence.get("truncated") is True or profile.get("evidence_ids_total_count", 0) > 50 or source_provenance.get("source_records_truncated") is True,
                "limitations": [
                    "This is a projection of reported or observed evidence, not direct observation.",
                    "The earliest available observation is not proof of usual or premorbid ability.",
                    "Assistance received is not the same as assistance required or demonstrated ability.",
                ],
            },
            temporal_assessment={
                "first_observed": profile.get("first_observed"),
                "last_observed": profile.get("last_observed"),
                "evaluated_at": now.isoformat(),
                "observations_compared": profile.get("observations_compared", 0),
            },
            known_information=[
                str(value) for value in (
                    profile.get("change"), current.get("assistance_required_label"),
                    current.get("demonstrated_ability_label"),
                    (profile.get("latest_help_received") or {}).get("label"),
                ) if value
            ],
            missing_information=missing,
            conflicting_information=[],
        ))
    return candidates



def _functional_source_provenance(
    source_ids: list[str],
    source_lookup: dict[str, dict[str, Any]] | None,
    *,
    source_ids_total_count: int | None = None,
) -> dict[str, Any]:
    """Build a bounded, person-scoped source snapshot for functional decisions."""
    requested = sorted({str(value) for value in source_ids if value})
    total_count = max(len(requested), int(source_ids_total_count or 0))
    if source_lookup is None:
        return {
            "source_evidence_ids": requested[:50],
            "source_evidence_ids_total_count": total_count,
            "source_evidence_ids_truncated": total_count > 50,
            "source_records": [],
            "source_records_status": "not_loaded",
            "source_records_truncated": total_count > 50,
        }
    records, eligible_ids, retired_ids, unresolved_ids, records_truncated = _source_record_snapshots(
        requested, source_lookup,
    )
    return {
        "source_evidence_ids": eligible_ids[:50],
        "source_evidence_ids_total_count": len(eligible_ids),
        "source_evidence_ids_truncated": len(eligible_ids) > 50 or total_count > len(requested),
        "source_ids_reference_count": total_count,
        "retired_source_ids": retired_ids[:50],
        "retired_source_ids_total_count": len(retired_ids),
        "unresolved_source_ids": unresolved_ids[:50],
        "unresolved_source_ids_total_count": len(unresolved_ids),
        "source_records": records[:20],
        "source_records_status": "partial" if unresolved_ids or retired_ids else "resolved",
        "source_records_truncated": records_truncated or len(eligible_ids) > 50
            or len(retired_ids) > 50 or len(unresolved_ids) > 50
            or total_count > len(requested),
    }


def _functional_independence_candidates(
    intelligence: dict[str, Any], now: datetime,
    source_lookup: dict[str, dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Create separate CIDE candidates for help-needed and ability timelines.

    Help received is retained as contextual evidence but does not create an
    ability or need decision by itself. Every decision is scoped to one
    activity and one measure so unlike timelines cannot overwrite each other.
    """
    person_id = str(intelligence.get("person_id") or "")
    if not person_id:
        return []
    candidates: list[dict[str, Any]] = []
    for original in intelligence.get("profiles") or []:
        if not isinstance(original, dict):
            continue
        tracks = original.get("measure_profiles")
        if not isinstance(tracks, dict):
            candidates.extend(_functional_independence_candidates_legacy(
                {"person_id": person_id, "profiles": [original]}, now,
            ))
            continue
        for measure in ("assistance_required", "demonstrated_ability"):
            track = tracks.get(measure)
            if not isinstance(track, dict):
                continue
            current_event = track.get("current") or {}
            baseline_event = track.get("baseline") or {}
            current = None
            if current_event:
                current = {
                    "assistance_required": current_event.get("level") if measure == "assistance_required" else None,
                    "assistance_required_label": current_event.get("label") if measure == "assistance_required" else None,
                    "demonstrated_ability": current_event.get("level") if measure == "demonstrated_ability" else None,
                    "demonstrated_ability_label": current_event.get("label") if measure == "demonstrated_ability" else None,
                    "measure": measure,
                    "observed_at": current_event.get("observed_at"),
                    "evidence_ids": current_event.get("evidence_ids") or [],
                }
            baseline = {
                "level": baseline_event.get("level"),
                "label": baseline_event.get("label"),
                "basis": "coverage_qualified_personal_historical_baseline"
                    if track.get("baseline_qualification") == "coverage_qualified_personal_historical_baseline"
                    else "provisional_coverage_qualified_historical_reference"
                    if track.get("baseline_qualification") == "provisional_coverage_qualified_historical_reference"
                    else "earliest_explicit_observation",
                "provisional": baseline_event.get("provisional", track.get("baseline_qualification") != "coverage_qualified_personal_historical_baseline"),
                "measure": measure,
                "qualification": track.get("baseline_qualification"),
                "baseline_id": baseline_event.get("baseline_id"),
                "evidence_ids": baseline_event.get("evidence_ids") or [],
                "baseline_source": baseline_event.get("baseline_source"),
                "coverage_limitations": baseline_event.get("coverage_limitations") or [],
                "documentation_bias_assessed": baseline_event.get("documentation_bias_assessed", False),
            } if baseline_event else {}
            combined_evidence_ids = list(dict.fromkeys([
                *(baseline.get("evidence_ids") or []),
                *(track.get("evidence_ids") or []),
            ]))
            projection = dict(original)
            projection.update({
                "baseline": baseline,
                "current": current or {},
                "change": (
                    {"reduced_ability": "increased_assistance", "increased_ability": "reduced_assistance", "variable_ability": "variable_assistance"}.get(track.get("change"), track.get("change") or "unknown")
                    if measure == "demonstrated_ability"
                    else track.get("change") or "unknown"
                ),
                "change_basis": track.get("change_basis"),
                "observations_compared": track.get("observations_compared", 0),
                "same_time_disagreements": (track.get("same_time_disagreements") or [])[:10],
                "evidence_ids": combined_evidence_ids[:50],
                "evidence_ids_total_count": len(combined_evidence_ids),
                "review_flags": original.get("review_flags") or [] if measure == "assistance_required" else [],
                "potential_support_gap": original.get("potential_support_gap") if measure == "assistance_required" else None,
                "decision_measure": measure,
            })
            produced = _functional_independence_candidates_legacy(
                {"person_id": person_id, "profiles": [projection]}, now,
            )
            for candidate in produced:
                candidate["decision_scope_key"] = (
                    "functional_independence:" + str(original.get("activity")) + ":" + measure
                )[:180]
                candidate["source_id"] = str(original.get("activity")) + ":" + measure
                snapshot = candidate.get("source_snapshot")
                if isinstance(snapshot, dict):
                    snapshot["measure"] = measure
                    snapshot["measure_label"] = track.get("measure_label")
                    snapshot["measure_summary"] = {
                        "change": track.get("change"),
                        "change_basis": track.get("change_basis"),
                        "baseline_qualification": track.get("baseline_qualification"),
                        "observations_compared": track.get("observations_compared", 0),
                        "observation_count": track.get("observation_count", 0),
                        "distinct_observation_days": track.get("distinct_observation_days", 0),
                        "observation_span_days": track.get("observation_span_days", 0),
                        "distinct_reporter_identity_count": track.get("distinct_reporter_identity_count", 0),
                        "reporter_identity_coverage": track.get("reporter_identity_coverage", "unavailable"),
                        "coverage": track.get("coverage"),
                        "trend_assessment": track.get("trend_assessment"),
                        "conflict_count": track.get("conflict_count", len(track.get("same_time_disagreements") or [])),
                        "conflicts_truncated": track.get("conflicts_truncated", False),
                        "same_time_disagreements": (track.get("same_time_disagreements") or [])[:5],
                        "occasion_count": track.get("occasion_count", 0),
                        "occasions_truncated": track.get("occasions_truncated", False),
                    }
                if measure == "demonstrated_ability":
                    activity_label = str(original.get("activity") or "activity").replace("_", " ")
                    candidate["title"] = "Change reported in ability during " + activity_label
                    candidate["decision_text"] = (
                        "The recorded descriptions of what the person could do during "
                        + activity_label
                        + " changed compared with the earliest available report. "
                        "The first report is only a provisional reference."
                    )
                    candidate["recommended_action"] = (
                        "Review the original reports and confirm what the person could do "
                        "on each occasion, what support was present, and whether the "
                        "circumstances were similar. Do not reduce support based on this "
                        "comparison alone."
                    )
                candidate["decision_fingerprint"] = _fingerprint(candidate)
                candidates.append(candidate)
    return candidates


def _functional_stale_decision_candidates(
    db: Session,
    person_id: str,
    current_candidates: list[dict[str, Any]],
    now: datetime,
    *,
    source_scan_truncated: bool,
) -> list[dict[str, Any]]:
    """Supersede old functional decisions when their evidence is no longer eligible.

    A missing profile is not a decline or an improvement. If the scan is
    complete, an earlier functional decision whose source is no longer present
    must be replaced with an explicit unknown-state review candidate. A
    truncated scan cannot establish that a profile disappeared.
    """
    if source_scan_truncated:
        return []
    decisions = Table("care_decisions", MetaData(), autoload_with=db.get_bind())
    required = {
        "id", "person_id", "decision_scope_key", "decision_engine_version",
        "decision_status", "source_snapshot", "evidence_ids", "supersedes_decision_id",
    }
    if not required.issubset(decisions.c.keys()):
        raise RuntimeError("CIDE decision schema cannot reconcile functional decision lineage")

    current_scopes = {
        str(item.get("decision_scope_key") or "")
        for item in current_candidates
        if item.get("source_type") == "functional_independence"
    }
    superseded_ids = select(decisions.c.supersedes_decision_id).where(
        decisions.c.person_id == str(person_id),
        decisions.c.decision_engine_version.is_not(None),
        decisions.c.supersedes_decision_id.is_not(None),
    )
    active_rows = db.execute(select(
        decisions.c.id,
        decisions.c.decision_scope_key,
        decisions.c.source_snapshot,
        decisions.c.evidence_ids,
    ).where(
        decisions.c.person_id == str(person_id),
        decisions.c.decision_engine_version.is_not(None),
        decisions.c.decision_status == "recorded",
        decisions.c.decision_scope_key.like("functional_independence:%"),
        ~decisions.c.id.in_(superseded_ids),
    )).mappings().all()

    candidates = []
    for row in active_rows:
        scope = str(row["decision_scope_key"] or "")
        if not scope or scope in current_scopes:
            continue
        snapshot = row["source_snapshot"] if isinstance(row["source_snapshot"], dict) else {}
        if snapshot.get("source_type") != "functional_independence":
            continue
        activity = str(snapshot.get("activity") or scope.split(":", 1)[-1]).strip()
        previous_evidence_ids = sorted({
            str(value) for value in (row["evidence_ids"] or []) if value
        })
        candidates.append(_make_candidate(
            str(person_id),
            scope,
            "clarification_required",
            "unknown",
            f"Earlier information about {activity.replace('_', ' ')} needs review",
            (
                f"An earlier functional finding about {activity.replace('_', ' ')} is no longer "
                "supported by the current eligible source observations. The person's current "
                "ability is unknown. This does not establish improvement or decline."
            ),
            (
                "Review the updated care record and the reason the earlier source was corrected, "
                "withdrawn or became unavailable. If appropriate, record a new dated observation. "
                "Do not rely on the earlier finding to make a care decision."
            ),
            "functional_independence",
            activity,
            [],
            [],
            {
                "source_type": "functional_independence",
                "activity": activity,
                "finding_status": "prior_source_no_longer_eligible",
                "prior_decision_id": str(row["id"]),
                "prior_evidence_ids_for_audit_only": previous_evidence_ids,
                "current_source_evidence_ids": [],
                "source_scan_truncated": False,
            },
            severity="not_clinically_scored",
            confidence=None,
            baseline={
                "status": "not_established_from_current_eligible_evidence",
                "provisional": True,
            },
            evidence_assessment={
                "supporting_evidence_count": 0,
                "prior_evidence_used_as_support": False,
                "limitations": [
                    "The previous source is retained only as decision lineage, not current supporting evidence.",
                    "No current functional ability is inferred from the absence of eligible observations.",
                ],
            },
            temporal_assessment={"evaluated_at": now.isoformat()},
            known_information=[
                "An earlier functional decision exists in the audit history.",
                "Its supporting source is no longer eligible for the current functional projection.",
            ],
            missing_information=[
                "A current, source-linked functional observation with an explicit event date.",
            ],
            conflicting_information=[],
        ))
    return candidates


def evaluate_cide_for_person(db: Session, person_id: str, reference_time: datetime | None = None, *, include_emergency: bool = True) -> dict[str, Any]:
    """Evaluate current persisted findings for one person in the caller's transaction."""
    now = reference_time or datetime.now(timezone.utc)
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("CIDE reference_time must be timezone-aware")
    changes = db.query(Change).filter(
        Change.person_id == person_id, Change.is_active.is_(True),
    ).order_by(Change.created_at.asc(), Change.id.asc()).limit(1001).all()
    changes_truncated = len(changes) > 1000
    changes = changes[:1000]
    situations = db.query(Situation).filter(
        Situation.person_id == person_id, Situation.is_active.is_(True),
    ).order_by(Situation.created_at.asc(), Situation.id.asc()).limit(501).all()
    situations_truncated = len(situations) > 500
    situations = situations[:500]

    contradictions = db.query(Contradiction).filter(
        Contradiction.person_id == person_id,
    ).order_by(Contradiction.created_at.asc(), Contradiction.id.asc()).limit(501).all()
    contradictions_truncated = len(contradictions) > 500
    contradictions = contradictions[:500]
    gaps = db.query(InformationGap).filter(
        InformationGap.person_id == person_id,
    ).order_by(InformationGap.created_at.asc(), InformationGap.id.asc()).limit(501).all()
    gaps_truncated = len(gaps) > 500
    gaps = gaps[:500]
    questions = db.query(OpenQuestion).filter(
        OpenQuestion.person_id == person_id,
    ).order_by(OpenQuestion.asked_at.asc(), OpenQuestion.id.asc()).limit(501).all()
    questions_truncated = len(questions) > 500
    questions = questions[:500]

    baseline_ids = sorted({str(change.baseline_id) for change in changes if change.baseline_id})
    baseline_rows = db.query(Baseline).filter(
        Baseline.person_id == person_id,
        Baseline.id.in_(baseline_ids),
    ).all() if baseline_ids else []
    baseline_lookup = {str(row.id): row for row in baseline_rows}
    change_lookup = {str(row.id): row for row in changes}
    raw_source_ids = sorted({
        str(source_id)
        for source_id in (
            [value for change in changes for value in (change.evidence_ids or [])]
            + [value for situation in situations for value in (situation.signal_ids or [])]
            + [value for item in contradictions for value in (item.evidence_ids or [])]
            + [value for item in gaps for value in (item.evidence_ids or [])]
            + [value for item in questions for value in (item.evidence_ids or [])]
        )
        if source_id
    })
    source_refs_truncated = len(raw_source_ids) > 5000
    source_lookup = _load_source_record_lookup(db, person_id, raw_source_ids[:5000])

    candidates: list[dict[str, Any]] = []
    functional_scan_truncated = False
    functional_currentness_complete = True
    functional_retrieval_status = "available"
    functional_observations_scanned = 0
    try:
        from app.services.functional_independence_retrieval import (
            load_functional_independence_observations_with_coverage,
            load_functional_independence_baselines,
        )
        from app.services.functional_independence import build_functional_independence_intelligence
        (
            functional_rows,
            functional_scan_truncated,
            functional_currentness_complete,
        ) = load_functional_independence_observations_with_coverage(
            db, person_id, limit=2000,
        )
        functional_incomplete = (
            functional_scan_truncated or not functional_currentness_complete
        )
        functional_retrieval_status = (
            "partial_currentness_unavailable" if not functional_currentness_complete
            else "partial_history_truncated" if functional_scan_truncated
            else "available" if functional_rows
            else "empty"
        )
        functional_observations_scanned = len(functional_rows)
        functional_source_ids = sorted({
            str(row.get("evidence_id"))
            for row in functional_rows
            if row.get("evidence_id")
        })
        functional_source_refs_truncated = len(functional_source_ids) > 5000
        if functional_source_ids:
            source_lookup.update(_load_source_record_lookup(
                db, person_id, functional_source_ids[:5000],
            ))
        functional_baselines = load_functional_independence_baselines(
            db, person_id, as_of=now, source_rows=functional_rows,
            history_truncated=functional_incomplete,
            currentness_complete=functional_currentness_complete,
        )
        functional_intelligence = build_functional_independence_intelligence(
            functional_rows, person_id=person_id, as_of=now,
            truncated=functional_scan_truncated,
            currentness_complete=functional_currentness_complete,
            activity_baselines=functional_baselines,
        )
        # Do not persist a functional decision from a partial assertion set.
        # The read model may still expose source-linked Daily Care observations,
        # but an unavailable correction/currentness ledger means an accepted
        # assertion could supersede or qualify that history.
        functional_candidates = (
            _functional_independence_candidates(
                functional_intelligence, now, source_lookup=source_lookup,
            )
            if functional_currentness_complete else []
        )
        candidates.extend(functional_candidates)
        candidates.extend(_functional_stale_decision_candidates(
            db,
            person_id,
            functional_candidates,
            now,
            source_scan_truncated=functional_incomplete,
        ))
    except Exception:
        # A broken optional projection must not be misrepresented as a clean
        # functional assessment. Fail this CIDE evaluation closed instead.
        logger.exception("Functional-independence evidence could not be evaluated for person %s", person_id)
        raise

    for change in changes:
        candidate = _change_candidate(db, change, now, baseline_lookup, source_lookup)
        if candidate:
            candidates.append(candidate)
    for situation in situations:
        candidate = _situation_candidate(situation, now, change_lookup, source_lookup, baseline_lookup)
        if candidate:
            candidates.append(candidate)
    emergency_truncated = bool(db.info.pop("cide_emergency_scan_truncated", False))
    if include_emergency:
        emergency_candidates, emergency_truncated = _collect_emergency_candidates(db, person_id, now)
        candidates.extend(emergency_candidates)
    else:
        emergency_truncated = emergency_truncated
    for contradiction in contradictions:
        candidate = _contradiction_candidate(contradiction, source_lookup)
        if candidate:
            candidates.append(candidate)
    for gap in gaps:
        candidate = _information_gap_candidate(gap, source_lookup)
        if candidate:
            candidates.append(candidate)
    for question in questions:
        candidate = _open_question_candidate(question, source_lookup)
        if candidate:
            candidates.append(candidate)

    source_scan_counts = {
        "changes_scanned": len(changes), "situations_scanned": len(situations),
        "contradictions_scanned": min(len(contradictions), 500),
        "information_gaps_scanned": min(len(gaps), 500),
        "open_questions_scanned": min(len(questions), 500),
        "source_references_scanned": min(len(set(raw_source_ids) | set(functional_source_ids)), 5000),
        "functional_observations_scanned": functional_observations_scanned,
    }
    bounded_source_scan_truncated = any((
        changes_truncated, situations_truncated, contradictions_truncated,
        gaps_truncated, questions_truncated, emergency_truncated, source_refs_truncated,
        functional_scan_truncated, functional_source_refs_truncated,
    ))
    source_scan_truncated = bool(bounded_source_scan_truncated or not functional_currentness_complete)
    created_ids, existing_ids = _persist_candidates(db, candidates, now)
    limitations = [
        "CIDE provides advisory care decision support, not diagnosis or treatment.",
        "Emergency phrase screening requires clinical review before production use.",
        "A missing finding or baseline is not evidence that the person is well.",
        "Caregiver and professional actions are never assumed; outcomes must be recorded separately.",
    ]
    if bounded_source_scan_truncated:
        limitations.append("A bounded source scan reached its configured limit. This evaluation may not include every saved record.")
    if not functional_currentness_complete:
        limitations.append("Accepted functional-observation assertions could not be checked for correction/currentness; related conclusions are incomplete.")
    return {
        "person_id": str(person_id),
        "engine_version": ENGINE_VERSION,
        "evaluated_at": now.isoformat(),
        "status": "partial" if source_scan_truncated else "complete",
        "emergency_screen_status": "incomplete" if emergency_truncated else "complete",
        "source_scan_truncated": source_scan_truncated,
        "functional_observations_truncated": functional_scan_truncated,
        "functional_assertion_currentness_check_complete": functional_currentness_complete,
        "functional_retrieval_status": functional_retrieval_status,
        "source_scan_counts": source_scan_counts,
        "candidate_count": len(candidates),
        "created_count": len(created_ids),
        "existing_count": len(existing_ids),
        "created_decision_ids": created_ids,
        "decision_ids": created_ids + existing_ids,
        "automatic_actions_taken": [],
        "care_record_writes": 0,
        "limitations": limitations,
    }
