"""Deterministic emergency screen for care-event and assertion records.

Run this before longitudinal decision aggregation in its own savepoint. That
allows a detected warning decision to survive a later CIDE aggregation failure
without making the caregiver's source-record transaction depend on CIDE.
"""
from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy.orm import Session

from app.models.care import CareEvent
from app.models.care_continuity import CareAssertion
from app.services.cide_decision_engine import (
    RETIRED,
    _emergency_candidate,
    _enum,
    _json,
    _persist_decision,
    detect_emergency_signals,
)


def screen_emergency_care_events_and_assertions(
    db: Session, person_id: str, reference_time: datetime | None = None,
) -> dict:
    now = reference_time or datetime.now(timezone.utc)
    created: list[str] = []
    evaluated: list[str] = []

    events = db.query(CareEvent).filter(
        CareEvent.person_id == person_id,
    ).order_by(CareEvent.recorded_at.desc(), CareEvent.id.asc()).limit(200).all()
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
            {
                "event_type": row.event_type, "event_title": row.title,
                "occurred_at": _json(row.occurred_at),
                "recorded_at": _json(row.recorded_at),
                "time_precision": getattr(row, "occurred_at_precision", None),
                "evidence_ids": list(row.evidence_ids or []),
            },
            row.occurred_at, row.recorded_at, evidence_ids,
        )
        decision, was_created = _persist_decision(db, candidate, now)
        evaluated.append(str(decision.id))
        if was_created:
            created.append(str(decision.id))

    assertions = db.query(CareAssertion).filter(
        CareAssertion.person_id == person_id,
    ).order_by(CareAssertion.recorded_at.desc(), CareAssertion.id.asc()).limit(200).all()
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
            {
                "subject_type": row.subject_type, "subject_id": row.subject_id,
                "field": row.field, "assertion_status": row.assertion_status,
                "epistemic_state": row.epistemic_state, "asserted_value": row.asserted_value,
                "observed_at": _json(row.observed_at),
                "recorded_at": _json(row.recorded_at),
                "evidence_ids": list(row.evidence_ids or []),
            },
            row.observed_at, row.recorded_at, evidence_ids,
        )
        decision, was_created = _persist_decision(db, candidate, now)
        evaluated.append(str(decision.id))
        if was_created:
            created.append(str(decision.id))

    db.flush()
    return {"created_count": len(created), "created_decision_ids": created, "decision_ids": evaluated}
