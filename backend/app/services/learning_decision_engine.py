"""Deterministic, privacy-bounded improvement decision assessment.

This is a product-quality prioritization aid, not a statistical risk model,
clinical inference engine, or estimate of caregiver harm. It consumes only
k-anonymous aggregates and never reads care-record content.
"""
from __future__ import annotations

import math
import uuid
from datetime import datetime, timedelta, timezone

from sqlalchemy.orm import Session
from sqlalchemy import and_, or_, text
from sqlalchemy.dialects.postgresql import insert as pg_insert

from app.models.learning_system import LearningAggregate, ProductUsageEvent
from app.models.learning_decision import LearningDecision
from app.services.learning_impact_assessment import assess_product_impact
from app.services.learning_strategy_engine import propose_strategy_options

ALGORITHM_VERSION = "improvement-decision-v2"
MIN_DISTINCT_PEOPLE = 5
WINDOW_DAYS = 30
_DECISION_ASSESSMENT_LOCK_KEY = 7_201_003

# Severity is a review-priority rubric, not an assertion that the event caused harm.
_EVENT_PROFILES = {
    "api_write_failed": (5, "write_reliability", "Investigate failed writes, retry safety and user-visible recovery."),
    "save_failed": (5, "write_reliability", "Trace save failures through validation, persistence and recovery."),
    "document_extraction_failed": (4, "document_intelligence", "Inspect extraction quality, fallback paths and review burden."),
    "retrieval_empty": (4, "information_retrieval", "Inspect retrieval coverage, indexing freshness and missing-context handling."),
    "workflow_abandoned": (3, "workflow_completion", "Inspect the last successful stage and identify avoidable friction."),
    "validation_failed": (3, "input_quality", "Inspect validation messages, input constraints and correction burden."),
    "navigation_repeated": (2, "usability", "Inspect repeated navigation and backtracking before assuming the caregiver is stuck."),
    "ai_suggestion_rejected": (2, "human_ai_review", "Review why suggestions are rejected; do not treat rejection alone as model failure."),
    "ai_suggestion_corrected": (2, "human_ai_review", "Review correction patterns; preserve caregiver authority and avoid assuming model error."),
    "document_review_corrected": (2, "document_review", "Inspect correction categories and review effort without reading document content."),
}
_FEEDBACK_PROFILES = {
    "confusing": (3, "usability", "Review the affected workflow for unclear language and navigation."),
    "difficult": (3, "caregiver_burden", "Inspect the workflow for avoidable steps, repetition and time cost."),
    "missing_feature": (2, "capability_gap", "Validate the unmet workflow before committing to a new feature."),
    "incorrect_ai": (4, "human_ai_review", "Audit the relevant suggestion pathway and its correction safeguards."),
    "missing_context": (4, "context_continuity", "Inspect context retrieval, provenance and missing-evidence handling."),
    "too_many_questions": (3, "interaction_burden", "Measure clarification burden and test whether existing evidence can answer safely."),
    "document_problem": (3, "document_intelligence", "Inspect document ingestion, extraction and review stages."),
    "help_improve": (1, "unspecified_feedback", "Clarify the workflow and failure mode before proposing a code change."),
    "human_validation": (1, "human_validation", "Review the specific validation point; human review is not itself a defect."),
    "other": (1, "unspecified_feedback", "Classify the issue before proposing a product intervention."),
}

def _profile(event_name: str):
    if event_name.startswith("recurrence_"):
        return _EVENT_PROFILES.get(event_name[len("recurrence_"):])
    if event_name.startswith("feedback_"):
        return _FEEDBACK_PROFILES.get(event_name[len("feedback_"):])
    return _EVENT_PROFILES.get(event_name)

