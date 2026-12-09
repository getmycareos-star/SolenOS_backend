"""Unattended retention and aggregation for product-learning telemetry.

Scope: product_usage_events, product_feedback, learning_signals,
improvement_training_examples, learning_aggregates and their proposals. The
Living Care Record and every other care table are never read or written here.

Singleton semantics: each job holds a PostgreSQL session-level advisory lock on
a dedicated connection, so replicas never run the same job concurrently; a
replica that cannot take the lock skips. Batches delete with FOR UPDATE SKIP
LOCKED in deterministic order, so a concurrent consent withdrawal (which also
deletes by caregiver) and a purge never block or double-delete.

Nothing here logs or records user content or identifiers: runs store counts only.
"""
import hashlib
import logging
import os
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from sqlalchemy import text, func
from sqlalchemy.dialects.postgresql import insert as pg_insert

from app.core.database import SessionLocal, engine
from app.models.learning_system import (
    LearningAggregate, LearningImprovement, LearningMaintenanceRun,
    ProductFeedback, ProductUsageEvent, LearningSignal,
)
from app.models.privacy_delivery import AuditLogEvent
from app.services.continuous_learning import (
    MIN_DISTINCT_PEOPLE, invalidate_improvements, refresh_learning_aggregates,
    subject_population_digest,
)

logger = logging.getLogger(__name__)

AGGREGATION_WINDOW_DAYS = 30  # rolling analysis window; distinct from retention below
RECURRENCE_WINDOW_DAYS = 30  # evidence IDs retained by each recurrence signal
POLICY_VERSION = "continuous-learning-maintenance-v1"
_LOCK_KEYS = {"retention": 7_201_001, "aggregation": 7_201_002}
_STALE_RUN_AFTER = timedelta(hours=1)


@dataclass(frozen=True)
class RetentionPolicy:
    """Retention windows in days. Retention is independent of the aggregation window."""
    usage_events_days: int = 90
    signals_days: int = 60
    feedback_detail_days: int = 90
    feedback_rows_days: int = 180
    training_examples_days: int = 90
    aggregates_days: int = 120
    batch_size: int = 500
    max_batches: int = 20

    def validate(self) -> "RetentionPolicy":
        # Usage events must outlive both the recurrence signal and its evidence
        # window; rows must outlive their scrubbed detail.
        if not 1 <= self.signals_days <= 365:
            raise ValueError("signal retention must be 1-365 days")
        minimum_event_retention = max(
            AGGREGATION_WINDOW_DAYS + 1,
            self.signals_days + RECURRENCE_WINDOW_DAYS,
        )
        if self.usage_events_days < minimum_event_retention or self.usage_events_days > 365:
            raise ValueError(
                "usage event retention must outlive signal retention plus its recurrence evidence window "
                f"({minimum_event_retention}-365 days)"
            )
        if not 1 <= self.feedback_detail_days <= 365:
            raise ValueError("feedback detail retention must be 1-365 days")
        if self.feedback_rows_days < self.feedback_detail_days or self.feedback_rows_days > 730:
            raise ValueError("feedback row retention must be at least the detail retention and at most 730 days")
        if not 1 <= self.training_examples_days <= 365:
            raise ValueError("training example retention must be 1-365 days")
        if not AGGREGATION_WINDOW_DAYS <= self.aggregates_days <= 730:
            raise ValueError("aggregate retention must be at least the aggregation window and at most 730 days")
        if not 1 <= self.batch_size <= 5000 or not 1 <= self.max_batches <= 1000:
            raise ValueError("batch bounds are invalid")
        return self

    @classmethod
    def from_env(cls) -> "RetentionPolicy":
        def read(name: str, default: int) -> int:
            raw = os.getenv(name, "").strip()
            if not raw:
                return default
            try:
                return int(raw)
            except ValueError as exc:
                raise ValueError(f"{name} must be an integer") from exc
        d = cls()
        return cls(
            usage_events_days=read("SOLENOS_LEARNING_RETAIN_USAGE_DAYS", d.usage_events_days),
            signals_days=read("SOLENOS_LEARNING_RETAIN_SIGNALS_DAYS", d.signals_days),
            feedback_detail_days=read("SOLENOS_LEARNING_RETAIN_FEEDBACK_DETAIL_DAYS", d.feedback_detail_days),
            feedback_rows_days=read("SOLENOS_LEARNING_RETAIN_FEEDBACK_DAYS", d.feedback_rows_days),
            training_examples_days=read("SOLENOS_LEARNING_RETAIN_TRAINING_EXAMPLE_DAYS", d.training_examples_days),
            aggregates_days=read("SOLENOS_LEARNING_RETAIN_AGGREGATE_DAYS", d.aggregates_days),
            batch_size=read("SOLENOS_LEARNING_RETENTION_BATCH_SIZE", d.batch_size),
            max_batches=read("SOLENOS_LEARNING_RETENTION_MAX_BATCHES", d.max_batches),
        ).validate()


