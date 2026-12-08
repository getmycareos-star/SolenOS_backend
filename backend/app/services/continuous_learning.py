"""Deterministic maintenance for de-identified continuous-learning aggregates."""
import hashlib
import hmac
from datetime import datetime, timezone

from sqlalchemy import func
from sqlalchemy.orm import Session
from app.core.config import get_settings
from app.models.privacy_delivery import AuditLogEvent
from app.models.learning_system import LearningAggregate, LearningImprovement, ProductUsageEvent, ProductFeedback

MIN_DISTINCT_PEOPLE = 5


def subject_population_digest(workflow: str, event_name: str, window_end: datetime, person_ids) -> str:
    """Hash a scoped subject set without persisting raw identifiers.

    The scope prevents the digest from becoming a cross-workflow subject tracker.
    UUID-like subject IDs are used only transiently while calculating the digest.
    """
    scope = f"{workflow}:{event_name}:{window_end.date().isoformat()}"
    population_material = "\x1f".join(sorted({str(value) for value in (person_ids or []) if value}))
    settings = get_settings()
    secret = settings.secret_key.strip()
    if len(secret) < 32:
        if settings.is_production or settings.is_railway_runtime:
            raise RuntimeError("A strong server secret is required for learning population digests.")
        secret = "solenos-local-only-population-digest-key-v1"
    key = hashlib.sha256(("solenos-learning-population-v1:" + secret).encode()).digest()
    return hmac.new(key, f"{scope}\x1e{population_material}".encode(), hashlib.sha256).hexdigest()


def invalidate_improvements(db: Session, aggregate_id: str, reason: str) -> int:
    """Delete proposals/evidence derived from an aggregate whose population changed.

    Audited with counts and the aggregate id only (aggregates hold no subject data).
    """
    deleted = db.query(LearningImprovement).filter(
        LearningImprovement.aggregate_id == aggregate_id
    ).delete(synchronize_session=False)
    if deleted:
        db.add(AuditLogEvent(
            actor_id="system:learning-maintenance", subject_id=None, person_id=None, caregiver_id=None,
            action="learning.improvements_invalidated", target_type="learning_aggregate", target_id=aggregate_id,
            occurred_at=datetime.now(timezone.utc), outcome="success",
            policy_version="continuous-learning-maintenance-v1",
            record_metadata={"invalidated": deleted, "reason": reason},
        ))
    return deleted


def refresh_learning_aggregates(db: Session) -> dict[str, int]:
    """Recompute persisted aggregate snapshots after a consent withdrawal or erasure.

    No subject identifiers are copied into aggregate rows. Any aggregate falling
    below k=5 is removed together with proposals derived from it.
    """
    updated = removed = 0
    for aggregate in db.query(LearningAggregate).all():
        if aggregate.event_name.startswith("feedback_"):
            category = aggregate.event_name[len("feedback_"):]
            filters = (
                func.coalesce(ProductFeedback.workflow, "settings") == aggregate.workflow,
                ProductFeedback.category == category,
                ProductFeedback.withdrawn_at.is_(None),
                ProductFeedback.created_at >= aggregate.window_start,
                ProductFeedback.created_at <= aggregate.window_end,
            )
            event_count, distinct_people = db.query(
                func.count(ProductFeedback.id),
                func.count(func.distinct(ProductFeedback.person_id)),
            ).filter(*filters).one()
            person_ids = [
                row[0] for row in db.query(ProductFeedback.person_id).filter(*filters).distinct().all()
            ]
        else:
            filters = (
                ProductUsageEvent.workflow == aggregate.workflow,
                ProductUsageEvent.event_name == aggregate.event_name,
                ProductUsageEvent.occurred_at >= aggregate.window_start,
                ProductUsageEvent.occurred_at <= aggregate.window_end,
            )
            event_count, distinct_people = db.query(
                func.count(ProductUsageEvent.id),
                func.count(func.distinct(ProductUsageEvent.person_id)),
            ).filter(*filters).one()
            person_ids = [
                row[0] for row in db.query(ProductUsageEvent.person_id).filter(*filters).distinct().all()
            ]
        distinct_people = int(distinct_people or 0)
        next_event_count = int(event_count or 0)
        next_population_digest = subject_population_digest(
            aggregate.workflow, aggregate.event_name, aggregate.window_end, person_ids,
        )
        changed = (
            next_event_count != aggregate.event_count
            or distinct_people != aggregate.distinct_people
            or aggregate.subject_population_digest != next_population_digest
        )
        if distinct_people < MIN_DISTINCT_PEOPLE:
            invalidate_improvements(db, aggregate.id, "below_k_threshold")
            db.flush()
            db.delete(aggregate)
            removed += 1
        else:
            if changed:
                # A consent withdrawal changes the evidence population. Existing
                # proposals and verification results were derived from the old
                # population and must not survive as if still evidence-backed.
                invalidate_improvements(db, aggregate.id, "evidence_population_changed")
                aggregate.status = "needs_review"
            aggregate.event_count = next_event_count
            aggregate.distinct_people = distinct_people
            aggregate.minimum_subject_threshold = MIN_DISTINCT_PEOPLE
            aggregate.subject_population_digest = next_population_digest
            updated += 1
    return {"updated": updated, "removed": removed}
