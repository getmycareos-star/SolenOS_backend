"""Evidence-grounded Care Intelligence Decision Engine.

CIDE orchestrates persisted LCR-derived assessments. It is not diagnostic,
does not infer causation, and never writes clinical facts into the LCR.
Emergency phrase screening is deterministic and independent of baseline,
significance scoring, and AI availability.
"""
from __future__ import annotations

import hashlib
import json
import re
import uuid
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import text
from sqlalchemy.orm import Session

from app.models.care import CareEvent
from app.models.care_continuity import CareAssertion
from app.models.change import Baseline, Change, Pattern, Situation
from app.models.cide import CareDecision, CareDecisionOutcome
from app.models.significance import SignificanceAssessment
from app.models.uncertainty import Contradiction, InformationGap, OpenQuestion
from app.services.cide_contextual_evidence import (
    load_cide_context_records,
    select_cide_context_for_findings,
)

CIDE_ENGINE_VERSION = "cide.v1"
RETIRED = {"invalidated", "superseded", "unparsed_raw", "rejected", "withdrawn", "deleted_by_caregiver"}
CLOSED_CONFLICT = {"resolved", "dismissed", "reconciled", "closed"}
CLOSED_GAP = {"resolved", "closed", "answered", "reconciled", "withdrawn", "superseded"}
CLOSED_QUESTION = {"resolved", "closed", "answered", "dismissed", "withdrawn", "superseded"}

# These are safety-screening phrases, not diagnostic criteria.
EMERGENCY_RULES = (
    ("breathing_difficulty", re.compile(
        r"\b(?:difficulty breathing|trouble breathing|shortness of breath|"
        r"struggling to breathe|can't breathe|cannot breathe|unable to breathe|gasping for air)\b",
        re.I), True),
    ("breathing_absent", re.compile(r"\b(?:not breathing|no longer breathing)\b", re.I), False),
    ("one_sided_weakness", re.compile(
        r"\b(?:new\s+|sudden(?:ly)?\s+)?(?:one[- ]sided weakness|"
        r"weakness on (?:the )?(?:left|right|one) side|weakness affecting one side)\b", re.I), True),
    ("sudden_confusion", re.compile(
        r"\b(?:sudden(?:ly)?\s+(?:new\s+)?confusion|new\s+confusion|"
        r"suddenly confused|acute confusion|sudden onset of confusion)\b", re.I), True),
    ("stroke_warning_sign", re.compile(
        r"\b(?:face drooping|sudden loss of speech|sudden inability to speak|"
        r"new slurred speech|sudden slurred speech)\b", re.I), True),
    ("unconsciousness", re.compile(
        r"\b(?:unconscious|unresponsive|not waking up|loss of consciousness)\b", re.I), True),
)


def _utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None or value.utcoffset() is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _enum(value: Any) -> str | None:
    return None if value is None else str(getattr(value, "value", value))