def retention_policy_approval() -> tuple[bool, str]:
    """Require an explicit, attributable retention-policy sign-off before unattended purge."""
    enabled = os.getenv("SOLENOS_LEARNING_RETENTION_POLICY_APPROVED", "false").strip().lower() in {"1", "true", "yes", "on"}
    approver = os.getenv("SOLENOS_LEARNING_RETENTION_POLICY_APPROVED_BY", "").strip()
    approved_at = os.getenv("SOLENOS_LEARNING_RETENTION_POLICY_APPROVED_AT", "").strip()
    policy_version = os.getenv("SOLENOS_LEARNING_RETENTION_POLICY_VERSION", "").strip()
    if not enabled:
        return False, "retention_policy_not_approved"
    if not approver or len(approver) > 120:
        return False, "retention_policy_approver_missing"
    if not policy_version or len(policy_version) > 80:
        return False, "retention_policy_version_missing"
    try:
        approval_time = datetime.fromisoformat(approved_at.replace("Z", "+00:00"))
    except ValueError:
        return False, "retention_policy_approval_timestamp_invalid"
    if approval_time.tzinfo is None or approval_time.utcoffset() is None:
        return False, "retention_policy_approval_timezone_required"
    if approval_time > datetime.now(timezone.utc) + timedelta(minutes=5):
        return False, "retention_policy_approval_timestamp_in_future"
    return True, "approved"


def maintenance_enabled() -> bool:
    """Fail closed unless explicitly enabled and the retention policy has attributable sign-off."""
    enabled = os.getenv("SOLENOS_LEARNING_MAINTENANCE_ENABLED", "false").strip().lower() in {"1", "true", "yes", "on"}
    approved, _ = retention_policy_approval()
    return enabled and approved


def _current_database_name() -> str | None:
    try:
        with engine.connect() as connection:
            return str(connection.execute(text("SELECT current_database()")).scalar_one())
    except Exception:
        return None


def maintenance_database_name_confirmation() -> tuple[bool, str | None, str | None]:
    """Require an explicit exact database-name acknowledgement before scheduled jobs run."""
    expected = os.getenv("SOLENOS_LEARNING_MAINTENANCE_DATABASE_NAME", "").strip()
    actual = _current_database_name()
    return bool(expected and actual and actual == expected), actual, expected or None


def _database_at_repository_migration_heads() -> bool:
    """Read-only PostgreSQL schema and explicit database-identity gate."""
    if engine.dialect.name != "postgresql":
        return False
    confirmed, _, _ = maintenance_database_name_confirmation()
    if not confirmed:
        return False
    try:
        from pathlib import Path
        from alembic.config import Config
        from alembic.script import ScriptDirectory

        alembic_ini = Path(__file__).resolve().parents[2] / "alembic.ini"
        expected = set(ScriptDirectory.from_config(Config(str(alembic_ini))).get_heads())
        with engine.connect() as connection:
            applied = {
                row[0] for row in connection.execute(text("SELECT version_num FROM alembic_version")).all()
            }
        return bool(expected) and applied == expected
    except Exception:
        # Missing migration table, stale schema, unavailable database or invalid
        # migration graph must never be interpreted as permission to delete.
        return False


