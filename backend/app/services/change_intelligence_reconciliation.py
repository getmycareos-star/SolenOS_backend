"""Shared synchronous reconciliation for persisted change and pattern intelligence.

Call after source writes so late-arriving events and corrections do not rely on a
caregiver reopening the change-intelligence screen to refresh derived assessments.
This service does not commit: callers own the transaction boundary.
"""
from datetime import datetime
import logging
from typing import Optional

from sqlalchemy.orm import Session

from app.models.care import CareEvent
from app.models.change import Change, Baseline
from app.models.care_continuity import CareAssertion
from app.services.change_detection import (
    detect_assertion_changes,
    detect_event_changes,
    detect_numeric_observation_changes,
)
from app.services.pattern_detection import detect_cross_domain_patterns, detect_patterns
from app.services.proactive_care_communications import create_proactive_care_notifications

logger = logging.getLogger(__name__)
from app.services.care_continuity import (
    next_best_questions,
    reassess_open_question_lifecycle,
    reconcile_information_gaps_from_accepted_assertions,
)


def reconcile_person_change_intelligence(
    db: Session,
    person_id: str,
    reference_time: Optional[datetime] = None,
    *,
    protected_assertion_ids: Optional[list[str]] = None,
) -> dict[str, object]:
    """Recompute assessments and return the persisted stage outcomes to the caller."""
    protected_ids = list(dict.fromkeys(
        str(value) for value in (protected_assertion_ids or []) if value
    ))
    stage_statuses: dict[str, str] = {}

    def assert_source_assertions_preserved(stage: str) -> None:
        if not protected_ids:
            return
        pending_deletes = {
            str(obj.id) for obj in db.deleted
            if isinstance(obj, CareAssertion)
            and obj.person_id == person_id
            and str(obj.id) in protected_ids
        }
        if pending_deletes:
            logger.error(
                "Care reconciliation scheduled protected source assertions for deletion at stage %s",
                stage,
            )
            raise RuntimeError(
                f"Source assertion preservation failed during {stage}: pending deletion"
            )
        present = {
            str(row[0]) for row in db.query(CareAssertion.id).filter(
                CareAssertion.person_id == person_id,
                CareAssertion.id.in_(protected_ids),
            ).all()
        }
        # Identity-map presence is not persistence evidence. The source write
        # must be visible in the database after flush before reconciliation may
        # continue; otherwise a later commit could silently lose an accepted LCR claim.
        missing = set(protected_ids) - present
        if missing:
            same_person_rows = db.query(
                CareAssertion.id,
                CareAssertion.person_id,
                CareAssertion.assertion_kind,
                CareAssertion.assertion_status,
            ).filter(CareAssertion.person_id == person_id).all()
            tracked_rows = [
                {
                    "id": str(obj.id),
                    "person_id": str(obj.person_id),
                    "state": "deleted" if obj in db.deleted else "new" if obj in db.new else "persistent",
                }
                for obj in list(db.identity_map.values()) + list(db.new) + list(db.deleted)
                if isinstance(obj, CareAssertion) and str(obj.id) in missing
            ]
            logger.error(
                "Care reconciliation source assertion retention failed: stage=%s person_id=%s "
                "protected_ids=%s present_ids=%s same_person_assertions=%s tracked=%s",
                stage, person_id, sorted(protected_ids), sorted(present),
                [
                    {"id": str(row.id), "person_id": str(row.person_id),
                     "kind": row.assertion_kind, "status": row.assertion_status}
                    for row in same_person_rows
                ],
                tracked_rows,
            )
            raise RuntimeError(
                f"Source assertion preservation failed during {stage}"
            )

    # Flush source writes before the preservation guard. Some callers create
    # an assertion and immediately trigger reconciliation in the same unit of
    # work; the guard must validate the pending row, not a pre-flush snapshot.
    db.flush()
    assert_source_assertions_preserved("start")
    stage_statuses["source_assertion_preservation"] = "completed"
    # Screen explicit safety phrases before baseline, trend and pattern work.
    # This path is deterministic and does not call Qwen or any AI service.
    from app.services.cide_decision_engine import screen_cide_emergency_safety
    try:
        with db.begin_nested():
            screen_cide_emergency_safety(db, person_id, reference_time)
    except Exception:
        # A decision-service failure must never discard the caregiver's saved
        # source event. Retry the deterministic screen after ordinary
        # reconciliation and retain an explicit operational failure in logs.
        db.info["cide_emergency_screen_failed"] = True
        stage_statuses["cide_emergency_safety_screen"] = "retry_required"
        logger.exception("CIDE emergency screening failed for person %s", person_id)
    else:
        stage_statuses["cide_emergency_safety_screen"] = "completed"
    assert_source_assertions_preserved("cide_emergency_safety_screen")
    # Reconcile every event category that has ever produced a persisted
    # baseline or change record for this person, not only categories still
    # present in CareEvent. A hard-deleted/import-replaced final event must not
    # leave its last assessment active merely because its category disappeared
    # from the source-event query.
    event_types = {
        row[0] for row in db.query(CareEvent.event_type).filter(
            CareEvent.person_id == person_id,
            CareEvent.event_type.is_not(None),
        ).distinct().all() if row[0]
    }
    event_types.update(
        row[0] for row in db.query(Change.subject_type).filter(
            Change.person_id == person_id,
            Change.subject_type.is_not(None),
        ).distinct().all()
        if row[0]
        and not str(row[0]).startswith("assertion:")
        and str(row[0]) != "numeric_measurement"
    )
    event_types.update(
        row[0] for row in db.query(Baseline.subject_type).filter(
            Baseline.person_id == person_id,
            Baseline.subject_type.is_not(None),
        ).distinct().all() if row[0]
    )
    event_types = sorted(event_types)
    for event_type in event_types:
        detect_event_changes(db, person_id, event_type, None, reference_time)
        assert_source_assertions_preserved("event_change_detection")
        # Run patterns after change assessments have been flushed in this transaction.
        detect_patterns(db, person_id, event_type, None, reference_time)
    stage_statuses["event_change_detection"] = "completed"
    stage_statuses["within_domain_patterns"] = "completed"
    detect_cross_domain_patterns(db, person_id, reference_time)
    stage_statuses["cross_domain_patterns"] = "completed"
    assert_source_assertions_preserved("cross_domain_patterns")
    # Use one caller-supplied temporal boundary for every assessment family.
    # Mixing a historical event reference_time with wall-clock assertion and
    # measurement cutoffs makes replay non-reproducible and can classify the
    # same source set differently on a later retry.
    detect_assertion_changes(db, person_id, reference_time)
    assert_source_assertions_preserved("assertion_change_detection")
    stage_statuses["assertion_change_detection"] = "completed"
    detect_numeric_observation_changes(db, person_id, reference_time)
    assert_source_assertions_preserved("numeric_observation_changes")
    stage_statuses["numeric_observation_changes"] = "completed"
    # A reviewed, evidence-backed current-state assertion can settle the
    # existence of an exact matching information gap. Conflicts and unreviewed
    # reports remain unresolved; no assertion is upgraded to verified.
    reconcile_information_gaps_from_accepted_assertions(db, person_id)
    assert_source_assertions_preserved("information_gap_reconciliation")
    stage_statuses["information_gap_reconciliation"] = "completed"
    # Keep source-linked clarification questions in step with every ordinary
    # evidence/assertion reconciliation. The caller retains transaction ownership.
    next_best_questions(db, person_id, persist=True, commit=False)
    assert_source_assertions_preserved("question_reconciliation")
    stage_statuses["question_reconciliation"] = "completed"
    # Reassess previously necessary, source-linked requests after new evidence
    # has been reconciled. Automatic close/reopen transitions are captured by
    # the existing append-only care-state revision history.
    reassess_open_question_lifecycle(db, person_id)
    assert_source_assertions_preserved("question_lifecycle")
    stage_statuses["question_lifecycle"] = "completed"
    # CIDE consumes the persisted change/baseline/situation projections after
    # their source-linked reconciliation, in this same caller-owned transaction.
    # It writes only immutable decision snapshots, never accepted LCR facts.
    from app.services.cide_decision_engine import evaluate_cide_for_person
    retry_emergency_screen = bool(db.info.pop("cide_emergency_screen_failed", False))
    cide_failed = False
    try:
        with db.begin_nested():
            evaluate_cide_for_person(
                db, person_id, reference_time,
                include_emergency=retry_emergency_screen,
            )
    except Exception:
        cide_failed = True
        logger.exception("CIDE decision reconciliation failed for person %s", person_id)
    assert_source_assertions_preserved("cide_decision_engine")
    stage_statuses["cide_decision_engine"] = "failed" if cide_failed else "completed"
    if retry_emergency_screen:
        stage_statuses["cide_emergency_safety_screen"] = (
            "failed" if cide_failed else "completed_after_retry"
        )
    db.flush()
    # Communication is downstream of reconciliation. Keep notification writes
    # inside a savepoint so an inbox failure cannot undo the care-record update.
    try:
        with db.begin_nested():
            create_proactive_care_notifications(db, person_id, now=reference_time)
    except Exception:
        stage_statuses["proactive_communications"] = "failed_noncritical"
        logger.exception("Proactive in-app care communication failed for person %s", person_id)
    else:
        assert_source_assertions_preserved("proactive_communications")
        stage_statuses["proactive_communications"] = "completed"
    critical_failure = cide_failed
    noncritical_failure = stage_statuses["proactive_communications"] == "failed_noncritical"
    return {
        "status": (
            "degraded" if critical_failure else
            "completed_with_noncritical_failure" if noncritical_failure else
            "completed"
        ),
        "stage_statuses": stage_statuses,
        "reference_time": reference_time.isoformat() if reference_time else None,
    }
