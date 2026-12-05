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
) -> None:
    """Recompute assessments while preserving caller-designated source assertions."""
    protected_ids = list(dict.fromkeys(
        str(value) for value in (protected_assertion_ids or []) if value
    ))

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
    detect_cross_domain_patterns(db, person_id, reference_time)
    assert_source_assertions_preserved("cross_domain_patterns")
    # Use one caller-supplied temporal boundary for every assessment family.
    # Mixing a historical event reference_time with wall-clock assertion and
    # measurement cutoffs makes replay non-reproducible and can classify the
    # same source set differently on a later retry.
    detect_assertion_changes(db, person_id, reference_time)
    assert_source_assertions_preserved("assertion_change_detection")
    detect_numeric_observation_changes(db, person_id, reference_time)
    assert_source_assertions_preserved("numeric_observation_changes")
    # A reviewed, evidence-backed current-state assertion can settle the
    # existence of an exact matching information gap. Conflicts and unreviewed
    # reports remain unresolved; no assertion is upgraded to verified.
    reconcile_information_gaps_from_accepted_assertions(db, person_id)
    assert_source_assertions_preserved("information_gap_reconciliation")
    # Keep source-linked clarification questions in step with every ordinary
    # evidence/assertion reconciliation. The caller retains transaction ownership.
    next_best_questions(db, person_id, persist=True, commit=False)
    assert_source_assertions_preserved("question_reconciliation")
    # Reassess previously necessary, source-linked requests after new evidence
    # has been reconciled. Automatic close/reopen transitions are captured by
    # the existing append-only care-state revision history.
    reassess_open_question_lifecycle(db, person_id)
    assert_source_assertions_preserved("question_lifecycle")
    # CIDE reuses the changes and patterns just reconciled above. The
    # deterministic emergency observation screen runs before situation
    # aggregation and does not depend on AI availability.
    # Persist emergency screens in independent savepoints before longitudinal
    # aggregation. A later pattern/situation failure must not erase a detected
    # emergency warning, and no CIDE failure may roll back the source care write.
    try:
        with db.begin_nested():
            from app.services.cide_emergency_observation_screen import screen_structured_emergency_observations
            screen_structured_emergency_observations(db, person_id, reference_time)
    except Exception:
        logger.exception(
            "CIDE structured-observation emergency screen failed",
            extra={"person_id": person_id},
        )
    try:
        with db.begin_nested():
            from app.services.cide_emergency_event_screen import screen_emergency_care_events_and_assertions
            screen_emergency_care_events_and_assertions(db, person_id, reference_time)
    except Exception:
        logger.exception(
            "CIDE care-event emergency screen failed",
            extra={"person_id": person_id},
        )

    cide_completed = False
    try:
        with db.begin_nested():
            db.info["cide_reuse_persisted_signals"] = True
            from app.services.cide_decision_engine import evaluate_cide_for_person
            evaluate_cide_for_person(db, person_id, reference_time)
        cide_completed = True
    except Exception:
        logger.exception(
            "CIDE longitudinal decision reconciliation failed; preserving the source care-record transaction",
            extra={"person_id": person_id},
        )
    finally:
        db.info.pop("cide_reuse_persisted_signals", None)
    if cide_completed:
        assert_source_assertions_preserved("cide_decision_engine")
    db.flush()
    # Communication is downstream of reconciliation. Keep notification writes
    # inside a savepoint so an inbox failure cannot undo the care-record update.
    try:
        with db.begin_nested():
            create_proactive_care_notifications(db, person_id, now=reference_time)
            assert_source_assertions_preserved("proactive_communications")
    except Exception:
        logger.exception("Proactive in-app care communication failed for person %s", person_id)