def maintenance_runtime_ready() -> bool:
    """Require retention sign-off, explicit enablement and the exact migration head."""
    return maintenance_enabled() and _database_at_repository_migration_heads()


def aggregation_enabled() -> bool:
    """Aggregation has a separate opt-in; combined maintenance approval also enables it."""
    explicitly_enabled = os.getenv("SOLENOS_LEARNING_AGGREGATION_ENABLED", "false").strip().lower() in {
        "1", "true", "yes", "on",
    }
    return explicitly_enabled or maintenance_enabled()


def aggregation_runtime_ready() -> bool:
    """Require separate opt-in and current schema before aggregate rows or proposals can be changed."""
    return aggregation_enabled() and _database_at_repository_migration_heads()


def maintenance_interval_seconds() -> int:
    try:
        return max(300, min(int(os.getenv("SOLENOS_LEARNING_MAINTENANCE_INTERVAL_SECONDS", "21600")), 86400))
    except ValueError:
        return 21600


# --- batch deletion (SQL is static; only bound parameters vary) -------------

_BATCH_SQL = {
    "usage_events": """DELETE FROM product_usage_events WHERE id IN (
        SELECT id FROM product_usage_events WHERE received_at < :cutoff
        ORDER BY received_at, id LIMIT :n FOR UPDATE SKIP LOCKED)""",
    "signals": """DELETE FROM learning_signals WHERE id IN (
        SELECT id FROM learning_signals WHERE created_at < :cutoff
        ORDER BY created_at, id LIMIT :n FOR UPDATE SKIP LOCKED)""",
    "feedback_rows": """DELETE FROM product_feedback WHERE id IN (
        SELECT id FROM product_feedback WHERE created_at < :cutoff
        ORDER BY created_at, id LIMIT :n FOR UPDATE SKIP LOCKED)""",
    "feedback_detail_scrubbed": """UPDATE product_feedback SET detail = NULL, resolution_note = NULL WHERE id IN (
        SELECT id FROM product_feedback
        WHERE created_at < :cutoff AND (detail IS NOT NULL OR resolution_note IS NOT NULL)
        ORDER BY created_at, id LIMIT :n FOR UPDATE SKIP LOCKED)""",
    "training_examples": """DELETE FROM improvement_training_examples WHERE id IN (
        SELECT id FROM improvement_training_examples WHERE created_at < :cutoff
        ORDER BY created_at, id LIMIT :n FOR UPDATE SKIP LOCKED)""",
    # Aggregates referenced by a governed proposal are kept: the FK restricts
    # deletion and the proposal's baseline must stay auditable.
    "aggregates": """DELETE FROM learning_aggregates WHERE id IN (
        SELECT a.id FROM learning_aggregates a
        WHERE a.window_end < :cutoff
          AND NOT EXISTS (SELECT 1 FROM learning_improvements i WHERE i.aggregate_id = a.id)
        ORDER BY a.window_end, a.id LIMIT :n FOR UPDATE OF a SKIP LOCKED)""",
}


def _run_batches(key: str, cutoff: datetime, policy: RetentionPolicy) -> int:
    total = 0
    for _ in range(policy.max_batches):
        with SessionLocal() as db:
            try:
                affected = db.execute(text(_BATCH_SQL[key]), {"cutoff": cutoff, "n": policy.batch_size}).rowcount or 0
                db.commit()
            except Exception:
                db.rollback()
                raise
        total += affected
        if affected < policy.batch_size:
            break
    return total