def _json(value: Any) -> Any:
    if isinstance(value, datetime):
        return _utc(value).isoformat() if value else None
    if isinstance(value, dict):
        return {str(k): _json(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [_json(v) for v in value]
    enum_value = getattr(value, "value", None)
    if enum_value is not None:
        return enum_value
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return str(value)


def _fingerprint(payload: dict[str, Any]) -> str:
    raw = json.dumps(_json(payload), sort_keys=True, separators=(",", ":"),
                     ensure_ascii=False, allow_nan=False).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _negated(source: str, start: int) -> bool:
    prefix = source[max(0, start - 80):start].casefold()
    prefix = re.split(r"[.!?;\n]", prefix)[-1]
    return bool(re.search(
        r"\b(?:no evidence of|no sign of|no signs of|no|not|never|denies|denied|without|"
        r"does not have|has not had|not currently having|not experiencing)\s+"
        r"(?:any\s+)?(?:new\s+|sudden\s+|suddenly\s+)?$", prefix,
    ))


def detect_emergency_signals(text_value: str) -> list[dict[str, str]]:
    """Screen persisted report text for emergency warning phrases; never diagnose."""
    source = str(text_value or "")
    result = []
    for code, pattern, negatable in EMERGENCY_RULES:
        for match in pattern.finditer(source):
            if negatable and _negated(source, match.start()):
                continue
            result.append({
                "code": code,
                "matched_phrase": match.group(0)[:120],
                "rule_version": "cide-emergency-screen.v1",
            })
            break
    return result


def _decision_memory_summary(previous: CareDecision, outcomes: list[CareDecisionOutcome]) -> dict[str, Any]:
    events = [{
        "decision_id": str(row.decision_id),
        "event_type": row.event_type,
        "outcome_status": row.outcome_status,
        "description": (row.description or "")[:1200],
        "observed_at": _json(row.observed_at),
        "recorded_at": _json(row.created_at),
        "evidence_ids": list(row.evidence_ids or []),
        "source_event_id": row.source_event_id,
    } for row in outcomes[-50:]]
    latest = outcomes[-1] if outcomes else None
    status = "no_follow_up_recorded"
    summary = "No caregiver follow-up has been recorded."
    if latest:
        pair = (latest.event_type or "", latest.outcome_status or "")
        mapping = {
            ("caregiver_response", "acknowledged"): (
                "acknowledged_not_resolved",
                "The caregiver reports seeing the previous recommendation; this does not establish that the concern is resolved.",
            ),
            ("action_planned", "planned"): (
                "action_planned",
                "The caregiver reports that a next step was planned; whether it happened remains unknown.",
            ),
            ("action_taken", "completed"): (
                "action_reported_taken",
                "The caregiver reports taking the planned step; its effect has not been established.",
            ),
            ("professional_contacted", "completed"): (
                "professional_contact_reported",
                "The caregiver reports contacting the person's healthcare professional; the professional's advice has not yet been recorded.",
            ),
            ("outcome_observed", "improved"): (
                "caregiver_reported_improvement",
                "The caregiver reports improvement after the previous decision; this does not prove recovery or causation.",
            ),
            ("outcome_observed", "worsened"): (
                "caregiver_reported_worsening",
                "The caregiver reports worsening after the previous decision; the cause is unknown.",
            ),
            ("outcome_observed", "unchanged"): (
                "caregiver_reported_no_change",
                "The caregiver reports no change after the previous decision.",
            ),
            ("outcome_observed", "unknown"): (
                "caregiver_reported_unknown",
                "The caregiver reports that the outcome is not known yet.",
            ),
            ("action_planned", "not_followed"): (
                "action_not_followed",
                "The caregiver reports that the planned step was not completed.",
            ),
            ("action_taken", "unable_to_act"): (
                "unable_to_act",
                "The caregiver reports being unable to take the planned step.",
            ),
            ("decision_corrected", "corrected"): (
                "correction_reported",
                "A caregiver correction to the previous decision was reported and requires review against the care record.",
            ),
        }
        status, summary = mapping.get(pair, (
            "follow_up_recorded",
            "A caregiver follow-up update was recorded; its clinical meaning has not been independently verified.",
        ))
    return {
        "previous_decision_id": str(previous.id),
        "previous_classification": previous.classification,
        "previous_decided_at": _json(previous.decided_at),
        "follow_up_status": status,
        "follow_up_summary": summary,
        "outcome_events": events,
        "interpretation_boundary": "Caregiver-reported follow-up is not independent verification and does not establish causation.",
    }


def _apply_decision_memory(candidate: dict[str, Any], memory: dict[str, Any]) -> dict[str, Any]:
    candidate["source_snapshot"] = {
        **(candidate.get("source_snapshot") or {}),
        "decision_memory": memory,
    }
    candidate["known_information"] = [
        *candidate.get("known_information", []),
        {
            "type": "decision_follow_up",
            "title": "Caregiver follow-up",
            "explanation": memory["follow_up_summary"],
            "follow_up_status": memory["follow_up_status"],
        },
    ]
    candidate["contextual_factors"] = [
        *candidate.get("contextual_factors", []),
        f"Caregiver-reported follow-up: {memory['follow_up_status']}",
    ]
    status = memory["follow_up_status"]
    if candidate["classification"] == "immediate_safety_concern":
        if status in {
            "caregiver_reported_improvement", "caregiver_reported_no_change",
            "professional_contact_reported",
        }:
            candidate["recommended_action"] += (
                " A caregiver-reported update is recorded, but it does not replace emergency assessment "
                "if the warning signs are present or may still be present."
            )
        elif status == "caregiver_reported_worsening":
            candidate["recommended_action"] += (
                " The caregiver also reports worsening; do not delay emergency medical assistance "
                "if these symptoms are present."
            )
        return candidate

    if status == "caregiver_reported_worsening":
        # A caregiver-reported worsening is a new safety-relevant signal. It can
        # raise the operational pathway, but it is still attributed and is not a diagnosis.
        if candidate["classification"] != "conflicting_evidence":
            candidate["classification"] = "prompt_professional_attention"
        candidate["urgency"] = "prompt"
        candidate["severity"] = "high"
        candidate["escalation_reason"] = (
            "The caregiver reports worsening since the previous decision; the cause is unknown."
        )
        candidate["rationale"] = (
            "A caregiver-reported worsening was recorded after the previous decision. "
            "This report is not independently verified; recommend appropriate professional review."
        )
        candidate["recommended_action"] = (
            "The caregiver reports worsening since the previous decision. Contact the person's "
            "healthcare professional promptly; use emergency services if emergency warning signs are present."
        )
    elif status == "professional_contact_reported":
        candidate["recommended_action"] = (
            "The caregiver reports contacting the person's healthcare professional. Record the advice "
            "or next step received and continue the planned review; this report does not independently "
            "verify the contact or the advice."
        )
    elif status == "caregiver_reported_improvement" and candidate["classification"] == "prompt_professional_attention":
        candidate["recommended_action"] = (
            "The caregiver reports improvement, but the earlier change met the attention threshold. "
            "Keep the planned professional review unless the healthcare professional advises otherwise; "
            "do not assume recovery."
        )
    elif status == "caregiver_reported_no_change" and candidate["classification"] == "prompt_professional_attention":
        candidate["recommended_action"] = (
            "The caregiver reports no change. Keep the recommended professional review and record "
            "any new or worsening signs."
        )
    elif status == "caregiver_reported_improvement":
        candidate["recommended_action"] = (
            "The caregiver reports improvement. Continue proportionate monitoring and record whether "
            "the change is sustained; do not assume recovery."
        )
    elif status == "action_planned":
        candidate["recommended_action"] += (
            " The caregiver reports that a next step was planned; whether it happened remains unknown."
        )
    elif status == "action_reported_taken":
        candidate["recommended_action"] += (
            " The caregiver reports taking the planned step; its effect has not been established."
        )
    elif status == "action_not_followed":
        candidate["recommended_action"] += (
            " The caregiver reports that the planned step was not completed; reassess whether follow-through is still needed."
        )
    elif status == "unable_to_act":
        candidate["recommended_action"] += (
            " The caregiver reports being unable to take the planned step; consider another practical route to appropriate support."
        )
    return candidate


def _persist_decision(db: Session, candidate: dict[str, Any], now: datetime) -> tuple[CareDecision, bool]:
    # Serialize decisions per person/scope so concurrent reconciliations cannot
    # create two competing successors for the same finding.
    bind = db.get_bind()
    if getattr(getattr(bind, "dialect", None), "name", None) == "postgresql":
        db.execute(
            text("SELECT pg_advisory_xact_lock(hashtextextended(:lock_key, 0))"),
            {"lock_key": f"cide-scope:{candidate['person_id']}:{candidate['scope_key']}"},
        )
    previous = db.query(CareDecision).filter(
        CareDecision.person_id == candidate["person_id"],
        CareDecision.decision_scope_key == candidate["scope_key"],
        CareDecision.decision_engine_version.is_not(None),
    ).order_by(CareDecision.created_at.desc(), CareDecision.id.asc()).first()
    if previous is not None:
        decision_chain_ids = [str(previous.id)]
        cursor = previous
        visited_decisions = {str(previous.id)}
        while cursor.supersedes_decision_id and len(decision_chain_ids) < 100:
            predecessor_id = str(cursor.supersedes_decision_id)
            if predecessor_id in visited_decisions:
                break
            visited_decisions.add(predecessor_id)
            cursor = db.query(CareDecision).filter(
                CareDecision.id == predecessor_id,
                CareDecision.person_id == candidate["person_id"],
                CareDecision.decision_engine_version.is_not(None),
            ).first()
            if cursor is None:
                break
            decision_chain_ids.append(str(cursor.id))
        outcomes = db.query(CareDecisionOutcome).filter(
            CareDecisionOutcome.person_id == candidate["person_id"],
            CareDecisionOutcome.decision_id.in_(decision_chain_ids),
        ).order_by(CareDecisionOutcome.created_at.desc(), CareDecisionOutcome.id.desc()).limit(500).all()
        outcomes.reverse()
        if outcomes:
            # Use the stable root decision as the memory anchor. Using the
            # latest successor ID would change the fingerprint on every replay.
            root_previous = cursor or previous
            memory = _decision_memory_summary(root_previous, outcomes)
            _apply_decision_memory(candidate, memory)

    fingerprint_payload = {
        key: candidate.get(key) for key in (
            "scope_key", "classification", "urgency", "severity", "confidence",
            "baseline_comparison", "evidence_assessment", "temporal_assessment",
            "contextual_factors", "known_information", "missing_information",
            "conflicting_information", "recommended_action", "evidence_ids", "source_snapshot",
        )
    }
    fingerprint_payload["engine_version"] = CIDE_ENGINE_VERSION
    fingerprint = _fingerprint(fingerprint_payload)
    if getattr(getattr(bind, "dialect", None), "name", None) == "postgresql":
        db.execute(
            text("SELECT pg_advisory_xact_lock(hashtextextended(:lock_key, 0))"),
            {"lock_key": f"cide:{candidate['person_id']}:{fingerprint}"},
        )
    existing = db.query(CareDecision).filter(
        CareDecision.person_id == candidate["person_id"],
        CareDecision.decision_fingerprint == fingerprint,
    ).first()
    if existing is not None:
        return existing, False
    row = CareDecision(
        id=str(uuid.uuid4()),
        person_id=candidate["person_id"],
        title=candidate["title"][:240],
        decision_text=(
            f"{candidate['title']}. {candidate['rationale']} "
            f"Next step: {candidate['recommended_action']}"
        ),
        decision_status="recorded",
        decided_at=now,
        recorded_at=now,
        context=json.dumps(candidate["contextual_factors"], ensure_ascii=False),
        evidence_ids=candidate["evidence_ids"],
        created_by_caregiver_id=None,
        decision_scope_key=candidate["scope_key"],
        decision_fingerprint=fingerprint,
        decision_engine_version=CIDE_ENGINE_VERSION,
        classification=candidate["classification"],
        urgency=candidate["urgency"],
        severity=candidate["severity"],
        confidence=candidate["confidence"],
        baseline_comparison=candidate["baseline_comparison"],
        evidence_assessment=candidate["evidence_assessment"],
        temporal_assessment=candidate["temporal_assessment"],
        contextual_factors=candidate["contextual_factors"],
        known_information=candidate["known_information"],
        missing_information=candidate["missing_information"],
        conflicting_information=candidate["conflicting_information"],
        recommended_action=candidate["recommended_action"],
        escalation_reason=candidate["escalation_reason"],
        source_snapshot=candidate["source_snapshot"],
        supersedes_decision_id=str(previous.id) if previous else None,
    )
    db.add(row)
    db.flush()
    return row, True


def _emergency_candidate(person_id: str, scope: str, refs: list[dict[str, str]],
                         signals: list[dict[str, str]], snapshot: dict[str, Any],
                         event_time: datetime | None, recorded_time: datetime | None,
                         evidence_ids: list[str]) -> dict[str, Any]:
    action = (
        "If any of these symptoms are happening now or may still be present, contact local emergency "
        "medical services immediately. Do not wait for another observation, baseline comparison, or AI response. "
        "If this describes a past event that has fully stopped, seek urgent professional guidance and clarify when it happened."
    )
    return {
        "person_id": person_id, "scope_key": scope, "title": "Possible emergency warning sign reported",
        "classification": "immediate_safety_concern", "urgency": "immediate", "severity": "critical",
        "confidence": None, "baseline_comparison": [],
        "evidence_assessment": [{
            "status": "reported",
            "note": "A deterministic safety phrase was found in a persisted care report; this is not a diagnosis.",
        }],
        "temporal_assessment": [{
            "occurred_at": _json(event_time), "recorded_at": _json(recorded_time),
        }],
        "contextual_factors": [],
        "known_information": [{"type": "reported_warning_signs", "signals": signals}],
        "missing_information": [{
            "type": "current_status", "question": "Are these symptoms happening now or still present?",
        }],
        "conflicting_information": [],
        "recommended_action": action,
        "escalation_reason": "A possible emergency warning sign was reported; safety guidance must not wait for longitudinal analysis.",
        "evidence_ids": sorted(set(evidence_ids)),
        "source_snapshot": {**snapshot, "source_refs": refs, "emergency_signals": signals,
                            "screening_rule_version": "cide-emergency-screen.v1"},
        "rationale": "A possible emergency warning sign was reported. SolenOS cannot determine the cause or diagnose the person.",
    }


def _candidate_for_findings(person_id: str, scope_key: str, title: str,
                            situation: Situation | None, changes: list[Change],
                            patterns: list[Pattern], assessments: list[SignificanceAssessment],
                            conflicts: list[Contradiction], questions: list[OpenQuestion],
                            gaps: list[InformationGap],
                            contextual_records: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    source_ids = {
        str(value) for row in changes for value in (row.evidence_ids or []) if value
    } | {
        str(value) for row in patterns for value in (row.event_ids or []) if value
    }
    if situation is not None:
        source_ids.update(str(value) for value in (situation.signal_ids or []) if value)
    subjects = {(str(row.subject_type), str(row.subject_id)) for row in changes}
    local_conflicts = [
        row for row in conflicts
        if (str(row.subject_type), str(row.subject_id)) in subjects
        or bool(source_ids & {str(v) for v in (row.evidence_ids or []) if v})
    ]
    local_questions = [
        row for row in questions
        if (str(row.subject_type), str(row.subject_id)) in subjects
        or bool(source_ids & {str(v) for v in (row.evidence_ids or []) if v})
    ]
    local_gaps = [
        row for row in gaps
        if (str(row.subject_type), str(row.subject_id)) in subjects
        or bool(source_ids & {str(v) for v in (row.evidence_ids or []) if v})
    ]

    state = _enum(situation.state) if situation is not None else None
    situation_type = _enum(situation.situation_type) if situation is not None else None
    evidence_states = {_enum(row.evidence_status) for row in assessments}
    verdicts = {_enum(row.verdict) for row in assessments}
    meaningful_candidate = any(
        _enum(row.verdict) == "meaningful_candidate" for row in assessments
    )
    attention_candidate = any(bool(row.attention_candidate) for row in assessments)
    follow_up_candidate = any(bool(row.follow_up_candidate) for row in assessments)
    possible_improvement = (
        state == "improving" or situation_type == "recovery_trajectory"
        or any(_enum(row.pattern_type) == "recovery" for row in patterns)
        or any(_enum(row.change_type) == "recovery" for row in changes)
    )
    if local_conflicts or "contradictory" in evidence_states:
        classification, urgency, severity = "conflicting_evidence", "clarification", "high"
        rationale = "Relevant care reports conflict; preserve both accounts and request human clarification."
    elif state == "worsening":
        classification, urgency, severity = "prompt_professional_attention", "prompt", "high"
        rationale = "The persisted care situation is marked as worsening; recommend appropriate professional review."
    elif (state == "unknown" or "insufficient_evidence" in verdicts
          or local_questions or local_gaps or not assessments):
        classification, urgency, severity = "clarification_required", "clarification", "review"
        rationale = "The available evidence is incomplete or uncertain. Ask only for information that could change the next care step."
    elif possible_improvement:
        classification, urgency, severity = "positive_change", "routine", "normal"
        rationale = "The available records indicate a possible improvement. Confirm whether it is sustained; do not declare recovery."
    elif attention_candidate:
        classification, urgency, severity = "prompt_professional_attention", "prompt", "high"
        rationale = "The existing significance assessment's attention threshold is met; recommend appropriate professional review without diagnosing the cause."
    elif meaningful_candidate and patterns:
        classification, urgency, severity = "emerging_pattern", "review", "moderate"
        rationale = "A meaningful change and related persisted pattern are present, but the significance engine's higher attention threshold is not met. Show dated evidence and continue review."
    elif meaningful_candidate or follow_up_candidate:
        classification, urgency, severity = "continue_monitoring", "routine", "normal"
        rationale = "A change candidate is recorded, but current evidence does not meet the established attention threshold. Continue proportionate monitoring and reassess if it persists or worsens."
    else:
        classification, urgency, severity = "continue_monitoring", "routine", "normal"
        rationale = "No immediate action is established by these findings. Continue proportionate monitoring; this is not a statement that the person is well."

    actions = {
        "conflicting_evidence": "Keep the conflicting reports visible and ask the caregiver to clarify which account is current.",
        "positive_change": "Record the supporting observations and continue monitoring whether the improvement is sustained.",
        "clarification_required": "Ask one short question about the missing detail that would most change the interpretation.",
        "prompt_professional_attention": "Contact the person's healthcare professional for an appropriate assessment; prepare the dated supporting observations.",
        "emerging_pattern": "Review the dated observations and consider contacting the person's healthcare professional; prepare an evidence-backed summary.",
        "continue_monitoring": "Continue proportionate monitoring and reassess when new evidence is recorded.",
    }
    confidence_values = [float(row.evidence_confidence) for row in assessments if row.evidence_confidence is not None]
    evidence_assessment = [{
        "assessment_id": str(row.id), "verdict": _enum(row.verdict),
        "status": _enum(row.evidence_status), "evidence_confidence": row.evidence_confidence,
        "attention_candidate": bool(row.attention_candidate),
        "follow_up_candidate": bool(row.follow_up_candidate),
        "confidence_interpretation": "Evidence-strength metadata, not a clinical probability.",
        "dimensions": _json(row.dimensions or []), "explanation": row.explanation,
        "algorithm_version": row.algorithm_version, "evidence_fingerprint": row.evidence_fingerprint,
        "source_snapshot": _json(row.source_snapshot),
    } for row in assessments]
    baseline_comparison = [{
        "change_id": str(row.id), "baseline_id": row.baseline_id,
        "previous_state": row.previous_state, "current_state": row.current_state,
        "baseline_coverage_status": row.baseline_coverage_status,
        "current_coverage_status": row.current_coverage_status,
        "baseline_coverage_fraction": row.baseline_coverage_fraction,
        "current_coverage_fraction": row.current_coverage_fraction,
    } for row in changes]
    temporal = [{
        "change_id": str(row.id),
        "comparison_window_start": _json(row.comparison_window_start),
        "comparison_window_end": _json(row.comparison_window_end),
        "persistence_days": row.persistence_days, "is_persistent": row.is_persistent,
    } for row in changes]
    contextual = []
    for row in assessments:
        contextual.extend(str(v) for v in (row.possible_context or []) if v)
    if situation is not None:
        contextual.extend(str(v) for v in (situation.context or []) if v)
        contextual.extend(str(v) for v in (situation.alternative_interpretations or []) if v)
    nearby_context = contextual_records or []
    contextual.extend(str(row.get("summary")) for row in nearby_context if row.get("summary"))

    missing = [
        {"type": "open_question", "id": str(row.id), "question": row.question}
        for row in local_questions
    ] + [
        {"type": "information_gap", "id": str(row.id), "field": row.field, "description": row.description}
        for row in local_gaps
    ]
    conflicting = [{
        "id": str(row.id), "field": row.field, "description": row.description,
        "resolution_status": row.resolution_status, "evidence_ids": list(row.evidence_ids or []),
    } for row in local_conflicts]
    known = ([{"type": "situation", "title": situation.title, "state": state}]
             if situation is not None else [])
    known.extend({
        "type": "change", "subject_type": row.subject_type, "change_type": _enum(row.change_type),
        "previous_state": row.previous_state, "current_state": row.current_state,
        "explanation": row.explanation,
    } for row in changes)
    known.extend({
        "type": "contextual_record",
        "title": f"{', '.join(row.get('categories') or ['Care'])} context",
        "explanation": row.get("summary"),
        "source_type": row.get("source_type"),
        "source_id": row.get("source_id"),
        "epistemic_state": row.get("epistemic_state"),
    } for row in nearby_context)
    snapshot = {
        "situation_refs": [{"source_type": "situation", "source_id": str(situation.id)}] if situation else [],
        "change_refs": [{"source_type": "change", "source_id": str(row.id)} for row in changes],
        "pattern_refs": [{"source_type": "pattern", "source_id": str(row.id)} for row in patterns],
        "source_refs": [
            {"source_type": "change_source", "source_id": str(value)}
            for row in changes for value in (row.evidence_ids or []) if value
        ],
        "assessments": evidence_assessment,
        "conflict_refs": [{"source_type": "contradiction", "source_id": str(row.id)} for row in local_conflicts],
        "open_question_refs": [{"source_type": "open_question", "source_id": str(row.id)} for row in local_questions],
        "information_gap_refs": [{"source_type": "information_gap", "source_id": str(row.id)} for row in local_gaps],
        "situation_state": state, "situation_type": situation_type,
        "contextual_records": nearby_context,
    }
    return {
        "person_id": person_id, "scope_key": scope_key, "title": title,
        "classification": classification, "urgency": urgency, "severity": severity,
        "confidence": min(confidence_values) if confidence_values else None,
        "baseline_comparison": baseline_comparison, "evidence_assessment": evidence_assessment,
        "temporal_assessment": temporal, "contextual_factors": list(dict.fromkeys(contextual)),
        "known_information": known, "missing_information": missing,
        "conflicting_information": conflicting, "recommended_action": actions[classification],
        "escalation_reason": rationale if urgency in {"prompt", "immediate"} else None,
        "evidence_ids": sorted(source_ids), "source_snapshot": snapshot, "rationale": rationale,
    }


def evaluate_cide_for_person(db: Session, person_id: str,
                             reference_time: datetime | None = None) -> dict[str, Any]:
    """Run safety screening, reconcile situations, and persist versioned decisions.

    The caller owns the transaction. Replays are fingerprint-idempotent.
    """
    now = _utc(reference_time) or datetime.now(timezone.utc)
    created_ids: list[str] = []
    evaluated_ids: list[str] = []

    # Emergency screen first. It does not depend on a baseline, LLM, or situation.
    events = db.query(CareEvent).filter(CareEvent.person_id == person_id).order_by(
        CareEvent.recorded_at.desc(), CareEvent.id.asc()
    ).limit(200).all()
    for row in events:
        if (_enum(row.status) or "").casefold() in RETIRED:
            continue
        signals = detect_emergency_signals(" ".join((row.title or "", row.description or "")))
        if not signals:
            continue
        refs = [{"source_type": "care_event", "source_id": str(row.id)}]
        evidence_ids = [str(row.id), *[str(v) for v in (row.evidence_ids or []) if v]]
        candidate = _emergency_candidate(
            person_id, f"emergency:event:{row.id}", refs, signals,
            {"event_type": row.event_type, "event_title": row.title,
             "occurred_at": _json(row.occurred_at), "recorded_at": _json(row.recorded_at),
             "time_precision": getattr(row, "occurred_at_precision", None),
             "evidence_ids": list(row.evidence_ids or [])},
            row.occurred_at, row.recorded_at, evidence_ids,
        )
        decision, created = _persist_decision(db, candidate, now)
        evaluated_ids.append(str(decision.id))
        if created:
            created_ids.append(str(decision.id))

    # Companion-accepted assertions can carry reports without a CareEvent row.
    assertions = db.query(CareAssertion).filter(CareAssertion.person_id == person_id).order_by(
        CareAssertion.recorded_at.desc(), CareAssertion.id.asc()
    ).limit(200).all()
    for row in assertions:
        if (_enum(row.assertion_status) or "").casefold() in RETIRED:
            continue
        signals = detect_emergency_signals(" ".join((
            row.asserted_value or "", row.source_text or "", row.source_label or "",
        )))
        if not signals:
            continue
        refs = [{"source_type": "care_assertion", "source_id": str(row.id)}]
        evidence_ids = [str(row.id), *[str(v) for v in (row.evidence_ids or []) if v]]
        candidate = _emergency_candidate(
            person_id, f"emergency:assertion:{row.id}", refs, signals,
            {"subject_type": row.subject_type, "subject_id": row.subject_id,
             "field": row.field, "assertion_status": row.assertion_status,
             "epistemic_state": row.epistemic_state, "asserted_value": row.asserted_value,
             "observed_at": _json(row.observed_at), "recorded_at": _json(row.recorded_at),
             "evidence_ids": list(row.evidence_ids or [])},
            row.observed_at, row.recorded_at, evidence_ids,
        )
        decision, created = _persist_decision(db, candidate, now)
        evaluated_ids.append(str(decision.id))
        if created:
            created_ids.append(str(decision.id))

    # Reuse the existing situation formation engine. No LLM is called here.
    from app.services.situation_formation import detect_situations
    detect_situations(db, person_id, now)
    db.flush()

    changes = db.query(Change).filter(
        Change.person_id == person_id, Change.is_active.is_(True)
    ).order_by(Change.created_at.desc(), Change.id.asc()).limit(300).all()
    patterns = db.query(Pattern).filter(
        Pattern.person_id == person_id, Pattern.is_active.is_(True)
    ).order_by(Pattern.created_at.desc(), Pattern.id.asc()).limit(300).all()
    situations = db.query(Situation).filter(
        Situation.person_id == person_id, Situation.is_active.is_(True)
    ).order_by(Situation.created_at.desc(), Situation.id.asc()).limit(200).all()
    change_ids = [str(row.id) for row in changes]
    contextual_source_records = load_cide_context_records(db, person_id) if (changes or situations) else []
    assessments = db.query(SignificanceAssessment).filter(
        SignificanceAssessment.person_id == person_id,
        SignificanceAssessment.is_active.is_(True),
        SignificanceAssessment.target_type == "change",
        SignificanceAssessment.target_id.in_(change_ids) if change_ids else text("1=0"),
    ).order_by(SignificanceAssessment.created_at.desc(), SignificanceAssessment.id.asc()).all()
    assessment_by_change: dict[str, SignificanceAssessment] = {}
    for row in assessments:
        assessment_by_change.setdefault(str(row.target_id), row)

    conflicts = [
        row for row in db.query(Contradiction).filter(
            Contradiction.person_id == person_id
        ).order_by(Contradiction.created_at.desc()).limit(100).all()
        if str(row.resolution_status or "").casefold() not in CLOSED_CONFLICT
    ]
    questions = [
        row for row in db.query(OpenQuestion).filter(
            OpenQuestion.person_id == person_id
        ).order_by(OpenQuestion.asked_at.desc()).limit(100).all()
        if str(row.status or "").casefold() not in CLOSED_QUESTION
    ]
    gaps = [
        row for row in db.query(InformationGap).filter(
            InformationGap.person_id == person_id
        ).order_by(InformationGap.created_at.desc()).limit(100).all()
        if _enum(row.lifecycle_status) not in CLOSED_GAP
    ]

    for situation in situations:
        linked_changes = [row for row in changes if str(row.id) in {str(v) for v in (situation.change_ids or [])}]
        linked_patterns = [row for row in patterns if str(row.id) in {str(v) for v in (situation.pattern_ids or [])}]
        linked_assessments = [
            assessment_by_change[str(row.id)] for row in linked_changes
            if str(row.id) in assessment_by_change
        ]
        if linked_changes:
            scope = f"situation:{_enum(situation.situation_type)}:{linked_changes[0].subject_type}:{linked_changes[0].subject_id}"
        else:
            scope = f"situation:{_enum(situation.situation_type)}:{situation.id}"
        nearby_context = select_cide_context_for_findings(
            contextual_source_records, linked_changes, situation, now, linked_patterns,
        )
        candidate = _candidate_for_findings(
            person_id, scope, situation.title or "Care situation requires review",
            situation, linked_changes, linked_patterns, linked_assessments,
            conflicts, questions, gaps, nearby_context,
        )
        decision, created = _persist_decision(db, candidate, now)
        evaluated_ids.append(str(decision.id))
        if created:
            created_ids.append(str(decision.id))

    # Always retain a separate decision per active change. An improving finding
    # in one domain must never mask deterioration in another finding.
    for change in changes:
        assessment = assessment_by_change.get(str(change.id))
        linked_patterns = [
            row for row in patterns
            if str(change.id) in {str(v) for v in (row.change_ids or [])}
            or bool({str(v) for v in (change.evidence_ids or [])}
                    & {str(v) for v in (row.event_ids or [])})
        ]
        nearby_context = select_cide_context_for_findings(
            contextual_source_records, [change], None, now, linked_patterns,
        )
        candidate = _candidate_for_findings(
            person_id, f"change:{change.subject_type}:{change.subject_id}",
            change.explanation or f"Change in {change.subject_type}",
            None, [change], linked_patterns, [assessment] if assessment else [],
            conflicts, questions, gaps, nearby_context,
        )
        decision, created = _persist_decision(db, candidate, now)
        evaluated_ids.append(str(decision.id))
        if created:
            created_ids.append(str(decision.id))

    # Never emit a reassuring no-change conclusion unless every current baseline
    # explicitly records complete history and covered observation windows.
    if not situations and not changes and not patterns and not conflicts and not questions and not gaps:
        baselines = db.query(Baseline).filter(
            Baseline.person_id == person_id, Baseline.is_active.is_(True)
        ).all()
        if baselines and all(
            str(row.coverage_status or "").casefold() == "covered"
            and str(row.history_completeness or "").casefold() == "complete"
            and _enum(row.confidence) in {"high", "moderate"}
            for row in baselines
        ):
            refs = [{
                "baseline_id": str(row.id), "subject_type": row.subject_type,
                "subject_id": row.subject_id, "evidence_ids": list(row.evidence_ids or []),
            } for row in baselines]
            candidate = {
                "person_id": person_id, "scope_key": "person:covered-baselines:no-change",
                "title": "No meaningful change detected in covered baseline dimensions",
                "classification": "no_meaningful_change_detected", "urgency": "routine",
                "severity": "normal", "confidence": None, "baseline_comparison": refs,
                "evidence_assessment": [{"status": "covered", "note": "All persisted baseline dimensions were explicitly marked covered and complete."}],
                "temporal_assessment": [], "contextual_factors": [], "known_information": [],
                "missing_information": [], "conflicting_information": [],
                "recommended_action": "Continue ordinary monitoring. This is limited to baseline dimensions with documented coverage and does not rule out unreported changes.",
                "escalation_reason": None,
                "evidence_ids": sorted({str(v) for row in baselines for v in (row.evidence_ids or []) if v}),
                "source_snapshot": {"baseline_refs": refs},
                "rationale": "No meaningful deviation is established in dimensions with documented baseline coverage. This is not a clinical assessment.",
            }
            decision, created = _persist_decision(db, candidate, now)
            evaluated_ids.append(str(decision.id))
            if created:
                created_ids.append(str(decision.id))

    db.flush()
    return {
        "engine_version": CIDE_ENGINE_VERSION, "person_id": person_id,
        "evaluated_at": now.isoformat(), "created_count": len(created_ids),
        "created_decision_ids": created_ids,
        "decision_ids": list(dict.fromkeys(evaluated_ids)),
        "emergency_screen_ran": True, "ai_required_for_emergency_screen": False,
        "evaluation_status": "decisions_created" if evaluated_ids else "insufficient_evidence_or_no_findings",
    }
