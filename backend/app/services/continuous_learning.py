"""Deterministic maintenance for de-identified continuous-learning aggregates."""
from sqlalchemy import func
from sqlalchemy.orm import Session
from app.models.learning_system import LearningAggregate, LearningImprovement, ProductUsageEvent, ProductFeedback

MIN_DISTINCT_PEOPLE = 5


def refresh_learning_aggregates(db: Session) -> dict[str, int]:
    """Recompute persisted aggregate snapshots after a consent withdrawal or erasure.

    No subject identifiers are copied into aggregate rows. Any aggregate falling
    below k=5 is removed together with proposals derived from it.
    """
    updated = removed = 0
    for aggregate in db.query(LearningAggregate).all():
        if aggregate.event_name.startswith("feedback_"):
            category = aggregate.event_name[len("feedback_"):]
            event_count, distinct_people = db.query(
                func.count(ProductFeedback.id),
                func.count(func.distinct(ProductFeedback.person_id)),
            ).filter(
                func.coalesce(ProductFeedback.workflow, "settings") == aggregate.workflow,
                ProductFeedback.category == category,
                ProductFeedback.withdrawn_at.is_(None),
                ProductFeedback.created_at >= aggregate.window_start,
                ProductFeedback.created_at <= aggregate.window_end,
            ).one()
        else:
            event_count, distinct_people = db.query(
                func.count(ProductUsageEvent.id),
                func.count(func.distinct(ProductUsageEvent.person_id)),
            ).filter(
                ProductUsageEvent.workflow == aggregate.workflow,
                ProductUsageEvent.event_name == aggregate.event_name,
                ProductUsageEvent.occurred_at >= aggregate.window_start,
                ProductUsageEvent.occurred_at <= aggregate.window_end,
            ).one()
        distinct_people = int(distinct_people or 0)
        next_event_count = int(event_count or 0)
        changed = (
            next_event_count != aggregate.event_count
            or distinct_people != aggregate.distinct_people
        )
        if distinct_people < MIN_DISTINCT_PEOPLE:
            db.query(LearningImprovement).filter(
                LearningImprovement.aggregate_id == aggregate.id
            ).delete(synchronize_session=False)
            db.delete(aggregate)
            removed += 1
        else:
            if changed:
                # A consent withdrawal changes the evidence population. Existing
                # proposals and verification results were derived from the old
                # population and must not survive as if still evidence-backed.
                db.query(LearningImprovement).filter(
                    LearningImprovement.aggregate_id == aggregate.id
                ).delete(synchronize_session=False)
                aggregate.status = "needs_review"
            aggregate.event_count = next_event_count
            aggregate.distinct_people = distinct_people
            aggregate.minimum_subject_threshold = MIN_DISTINCT_PEOPLE
            updated += 1
    return {"updated": updated, "removed": removed}