def matched_attempt_metrics(rows, task_key: str) -> dict:
    """Measure completed task instances with at least one matched failure.

    A task enters the denominator only when a start and terminal event share
    person, caregiver and task_instance_id. Open/incomplete tasks and orphan
    failures are excluded. Only aggregate counts leave this function.
    """
    instances = {}
    for row in rows:
        person_id, caregiver_id, task_instance_id, event_name = row[:4]
        elapsed_ms = row[4] if len(row) > 4 else None
        if not person_id or not caregiver_id or not task_instance_id:
            continue
        if event_name not in {"workflow_started", "workflow_completed", "save_failed"}:
            continue
        key = (str(person_id), str(caregiver_id), str(task_instance_id))
        state = instances.setdefault(key, {"started": False, "completed": False, "failed": False, "elapsed_ms": None})
        if event_name == "workflow_started":
            state["started"] = True
        elif event_name == "workflow_completed":
            state["completed"] = True
            if isinstance(elapsed_ms, (int, float)) and 0 <= elapsed_ms <= 30 * 60 * 1000:
                state["elapsed_ms"] = int(elapsed_ms)
        elif event_name == "save_failed":
            state["failed"] = True
            if isinstance(elapsed_ms, (int, float)) and 0 <= elapsed_ms <= 30 * 60 * 1000:
                state["elapsed_ms"] = int(elapsed_ms)

    terminal = {
        key: state for key, state in instances.items()
        if state["started"] and (state["completed"] or state["failed"])
    }
    people = {key[0] for key in terminal}
    denominator = len(terminal)
    failures = sum(1 for state in terminal.values() if state["failed"])
    timed = [(key, state["elapsed_ms"]) for key, state in terminal.items() if state["elapsed_ms"] is not None]
    timed_people = {key[0] for key, _ in timed}
    timed_values = sorted(value for _, value in timed)
    median_elapsed_ms = (
        float(timed_values[len(timed_values) // 2])
        if len(timed_values) % 2
        else (timed_values[len(timed_values) // 2 - 1] + timed_values[len(timed_values) // 2]) / 2.0
    ) if len(timed_people) >= MIN_DISTINCT_PEOPLE and timed_values else None
    available = len(people) >= MIN_DISTINCT_PEOPLE and denominator > 0
    return {
        "available": available,
        "task_key": task_key,
        "terminal_task_count": denominator if available else None,
        "tasks_with_failure": failures if available else None,
        "distinct_people": len(people),
        "task_failure_rate_pct": round((failures / denominator) * 100.0, 2) if available else None,
        "elapsed_task_count": len(timed_values) if median_elapsed_ms is not None else None,
        "elapsed_distinct_people": len(timed_people),
        "median_task_elapsed_seconds": round(median_elapsed_ms / 1000.0, 2) if median_elapsed_ms is not None else None,
        "elapsed_measurement": "client_wall_clock_elapsed_not_active_effort" if median_elapsed_ms is not None else None,
        "measurement": "matched_started_and_terminal_task_instances",
        "unavailable_reason": None if available else (
            "matched_attempt_population_below_k" if denominator else "no_matched_terminal_attempts"
        ),
    }


TASK_DENOMINATOR_KEYS = {
    "daily_care": "record_daily_update",
    "documents": "document_upload",
    "appointments": "appointment_action",
    "handoffs": "handoff_action",
    "companion": "companion_action",
}


def task_denominator_key_for_workflow(workflow: str) -> str | None:
    """Return a single semantically bounded task family per workflow."""
    return TASK_DENOMINATOR_KEYS.get(workflow)


def _matched_attempt_metrics(db: Session, aggregate: LearningAggregate) -> dict | None:
    """Load coarse task-event tuples only for explicitly instrumented workflows."""
    if aggregate.event_name != "save_failed":
        return None
    task_key = task_denominator_key_for_workflow(aggregate.workflow)
    if task_key is None:
        return None
    task_instance = ProductUsageEvent.properties["task_instance_id"].as_string()
    task_name = ProductUsageEvent.properties["task_key"].as_string()
    elapsed_ms = ProductUsageEvent.properties["task_elapsed_ms"].as_integer()
    rows = db.query(
        ProductUsageEvent.person_id,
        ProductUsageEvent.caregiver_id,
        task_instance,
        ProductUsageEvent.event_name,
        elapsed_ms,
    ).filter(
        ProductUsageEvent.workflow == aggregate.workflow,
        or_(
            and_(
                ProductUsageEvent.event_name == "workflow_started",
                ProductUsageEvent.occurred_at >= aggregate.window_start - timedelta(minutes=30),
            ),
            and_(
                ProductUsageEvent.event_name.in_(("workflow_completed", "save_failed")),
                ProductUsageEvent.occurred_at >= aggregate.window_start,
            ),
        ),
        ProductUsageEvent.occurred_at <= aggregate.window_end,
        task_name == task_key,
        task_instance.isnot(None),
    ).all()
    return matched_attempt_metrics(rows, task_key)


def assess_aggregate(
    aggregate: LearningAggregate,
    now: datetime | None = None,
    attempt_metrics: dict | None = None,
) -> dict | None:
    """Return an explainable priority assessment; None means not a weakness signal."""
    now = now or datetime.now(timezone.utc)
    if aggregate.distinct_people < MIN_DISTINCT_PEOPLE or aggregate.minimum_subject_threshold < MIN_DISTINCT_PEOPLE:
        return None
    if aggregate.window_end < now - timedelta(days=WINDOW_DAYS) or aggregate.event_count <= 0:
        return None
    profile = _profile(aggregate.event_name)
    if profile is None:
        return None
    severity, weakness_type, recommendation = profile
    event_count = int(aggregate.event_count)
    people = int(aggregate.distinct_people)

    # A transparent ordinal score: severity + observed recurrence + breadth.
    # Matched task failure rates are evidence context only, never a score input.
    # Each workflow has one explicit task family; this prevents cross-workflow mixing.
    recurrence_points = min(20.0, math.log2(event_count + 1) * 4.0)
    breadth_points = min(20.0, math.log2(people + 1) * 4.0)
    severity_points = float(severity * 12)
    score = int(round(min(100.0, severity_points + recurrence_points + breadth_points)))
    band = "critical" if score >= 90 else "high" if score >= 70 else "medium" if score >= 45 else "low"

    attempt_metrics = attempt_metrics or {"available": False}
    gaps = [
        "caregiver_outcome_not_directly_measured",
        "causal_attribution_not_established",
        "event_taxonomy_severity_is_a_review_rubric",
    ]
    if aggregate.event_name == "save_failed":
        if not attempt_metrics.get("available"):
            gaps.append("attempt_denominator_missing")
            if attempt_metrics.get("unavailable_reason") == "matched_attempt_population_below_k":
                gaps.append("matched_attempt_population_below_k")
    else:
        gaps.append("attempt_denominator_missing")
    if aggregate.event_name in {"ai_suggestion_corrected", "ai_suggestion_rejected", "document_review_corrected", "recurrence_ai_suggestion_corrected", "recurrence_ai_suggestion_rejected", "recurrence_document_review_corrected"}:
        gaps.append("human_correction_may_be_appropriate_oversight_not_a_product_defect")
    if aggregate.event_name.startswith("recurrence_"):
        gaps.append("derived_from_caregiver_scoped_recurrence_signals_and_may_overlap_usage_event_aggregate")

    impact_assessment = assess_product_impact(aggregate.event_name, aggregate.workflow, event_count, people)
    if attempt_metrics.get("available"):
        impact_assessment = {
            **impact_assessment,
            "matched_task_measurement": {
                "terminal_task_count": attempt_metrics["terminal_task_count"],
                "tasks_with_failure": attempt_metrics["tasks_with_failure"],
                "task_failure_rate_pct": attempt_metrics["task_failure_rate_pct"],
                "distinct_people": attempt_metrics["distinct_people"],
                "task_key": attempt_metrics["task_key"],
            },
            "measured_caregiver_impact": False,
            "causal_effect_established": False,
            "missing_evidence": [
                item for item in impact_assessment.get("missing_evidence", [])
                if item != "matched_workflow_attempt_denominator"
            ],
        }
    strategy_options = propose_strategy_options(weakness_type)
    return {
        "algorithm_version": ALGORITHM_VERSION,
        "priority_score": score,
        "priority_band": band,
        "weakness_type": weakness_type,
        "severity_rubric": severity,
        "recurrence_points": round(recurrence_points, 2),
        "breadth_points": round(breadth_points, 2),
        "recommendation": recommendation,
        "evidence_quality": "limited",
        "impact_assessment": impact_assessment,
        "strategy_options": strategy_options,
        "evidence_gaps": gaps,
        "evidence_snapshot": {
            "workflow": aggregate.workflow,
            "event_name": aggregate.event_name,
            "event_count": event_count,
            "distinct_people": people,
            "minimum_subject_threshold": int(aggregate.minimum_subject_threshold),
            "window_start": aggregate.window_start.date().isoformat(),
            "window_end": aggregate.window_end.date().isoformat(),
            "population_digest_present": bool(aggregate.subject_population_digest),
            "source_kind": "caregiver_recurrence_aggregate" if aggregate.event_name.startswith("recurrence_") else "usage_or_feedback_aggregate",
            "attempt_denominator_available": bool(attempt_metrics.get("available")),
            "terminal_task_count": attempt_metrics.get("terminal_task_count"),
            "tasks_with_failure": attempt_metrics.get("tasks_with_failure"),
            "task_failure_rate_pct": attempt_metrics.get("task_failure_rate_pct"),
            "median_task_elapsed_seconds": attempt_metrics.get("median_task_elapsed_seconds"),
            "elapsed_task_count": attempt_metrics.get("elapsed_task_count"),
            "elapsed_distinct_people": attempt_metrics.get("elapsed_distinct_people", 0),
            "elapsed_measurement": attempt_metrics.get("elapsed_measurement"),
            "attempt_distinct_people": attempt_metrics.get("distinct_people", 0),
            "attempt_measurement": attempt_metrics.get("measurement"),
            "attempt_task_key": attempt_metrics.get("task_key"),
            "attempt_unavailable_reason": attempt_metrics.get("unavailable_reason"),
        },
    }

def assess_learning_decisions(db: Session, now: datetime | None = None) -> dict[str, int]:
    """Upsert current candidate decisions from eligible aggregates.

    Decisions are refreshed only while still candidates. A reviewer disposition
    is preserved; changes to source evidence invalidate the prior disposition.
    """
    now = now or datetime.now(timezone.utc)
    if db.get_bind().dialect.name == "postgresql":
        db.execute(text("SELECT pg_advisory_xact_lock(:lock_key)"), {"lock_key": _DECISION_ASSESSMENT_LOCK_KEY})
    since = now - timedelta(days=WINDOW_DAYS)
    aggregates = db.query(LearningAggregate).filter(
        LearningAggregate.window_end >= since,
        LearningAggregate.distinct_people >= MIN_DISTINCT_PEOPLE,
        LearningAggregate.minimum_subject_threshold >= MIN_DISTINCT_PEOPLE,
    ).order_by(LearningAggregate.window_end.desc()).limit(500).all()
    created = refreshed = skipped = 0
    base_aggregate_keys = {
        (item.workflow, item.event_name)
        for item in aggregates
        if not item.event_name.startswith("recurrence_")
    }
    for aggregate in aggregates:
        if aggregate.event_name.startswith("recurrence_"):
            base_event_name = aggregate.event_name[len("recurrence_"):]
            # Recurrence signals are derived from the same usage events. When
            # the raw event aggregate exists, use it as the canonical decision
            # source and avoid double-ranking the same failures.
            if (aggregate.workflow, base_event_name) in base_aggregate_keys:
                skipped += 1
                continue
        attempt_metrics = _matched_attempt_metrics(db, aggregate)
        result = assess_aggregate(aggregate, now, attempt_metrics=attempt_metrics)
        if result is None:
            skipped += 1
            continue
        fingerprint = f"{ALGORITHM_VERSION}:{aggregate.fingerprint}"
        snapshot = result["evidence_snapshot"]
        dimensions = {k: result[k] for k in ("severity_rubric", "recurrence_points", "breadth_points")}
        inserted = db.execute(pg_insert(LearningDecision.__table__).values(
            id=str(uuid.uuid4()),
            aggregate_id=aggregate.id,
            fingerprint=fingerprint,
            algorithm_version=ALGORITHM_VERSION,
            priority_score=result["priority_score"],
            priority_band=result["priority_band"],
            weakness_type=result["weakness_type"],
            evidence_quality=result["evidence_quality"],
            impact_assessment=result["impact_assessment"],
            strategy_options=result["strategy_options"],
            population_digest=aggregate.subject_population_digest,
            dimensions=dimensions,
            evidence_snapshot=snapshot,
            evidence_gaps=result["evidence_gaps"],
            recommendation=result["recommendation"],
            status="candidate",
        ).on_conflict_do_nothing(constraint="uq_learning_decisions_fingerprint"))
        created += int(inserted.rowcount or 0)
        row = db.query(LearningDecision).filter_by(fingerprint=fingerprint).with_for_update().first()
        if row is None:
            skipped += 1
            continue
        if not inserted.rowcount:
            evidence_changed = (row.evidence_snapshot != snapshot or row.population_digest != aggregate.subject_population_digest)
            if evidence_changed and row.improvement_id:
                # A decision linked to an experiment is immutable history; never
                # rewrite its evidence underneath the proposal.
                skipped += 1
                continue
            row.priority_score = result["priority_score"]
            row.priority_band = result["priority_band"]
            row.weakness_type = result["weakness_type"]
            row.evidence_quality = result["evidence_quality"]
            row.impact_assessment = result["impact_assessment"]
            row.strategy_options = result["strategy_options"]
            row.population_digest = aggregate.subject_population_digest
            row.dimensions = dimensions
            row.evidence_snapshot = snapshot
            row.evidence_gaps = result["evidence_gaps"]
            row.recommendation = result["recommendation"]
            if evidence_changed:
                row.status = "candidate"
                row.reviewer_id = None
                row.reviewed_at = None
                row.decision_note = None
            refreshed += 1
    # Candidates that have fallen outside the current evidence window are
    # explicitly marked stale rather than silently remaining in the priority queue.
    # A decision already linked to a proposal remains historical governance state;
    # experiment validity is handled by the proposal's own immutable evidence gates.
    stale_rows = db.query(LearningDecision).filter(
        LearningDecision.status.in_(("candidate", "accepted", "deferred")),
        LearningDecision.improvement_id.is_(None),
    ).with_for_update().all()
    for row in stale_rows:
        if row.algorithm_version != ALGORITHM_VERSION:
            row.status = "stale"
            row.decision_note = "Assessment algorithm was superseded; review the current decision candidate."
            row.reviewer_id = None
            row.reviewed_at = now
            refreshed += 1
            continue
        if row.evidence_snapshot.get("window_end"):
            try:
                end = datetime.fromisoformat(row.evidence_snapshot["window_end"].replace("Z", "+00:00"))
                if end.tzinfo is None:
                    end = end.replace(tzinfo=timezone.utc)
            except (TypeError, ValueError):
                row.status = "stale"
                row.decision_note = "Source evidence timestamp is invalid; reassessment required."
                row.reviewer_id = None
                row.reviewed_at = now
                refreshed += 1
                continue
            if end.date() < since.date():
                row.status = "stale"
                row.decision_note = "Source evidence is outside the active assessment window."
                row.reviewer_id = None
                row.reviewed_at = now
                refreshed += 1
    db.flush()
    return {"created": created, "refreshed": refreshed, "skipped": skipped}