def purge_expired_learning_data(policy: RetentionPolicy | None = None, now: datetime | None = None) -> dict[str, int]:
    """Purge expired product-learning rows in bounded batches; returns counts only."""
    policy = (policy or RetentionPolicy.from_env()).validate()
    now = now or datetime.now(timezone.utc)
    cut = lambda days: now - timedelta(days=days)
    # Scrub detail before deleting rows so a partially completed run never leaves
    # old free text on rows that survive.
    return {
        "feedback_detail_scrubbed": _run_batches("feedback_detail_scrubbed", cut(policy.feedback_detail_days), policy),
        "feedback_rows": _run_batches("feedback_rows", cut(policy.feedback_rows_days), policy),
        # Remove derived signals before their source events so a partial failure
        # cannot leave a live signal whose evidence_event_ids have been purged.
        "signals": _run_batches("signals", cut(policy.signals_days), policy),
        "usage_events": _run_batches("usage_events", cut(policy.usage_events_days), policy),
        "training_examples": _run_batches("training_examples", cut(policy.training_examples_days), policy),
        "aggregates": _run_batches("aggregates", cut(policy.aggregates_days), policy),
    }


# --- aggregation --------------------------------------------------------------

def _fingerprint(workflow: str, event_name: str, window_end: datetime) -> str:
    return hashlib.sha256(f"{workflow}:{event_name}:{window_end.date().isoformat()}".encode()).hexdigest()


def _upsert_aggregate(db, workflow, event_name, event_count, distinct_people, window_start, window_end, population_digest) -> int:
    """Returns the number of proposals invalidated because the evidence population changed."""
    if int(distinct_people) < MIN_DISTINCT_PEOPLE:
        return 0  # defence in depth: never write a sub-k aggregate
    fingerprint = _fingerprint(workflow, event_name, window_end)
    invalidated = 0
    existing = db.query(LearningAggregate).filter_by(fingerprint=fingerprint).with_for_update().first()
    if existing and (
        existing.event_count != int(event_count)
        or existing.distinct_people != int(distinct_people)
        or existing.subject_population_digest != population_digest
    ):
        invalidated = invalidate_improvements(db, existing.id, "evidence_population_changed")
        existing.status = "needs_review"
    db.execute(pg_insert(LearningAggregate.__table__).values(
        id=str(uuid.uuid4()), workflow=workflow, event_name=event_name,
        event_count=int(event_count), distinct_people=int(distinct_people),
        subject_population_digest=population_digest,
        minimum_subject_threshold=MIN_DISTINCT_PEOPLE, fingerprint=fingerprint,
        window_start=window_start, window_end=window_end, status="needs_review",
    ).on_conflict_do_update(
        constraint="uq_learning_aggregate_fingerprint",
        set_={"event_count": int(event_count), "distinct_people": int(distinct_people),
              "subject_population_digest": population_digest,
              "window_start": window_start, "window_end": window_end,
              "status": existing.status if existing else "needs_review"},
    ))
    return invalidated


def recompute_learning_aggregates(db, now: datetime | None = None) -> dict[str, int]:
    """Idempotent rolling-window recomputation. Caller owns the transaction.

    Aggregates are derived only from structured counts (workflow, event name,
    feedback category); feedback free text is never read here.
    """
    window_end = now or datetime.now(timezone.utc)
    window_start = window_end - timedelta(days=AGGREGATION_WINDOW_DAYS)
    refreshed = refresh_learning_aggregates(db)  # drops sub-k aggregates, invalidates stale proposals
    written = invalidated = 0
    usage = db.query(
        ProductUsageEvent.workflow, ProductUsageEvent.event_name,
        func.count(ProductUsageEvent.id), func.count(func.distinct(ProductUsageEvent.person_id)),
        func.array_agg(func.distinct(ProductUsageEvent.person_id)),
    ).filter(
        ProductUsageEvent.occurred_at >= window_start, ProductUsageEvent.occurred_at <= window_end,
    ).group_by(ProductUsageEvent.workflow, ProductUsageEvent.event_name).having(
        func.count(func.distinct(ProductUsageEvent.person_id)) >= MIN_DISTINCT_PEOPLE,
    ).order_by(ProductUsageEvent.workflow, ProductUsageEvent.event_name).all()
    for workflow, event_name, count, people, person_ids in usage:
        digest = subject_population_digest(workflow, event_name, window_end, person_ids)
        invalidated += _upsert_aggregate(db, workflow, event_name, count, people, window_start, window_end, digest)
        written += 1
    wf = func.coalesce(ProductFeedback.workflow, "settings")
    feedback = db.query(
        wf, ProductFeedback.category,
        func.count(ProductFeedback.id), func.count(func.distinct(ProductFeedback.person_id)),
        func.array_agg(func.distinct(ProductFeedback.person_id)),
    ).filter(
        ProductFeedback.created_at >= window_start, ProductFeedback.created_at <= window_end,
        ProductFeedback.withdrawn_at.is_(None),
    ).group_by(wf, ProductFeedback.category).having(
        func.count(func.distinct(ProductFeedback.person_id)) >= MIN_DISTINCT_PEOPLE,
    ).order_by(wf, ProductFeedback.category).all()
    for workflow, category, count, people, person_ids in feedback:
        event_name = f"feedback_{category}"
        digest = subject_population_digest(workflow, event_name, window_end, person_ids)
        invalidated += _upsert_aggregate(db, workflow, event_name, count, people, window_start, window_end, digest)
        written += 1

    # Promote only k-anonymous recurrence patterns from caregiver-scoped signals.
    # Individual LearningSignal rows and their event IDs are never exposed here.
    recurrence = db.query(
        LearningSignal.workflow,
        LearningSignal.signal_type,
        func.sum(LearningSignal.evidence_count),
        func.count(func.distinct(LearningSignal.person_id)),
        func.array_agg(func.distinct(LearningSignal.person_id)),
    ).filter(
        LearningSignal.created_at >= window_start,
        LearningSignal.created_at <= window_end,
        LearningSignal.status.in_(("needs_review", "triaged")),
    ).group_by(
        LearningSignal.workflow, LearningSignal.signal_type,
    ).having(
        func.count(func.distinct(LearningSignal.person_id)) >= MIN_DISTINCT_PEOPLE,
    ).order_by(
        LearningSignal.workflow, LearningSignal.signal_type,
    ).all()
    for workflow, signal_type, count, people, person_ids in recurrence:
        event_name = f"recurrence_{signal_type}"
        digest = subject_population_digest(workflow, event_name, window_end, person_ids)
        invalidated += _upsert_aggregate(db, workflow, event_name, count, people, window_start, window_end, digest)
        written += 1
    return {
        "aggregates_written": written,
        "aggregates_updated_by_refresh": refreshed["updated"],
        "aggregates_removed_below_k": refreshed["removed"],
        "proposals_invalidated": invalidated,
    }


# --- singleton runner --------------------------------------------------------

def _record_start(job: str, trigger: str) -> str:
    with SessionLocal() as db:
        db.query(LearningMaintenanceRun).filter(
            LearningMaintenanceRun.job == job, LearningMaintenanceRun.status == "running",
            LearningMaintenanceRun.started_at < datetime.now(timezone.utc) - _STALE_RUN_AFTER,
        ).update({"status": "abandoned", "finished_at": datetime.now(timezone.utc)}, synchronize_session=False)
        run = LearningMaintenanceRun(job=job, trigger=trigger, status="running", counts={})
        db.add(run)
        db.commit()
        return run.id


def _record_finish(run_id: str, status: str, counts: dict, error_type: str | None):
    with SessionLocal() as db:
        db.query(LearningMaintenanceRun).filter_by(id=run_id).update({
            "status": status, "finished_at": datetime.now(timezone.utc),
            "counts": counts, "error_type": error_type,
        }, synchronize_session=False)
        db.add(AuditLogEvent(
            actor_id="system:learning-maintenance", subject_id=None, person_id=None, caregiver_id=None,
            action=f"learning.maintenance.{status}", target_type="learning_maintenance_run", target_id=run_id,
            occurred_at=datetime.now(timezone.utc), outcome="success" if status == "succeeded" else "failure",
            policy_version=POLICY_VERSION, record_metadata={"counts": counts, "error_type": error_type},
        ))
        db.commit()


def run_maintenance_job(
    job: str, *, trigger: str = "scheduler", policy: RetentionPolicy | None = None,
    enforce_activation: bool = False,
) -> dict:
    """Run one job exactly once across replicas; recheck runtime gates after taking its lock."""
    if job not in _LOCK_KEYS:
        raise ValueError("unknown maintenance job")
    with engine.connect() as lock_conn:
        got = lock_conn.execute(text("SELECT pg_try_advisory_lock(:k)"), {"k": _LOCK_KEYS[job]}).scalar()
        lock_conn.commit()
        if not got:
            return {"job": job, "status": "skipped_locked", "counts": {}}
        try:
            if enforce_activation:
                ready = maintenance_runtime_ready() if job == "retention" else aggregation_runtime_ready()
                if not ready:
                    return {
                        "job": job, "status": "blocked_not_ready", "counts": {},
                        "reason": "activation_or_migration_gate",
                    }
            run_id = _record_start(job, trigger)
            try:
                if job == "retention":
                    counts = purge_expired_learning_data(policy)
                else:
                    with SessionLocal() as db:
                        try:
                            counts = recompute_learning_aggregates(db)
                            # Generate/update reviewer decision candidates from the
                            # refreshed k-anonymous aggregates in the same transaction.
                            # This does not approve proposals or mutate product behavior.
                            from app.services.learning_decision_engine import assess_learning_decisions
                            decision_counts = assess_learning_decisions(db)
                            counts["decisions_created"] = decision_counts["created"]
                            counts["decisions_refreshed"] = decision_counts["refreshed"]
                            counts["decisions_skipped"] = decision_counts["skipped"]
                            db.commit()
                        except Exception:
                            db.rollback()  # fail closed: no partial aggregate set is committed
                            raise
                _record_finish(run_id, "succeeded", counts, None)
                return {"job": job, "status": "succeeded", "counts": counts}
            except Exception as exc:
                logger.error("Learning maintenance job failed job=%s error=%s", job, type(exc).__name__)
                _record_finish(run_id, "failed", {}, type(exc).__name__)
                return {"job": job, "status": "failed", "counts": {}, "error_type": type(exc).__name__}
        finally:
            lock_conn.execute(text("SELECT pg_advisory_unlock(:k)"), {"k": _LOCK_KEYS[job]})
            lock_conn.commit()


def run_all_maintenance(trigger: str = "scheduler", *, enforce_activation: bool = False) -> list[dict]:
    # The worker and one-shot scheduler require explicit retention approval and
    # the exact current Alembic heads. Tests may exercise job ordering without
    # enabling a destructive runtime.
    if enforce_activation and not maintenance_runtime_ready():
        return [
            {"job": "retention", "status": "blocked_not_ready", "counts": {}, "reason": "activation_or_migration_gate"},
            {"job": "aggregation", "status": "skipped_retention_not_complete", "counts": {}, "reason": "retention_not_succeeded"},
        ]
    # Do not let aggregation race a retention run on another replica. The jobs
    # use separate advisory locks, so a replica that skips a locked retention
    # job must also skip aggregation. A failed purge likewise blocks aggregation.
    retention = run_maintenance_job("retention", trigger=trigger, enforce_activation=enforce_activation)
    results = [retention]
    if retention.get("status") != "succeeded":
        results.append({
            "job": "aggregation",
            "status": "skipped_retention_not_complete",
            "counts": {},
            "reason": "retention_not_succeeded",
        })
        return results
    results.append(run_maintenance_job("aggregation", trigger=trigger, enforce_activation=enforce_activation))
    return results
