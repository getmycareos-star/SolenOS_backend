"""Real PostgreSQL integration for scoped self-assessment and invalidation."""
import os
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import inspect, text
from sqlalchemy.exc import IntegrityError, SQLAlchemyError

pytestmark = pytest.mark.skipif(
    not os.getenv("DATABASE_URL"),
    reason="requires migrated PostgreSQL DATABASE_URL; SQLite is not an acceptable substitute",
)

from app.main import app
from app.core.database import SessionLocal, engine
from app.models.care import CareEvent, Correction
from app.models.care_continuity import CareStateRevision, CareContinuityExecutionReceipt, CareDependencyReassessment
from app.models.self_assessment import SelfAssessmentInvalidationEvent, SelfAssessmentRun, QualityEngineEvidence
from app.models.collaboration import ConsentRecord
from app.models.learning_system import ProductUsageEvent
from app.models.caregiver_workflow_baseline import CaregiverWorkflowBaseline
from app.models.caregiver_adaptation import CaregiverAdaptationEvent
from app.services.lcr_context import SOURCE_SPECS



def test_migration_enforces_rls_and_installs_persisted_invalidation_triggers():
    with engine.connect() as connection:
        security = connection.execute(text("""
            SELECT relrowsecurity, relforcerowsecurity
            FROM pg_class
            WHERE oid = 'self_assessment_snapshots'::regclass
        """)).one()
        assert security.relrowsecurity is True
        assert security.relforcerowsecurity is True

        event_security = connection.execute(text("""
            SELECT relrowsecurity, relforcerowsecurity
            FROM pg_class
            WHERE oid = 'self_assessment_invalidation_events'::regclass
        """)).one()
        assert event_security.relrowsecurity is True
        assert event_security.relforcerowsecurity is True

        run_security = connection.execute(text("""
            SELECT relrowsecurity, relforcerowsecurity
            FROM pg_class
            WHERE oid = 'self_assessment_runs'::regclass
        """)).one()
        assert run_security.relrowsecurity is True
        assert run_security.relforcerowsecurity is True

        quality_security = connection.execute(text("""
            SELECT relrowsecurity, relforcerowsecurity
            FROM pg_class
            WHERE oid = 'quality_engine_evidence'::regclass
        """)).one()
        assert quality_security.relrowsecurity is True
        assert quality_security.relforcerowsecurity is True
        quality_policy = connection.execute(text("""
            SELECT policyname FROM pg_policies
            WHERE schemaname = current_schema()
              AND tablename = 'quality_engine_evidence'
        """)).scalars().all()
        assert "quality_engine_evidence_access_policy" in quality_policy
        quality_trigger = connection.execute(text("""
            SELECT tgname FROM pg_trigger
            WHERE NOT tgisinternal
              AND tgname = 'trg_quality_engine_evidence_append_only'
        """)).scalars().all()
        assert "trg_quality_engine_evidence_append_only" in quality_trigger
        run_policies = connection.execute(text("""
            SELECT policyname FROM pg_policies
            WHERE schemaname = current_schema()
              AND tablename = 'self_assessment_runs'
        """)).scalars().all()
        assert "self_assessment_runs_scope_policy" in run_policies
        trigger_function = connection.execute(text("""
            SELECT pg_get_functiondef(
                'solenos_invalidate_self_assessment_snapshot()'::regprocedure
            )
        """)).scalar_one()
        assert "pg_advisory_xact_lock" in trigger_function
        run_indexes = {item["name"] for item in inspect(connection).get_indexes("self_assessment_runs")}
        assert "uq_self_assessment_single_running_scope" in run_indexes

        policies = connection.execute(text("""
            SELECT policyname FROM pg_policies
            WHERE schemaname = current_schema()
              AND tablename = 'self_assessment_snapshots'
        """)).scalars().all()
        assert "self_assessment_snapshots_scope_policy" in policies
        event_policies = connection.execute(text("""
            SELECT policyname FROM pg_policies
            WHERE schemaname = current_schema()
              AND tablename = 'self_assessment_invalidation_events'
        """)).scalars().all()
        assert "self_assessment_invalidation_events_scope_policy" in event_policies

        triggers = connection.execute(text("""
            SELECT tgname FROM pg_trigger
            WHERE NOT tgisinternal
              AND tgname IN (
                'trg_self_assessment_invalidate_care_revision',
                'trg_self_assessment_invalidate_adaptation_event',
                'trg_self_assessment_invalidate_adaptation_profile',
                'trg_self_assessment_invalidate_workflow_baseline',
                'trg_self_assessment_invalidate_product_usage',
                'trg_self_assessment_invalidate_consent',
                'trg_sa_inv_care_events',
                'trg_sa_inv_evidence',
                'trg_sa_inv_corrections',
                'trg_sa_inv_baselines',
                'trg_sa_inv_evidence_freshness_policies',
                'trg_sa_inv_evidence_completeness_policies',
                'trg_sa_inv_care_continuity_execution_receipts',
                'trg_sa_inv_caregiver_access_grants'
              )
        """)).scalars().all()
        assert len(triggers) == 14

        installed = set(connection.execute(text("""
            SELECT tgname FROM pg_trigger WHERE NOT tgisinternal
        """)).scalars().all())
        inspector = inspect(connection)
        for source in SOURCE_SPECS.values():
            table_name = source["table"]
            if not inspector.has_table(table_name):
                continue
            columns = {column["name"] for column in inspector.get_columns(table_name)}
            if "person_id" not in columns:
                continue
            expected_trigger = (
                "trg_self_assessment_invalidate_care_revision"
                if table_name == "care_state_revisions"
                else f"trg_sa_inv_{table_name}"
            )
            assert expected_trigger in installed, f"missing invalidation trigger for {table_name}"


def _new_scoped_caregiver(client):
    response = client.post(
        "/api/v1/sessions/anonymous",
        json={
            "name": "Assessment person " + uuid.uuid4().hex[:8],
            "caregiver_name": "Assessment caregiver",
        },
    )
    assert response.status_code == 201, response.text
    data = response.json()
    return data, {"Authorization": f"Bearer {data['access_token']}"}


def test_postgres_assessment_reads_lcr_evidence_and_detects_later_revision():
    client = TestClient(app)
    created, headers = _new_scoped_caregiver(client)
    person_id = created["person"]["id"]
    caregiver_id = created["caregiver"]["id"]
    # Seed real canonical PostgreSQL records under the same SCAL/RLS identity
    # used by the authenticated request. No mocked repository or SQLite path.
    with SessionLocal() as db:
        db.info["scal_person_id"] = str(person_id)
        db.info["scal_caregiver_id"] = str(caregiver_id)
        now = db.execute(text("SELECT clock_timestamp()")).scalar_one()
        event = CareEvent(
            id=str(uuid.uuid4()),
            person_id=str(person_id),
            event_type="daily_capture",
            status="recorded",
            occurred_at=now,
            title="Caregiver-reported routine detail",
            description="Caregiver-reported routine detail.",
            evidence_ids=[],
            created_by_caregiver_id=str(caregiver_id),
        )
        db.add(event)
        db.flush()
        db.add(CareStateRevision(
            id=str(uuid.uuid4()),
            person_id=str(person_id),
            target_type="care_events",
            target_id=str(event.id),
            revision_number=1,
            change_kind="created",
            evidence_ids=[],
            changed_by_caregiver_id=str(caregiver_id),
            changed_at=now,
        ))
        correction_ids = [str(uuid.uuid4()) for _ in range(5)]
        for index, correction_id in enumerate(correction_ids):
            db.add(Correction(
                id=correction_id,
                person_id=str(person_id),
                target_type="care_event",
                target_id=str(event.id),
                original_text="Caregiver-reported original value.",
                corrected_text=f"Caregiver correction {index + 1}.",
                reason="Caregiver supplied a correction.",
                caregiver_id=str(caregiver_id),
                idempotency_key="self-assessment-correction-" + uuid.uuid4().hex,
                request_sha256=uuid.uuid4().hex + uuid.uuid4().hex,
                processing_status="completed" if index < 3 else "pending",
                processed_at=now if index < 3 else None,
                created_at=now,
            ))
        dependent_ref = {
            "record_type": "open_loop_record",
            "record_id": "self-assessment-dependent-" + uuid.uuid4().hex[:8],
        }
        for index, correction_id in enumerate(correction_ids[:4]):
            has_dependent = index in {2, 3}
            impact = {
                "impact_complete": True,
                "endpoint_integrity_complete": True,
                "invalid_endpoint_count": 0,
                "invalid_impacted_records": [],
                "discovered_impacted_record_count": 1 if has_dependent else 0,
                "impacted_record_count": 1 if has_dependent else 0,
                "impacted_records": [dependent_ref] if has_dependent else [],
            }
            dependency_status = "review_required" if has_dependent else "no_declared_dependents"
            db.add(CareContinuityExecutionReceipt(
                id=str(uuid.uuid4()),
                person_id=str(person_id),
                workflow="caregiver_correction_applied",
                idempotency_key=uuid.uuid4().hex,
                request_fingerprint=uuid.uuid4().hex + uuid.uuid4().hex,
                source_refs={
                    "correction_id": correction_id,
                    "correction_dependency_impact": impact,
                },
                stage_statuses={
                    "reconciliation": "completed_in_caller_transaction",
                    "typed_dependency_impact": "complete",
                    "dependent_reassessment": dependency_status,
                },
                status=(
                    "completed_with_dependent_review_required"
                    if has_dependent else "completed_in_caller_transaction"
                ),
                reconciliation_requested=True,
                reconciliation_staged_at=now,
                completed_in_caller_transaction_at=now,
                transaction_owner="caller",
            ))
            if has_dependent:
                reassessment_id = str(uuid.uuid4())
                db.add(CareDependencyReassessment(
                    id=reassessment_id,
                    person_id=str(person_id),
                    correction_id=correction_id,
                    changed_record_type="care_event",
                    changed_record_id=str(event.id),
                    dependent_type="open_loop_record",
                    dependent_id=dependent_ref["record_id"],
                    consumer_kind="open_loop",
                    dependency_path=[dependent_ref],
                    prerequisite_revision_vector=[],
                    outcome_status="review_required",
                    reason_code="prerequisite_corrected",
                    created_by_caregiver_id=str(caregiver_id),
                    created_at=now,
                ))
                db.flush()
                if index == 2:
                    db.add(CareDependencyReassessment(
                        id=str(uuid.uuid4()),
                        person_id=str(person_id),
                        correction_id=correction_id,
                        changed_record_type="care_event",
                        changed_record_id=str(event.id),
                        dependent_type="open_loop_record",
                        dependent_id=dependent_ref["record_id"],
                        consumer_kind="open_loop",
                        dependency_path=[dependent_ref],
                        prerequisite_revision_vector=[],
                        outcome_status="reviewed_current",
                        supersedes_id=reassessment_id,
                        review_rationale="Caregiver rechecked the dependent responsibility.",
                        reason_code="caregiver_reviewed_current_output",
                        created_by_caregiver_id=str(caregiver_id),
                        created_at=now,
                    ))
        # Product-improvement telemetry is admitted only with the complete
        # explicit consent record. The event contains no care text or content hash.
        db.add(ConsentRecord(
            id=str(uuid.uuid4()),
            person_id=str(person_id),
            caregiver_id=str(caregiver_id),
            medical_disclaimer_acknowledged=True,
            privacy_model_acknowledged=True,
            multi_caregiver_acknowledged=True,
            no_advertising_acknowledged=True,
            data_improvement_consent=True,
            accepted_at=now,
        ))
        # Historical self-reports outside the 30-day metric window must
        # not be counted as current caregiver-effort evidence.
        db.add(CaregiverAdaptationEvent(
            id=str(uuid.uuid4()),
            person_id=str(person_id),
            caregiver_id=str(caregiver_id),
            event_type="adaptation_feedback",
            source="caregiver_report",
            event_data={"effort_change": "much_less"},
            occurred_at=now - timedelta(days=90),
            recorded_at=now - timedelta(days=90),
        ))
        for index, effort_change in enumerate((
            "much_less", "a_little_less", "about_the_same",
            "a_little_more", "not_sure",
        )):
            db.add(CaregiverAdaptationEvent(
                id=str(uuid.uuid4()),
                person_id=str(person_id),
                caregiver_id=str(caregiver_id),
                event_type="adaptation_feedback",
                source="caregiver_report",
                event_data={"effort_change": effort_change},
                occurred_at=now - timedelta(days=2) + timedelta(minutes=index),
                recorded_at=now - timedelta(days=2) + timedelta(minutes=index),
            ))
        db.add(ProductUsageEvent(
            id=str(uuid.uuid4()),
            person_id=str(person_id),
            caregiver_id=str(caregiver_id),
            idempotency_key="duplicate-entry-" + uuid.uuid4().hex,
            event_name="duplicate_entry_candidate",
            workflow="daily_care",
            outcome="partial",
            properties={
                "entry_point": "natural_language_update",
                "detection_scope": "same_component_session",
            },
            occurred_at=now,
        ))
        db.add(ProductUsageEvent(
            id=str(uuid.uuid4()),
            person_id=str(person_id),
            caregiver_id=str(caregiver_id),
            idempotency_key="history-reexplained-" + uuid.uuid4().hex,
            event_name="history_reexplained",
            workflow="companion",
            outcome="partial",
            properties={
                "stage": "historical_recall",
                "purpose": "caregiver_reported_reexplanation",
            },
            occurred_at=now,
        ))
        db.add(CaregiverWorkflowBaseline(
            id=str(uuid.uuid4()),
            person_id=str(person_id),
            caregiver_id=str(caregiver_id),
            workflow="daily_care",
            task_key="record_daily_update",
            baseline_seconds=180,
            baseline_method="caregiver_estimate",
            sample_count=1,
            adaptation_version=0,
            recorded_at=now - timedelta(minutes=15),
        ))
        # Version zero is the legitimate initial preference baseline. Three
        # later version-one task instances must appear in the assessment.
        for index, duration in enumerate((90, 95, 100)):
            task_instance = f"initial-baseline-task-{index}"
            started_at = now - timedelta(minutes=10) + timedelta(minutes=index * 2)
            for event_name, suffix, occurred_at in (
                ("workflow_started", "start", started_at),
                ("workflow_completed", "complete", started_at + timedelta(seconds=duration)),
            ):
                db.add(ProductUsageEvent(
                    id=str(uuid.uuid4()),
                    person_id=str(person_id),
                    caregiver_id=str(caregiver_id),
                    idempotency_key=f"initial-baseline-{index}-{suffix}-" + uuid.uuid4().hex,
                    event_name=event_name,
                    workflow="daily_care",
                    outcome="success" if suffix == "complete" else "neutral",
                    properties={
                        "task_key": "record_daily_update",
                        "task_instance_id": task_instance,
                        "adaptation_version": 1,
                    },
                    occurred_at=occurred_at,
                ))
        for event_name, outcome in (
            ("context_reuse_succeeded", "success"),
            ("context_reuse_failed", "partial"),
            ("unnecessary_clarification", "partial"),
            ("manual_reconciliation_required", "partial"),
            ("repeated_information_requested", "partial"),
        ):
            db.add(ProductUsageEvent(
                id=str(uuid.uuid4()),
                person_id=str(person_id),
                caregiver_id=str(caregiver_id),
                idempotency_key=event_name + "-" + uuid.uuid4().hex,
                event_name=event_name,
                workflow="companion",
                outcome=outcome,
                properties={
                    "stage": "historical_recall",
                    **({"response_latency_ms": 1250 if event_name == "context_reuse_succeeded" else 3000}
                       if event_name in {"context_reuse_succeeded", "context_reuse_failed"} else {}),
                },
                occurred_at=now,
            ))
        db.commit()

    run = client.post("/api/v1/self-assessment/run", headers=headers)
    assert run.status_code == 200, run.text
    payload = run.json()
    assessment = payload["assessment"]
    assert assessment["capability_count"] == 15
    assert assessment["capabilities"]["continuous_care_understanding"]["evidence_count"] >= 1
    assert assessment["capabilities"]["continuous_care_understanding"]["status"] == "partial"
    assert assessment["capabilities"]["caregiver_adaptation"]["dimensions"]["authorization"]["status"] == "partial"
    burden = assessment["capabilities"]["caregiver_burden_reduction"]
    duplication = burden["dimensions"]["duplication"]
    assert duplication["status"] == "partial"
    assert duplication["counts"]["duplicate_entry_detected"] == 0
    assert duplication["counts"]["duplicate_entry_candidate"] == 1
    assert any(item["source"] == "product_usage_events" for item in duplication["evidence"])
    repeated_entry = burden["dimensions"]["repeated_entry"]
    assert repeated_entry["status"] == "partial"
    assert repeated_entry["counts"]["history_reexplained"] == 1
    assert repeated_entry["counts"]["repeated_information_requested"] == 1
    assert any(item["source"] == "product_usage_events" for item in repeated_entry["evidence"])
    clarification = burden["dimensions"]["clarification_burden"]
    assert clarification["status"] == "partial"
    assert len(clarification["evidence"]) == 2
    context_reuse = burden["dimensions"]["context_reuse"]
    assert context_reuse["status"] == "partial"
    assert context_reuse["success_count"] == 1
    assert context_reuse["failure_count"] == 1
    assert context_reuse["success_rate"] == 0.5
    assert context_reuse["response_latency_sample_count"] == 2
    assert context_reuse["response_latency_median_ms"] == 2125
    assert context_reuse["response_latency_interpretation"] == "browser_request_to_response_elapsed_time_not_total_caregiver_retrieval_effort"
    workflow_friction = burden["dimensions"]["workflow_friction"]
    assert workflow_friction["status"] == "partial"
    assert workflow_friction["counts"].get("context_reuse_succeeded", 0) == 0
    assert workflow_friction["counts"]["context_reuse_failed"] == 1
    experience = assessment["evidence_context"]["caregiver_experience_measurement"]
    assert experience["duration_comparison_count"] == 1
    assert experience["duration_comparisons"][0]["baseline_adaptation_version"] == 0
    assert experience["duration_comparisons"][0]["adaptation_version"] == 1
    assert experience["duration_comparisons"][0]["observed_median_seconds"] == 95
    assert experience["workflow_elapsed_measurement"] == "matched_task_start_to_completion_wall_clock"
    assert "not active caregiver effort" in experience["duration_interpretation_limit"]
    # A shorter elapsed workflow is not accepted as proof of reduced caregiver
    # effort. The metric uses only the five current self-reports; the older
    # sixth report is outside the 30-day measurement window.
    effort_metric = assessment["quality_metrics"]["caregiver_effort"]
    assert effort_metric["status"] == "measurable"
    assert effort_metric["numerator"] == 2
    assert effort_metric["denominator"] == 5
    assert effort_metric["rate"] == 0.4
    assert experience["caregiver_reported_effort_feedback_count"] == 5
    assert set(assessment["quality_metrics"]) == {
        "information_completeness", "provenance_coverage",
        "contradiction_resolution", "baseline_stability",
        "change_detection_precision", "missed_change_rate",
        "retrieval_accuracy", "handoff_completeness",
        "correction_propagation", "caregiver_effort",
        "persistence_reliability", "unsupported_inference_rate",
    }
    assert assessment["quality_metrics"]["retrieval_accuracy"]["status"] == "insufficient_evidence"
    correction_metric = assessment["quality_metrics"]["correction_propagation"]
    assert correction_metric["status"] == "measurable"
    assert correction_metric["numerator"] == 3
    assert correction_metric["denominator"] == 5
    assert any(
        item["source"] == "care_dependency_reassessments"
        for item in correction_metric["evidence"]
    )
    assert correction_metric["rate"] == 0.6
    assert len(correction_metric["evidence"]) == 9
    assert assessment["safety"]["lcr_is_sole_source_of_truth"] is True
    assert payload["run"]["status"] == "completed"
    run_history = client.get("/api/v1/self-assessment/runs", headers=headers)
    assert run_history.status_code == 200, run_history.text
    assert any(item["id"] == payload["run"]["id"] for item in run_history.json()["items"])
    with SessionLocal() as db:
        db.info["scal_person_id"] = str(person_id)
        db.info["scal_caregiver_id"] = str(caregiver_id)
        shared_events = db.query(SelfAssessmentInvalidationEvent).filter(
            SelfAssessmentInvalidationEvent.person_id == str(person_id),
            SelfAssessmentInvalidationEvent.caregiver_id.is_(None),
        ).all()
        assert any(event.source_table == "care_state_revisions" for event in shared_events)

    latest = client.get("/api/v1/self-assessment/latest", headers=headers)
    assert latest.status_code == 200, latest.text
    assert latest.json()["freshness"]["status"] == "fresh"

    unchanged = client.post("/api/v1/self-assessment/run", headers=headers)
    assert unchanged.status_code == 200, unchanged.text
    assert unchanged.json()["id"] == payload["id"]
    assert unchanged.json()["refresh"]["mode"] == "incremental_noop"
    assert unchanged.json()["run"]["status"] == "completed"
    assert unchanged.json()["run"]["attempt_count"] == 1

    # Failed attempts are durable and retryable with the same dependency cursor.
    retry_run_id = unchanged.json()["run"]["id"]
    with SessionLocal() as db:
        db.info["scal_person_id"] = str(person_id)
        db.info["scal_caregiver_id"] = str(caregiver_id)
        retry_run = db.query(SelfAssessmentRun).filter(SelfAssessmentRun.id == retry_run_id).one()
        retry_run.status = "failed"
        retry_run.error_code = "simulated_test_failure"
        retry_run.failed_at = db.execute(text("SELECT clock_timestamp()")).scalar_one()
        db.commit()
    retried = client.post("/api/v1/self-assessment/run", headers=headers)
    assert retried.status_code == 200, retried.text
    assert retried.json()["run"]["id"] == retry_run_id
    assert retried.json()["run"]["attempt_count"] == 2
    assert retried.json()["run"]["status"] == "completed"

    # A crashed run older than the recovery lease is reclaimed safely.
    with SessionLocal() as db:
        db.info["scal_person_id"] = str(person_id)
        db.info["scal_caregiver_id"] = str(caregiver_id)
        retry_run = db.query(SelfAssessmentRun).filter(SelfAssessmentRun.id == retry_run_id).one()
        retry_run.status = "running"
        retry_run.started_at = db.execute(text("SELECT clock_timestamp() - interval '3 hours'")).scalar_one()
        db.commit()
    recovered = client.post("/api/v1/self-assessment/run", headers=headers)
    assert recovered.status_code == 200, recovered.text
    assert recovered.json()["run"]["id"] == retry_run_id
    assert recovered.json()["run"]["attempt_count"] == 3
    assert recovered.json()["run"]["status"] == "completed"

    # A later canonical revision invalidates the saved derived assessment.
    with SessionLocal() as db:
        db.info["scal_person_id"] = str(person_id)
        db.info["scal_caregiver_id"] = str(caregiver_id)
        later = db.execute(text("SELECT clock_timestamp()")).scalar_one()
        db.add(CareStateRevision(
            id=str(uuid.uuid4()),
            person_id=str(person_id),
            target_type="care_events",
            target_id=str(event.id),
            revision_number=2,
            change_kind="updated",
            evidence_ids=[],
            changed_by_caregiver_id=str(caregiver_id),
            changed_at=later,
        ))
        db.commit()

    latest_after_change = client.get("/api/v1/self-assessment/latest", headers=headers)
    assert latest_after_change.status_code == 200, latest_after_change.text
    assert latest_after_change.json()["freshness"]["status"] == "stale"
    assert "care_state_revision_after_assessment" in latest_after_change.json()["freshness"]["reasons"]

    refreshed = client.post("/api/v1/self-assessment/run", headers=headers)
    assert refreshed.status_code == 200, refreshed.text
    assert refreshed.json()["refresh"]["mode"] == "incremental_recompute"
    assert refreshed.json()["assessment"]["evidence_context"]["refresh_scope"]["mode"] == "incremental_recompute"
    assert "care_continuity" in refreshed.json()["refresh"]["affected_capabilities"]
    refresh_events = refreshed.json()["assessment"]["evidence_context"]["refresh_scope"]["events"]
    assert any(event["source_table"] == "care_state_revisions" for event in refresh_events)
    assert refreshed.json()["id"] != payload["id"]
    latest_refreshed = client.get("/api/v1/self-assessment/latest", headers=headers)
    assert latest_refreshed.status_code == 200, latest_refreshed.text
    assert latest_refreshed.json()["freshness"]["status"] == "fresh"

    missing_force_key = client.post("/api/v1/self-assessment/run?force_full=true", headers=headers)
    assert missing_force_key.status_code == 400
    force_headers = {**headers, "Idempotency-Key": "force-full-" + uuid.uuid4().hex}
    forced = client.post("/api/v1/self-assessment/run?force_full=true", headers=force_headers)
    assert forced.status_code == 200, forced.text
    assert forced.json()["refresh"]["mode"] == "full_rebuild"
    assert forced.json()["id"] != refreshed.json()["id"]
    forced_replay = client.post("/api/v1/self-assessment/run?force_full=true", headers=force_headers)
    assert forced_replay.status_code == 200, forced_replay.text
    assert forced_replay.json()["id"] == forced.json()["id"]
    assert forced_replay.json()["run"]["id"] == forced.json()["run"]["id"]


def test_self_assessment_is_not_visible_across_person_scopes():
    client = TestClient(app)
    first, first_headers = _new_scoped_caregiver(client)
    second, second_headers = _new_scoped_caregiver(client)

    created = client.post("/api/v1/self-assessment/run", headers=first_headers)
    assert created.status_code == 200, created.text

    other_latest = client.get("/api/v1/self-assessment/latest", headers=second_headers)
    assert other_latest.status_code == 200, other_latest.text
    assert other_latest.json()["assessment"] is None
    assert other_latest.json()["status"] == "unknown"


def test_strategic_evolution_reads_only_existing_k_anonymous_learning_pipeline(monkeypatch):
    monkeypatch.setenv("APP_ENV", "test")
    token = "self-assessment-reviewer-" + uuid.uuid4().hex
    monkeypatch.setenv("SOLENOS_LEARNING_REVIEWER_TOKEN", token)
    monkeypatch.setenv("SOLENOS_LEARNING_REVIEWER_ID", "ci-self-assessment-reviewer")
    client = TestClient(app)
    reviewer_headers = {"X-SolenOS-Learning-Reviewer-Token": token}
    unauthorized_registry = client.get("/api/v1/self-assessment/registry")
    assert unauthorized_registry.status_code in {401, 403}
    registry = client.get("/api/v1/self-assessment/registry", headers=reviewer_headers)
    assert registry.status_code == 200, registry.text
    assert registry.json()["count"] == 15
    response = client.get(
        "/api/v1/self-assessment/strategic-evolution",
        headers=reviewer_headers,
    )
    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["assessment_scope"] == "system_level_k_anonymous_product_learning"
    assert payload["capability"]["key"] == "strategic_capability_evolution"
    assert payload["capability"]["reliably_operational"] is False
    assert "caregiver_level records are never joined into this system_level assessment" in payload["capability"]["limitations"]


def test_shared_invalidation_is_visible_but_private_caregiver_events_are_not():
    client = TestClient(app)
    created, _headers = _new_scoped_caregiver(client)
    person_id = created["person"]["id"]
    caregiver_id = created["caregiver"]["id"]
    other_caregiver_id = str(uuid.uuid4())

    with SessionLocal() as db:
        db.info["scal_person_id"] = str(person_id)
        db.info["scal_caregiver_id"] = str(caregiver_id)
        db.add_all([
            SelfAssessmentInvalidationEvent(
                person_id=str(person_id),
                caregiver_id=None,
                source_table="care_events",
                source_record_id="shared-event",
                change_kind="INSERT",
            ),
            SelfAssessmentInvalidationEvent(
                person_id=str(person_id),
                caregiver_id=str(caregiver_id),
                source_table="caregiver_perspectives",
                source_record_id="private-event",
                change_kind="INSERT",
            ),
        ])
        db.commit()

    with SessionLocal() as db:
        db.info["scal_person_id"] = str(person_id)
        db.info["scal_caregiver_id"] = other_caregiver_id
        visible_to_other = db.query(SelfAssessmentInvalidationEvent).filter(
            SelfAssessmentInvalidationEvent.person_id == str(person_id),
        ).all()
        assert [event.source_record_id for event in visible_to_other] == ["shared-event"]

    with SessionLocal() as db:
        db.info["scal_person_id"] = str(person_id)
        db.info["scal_caregiver_id"] = str(caregiver_id)
        visible_to_owner = db.query(SelfAssessmentInvalidationEvent).filter(
            SelfAssessmentInvalidationEvent.person_id == str(person_id),
        ).all()
        assert {event.source_record_id for event in visible_to_owner} == {"shared-event", "private-event"}


def test_postgres_enforces_single_running_assessment_per_caregiver_scope():
    client = TestClient(app)
    created, _headers = _new_scoped_caregiver(client)
    person_id = created["person"]["id"]
    caregiver_id = created["caregiver"]["id"]
    with SessionLocal() as db:
        db.info["scal_person_id"] = str(person_id)
        db.info["scal_caregiver_id"] = str(caregiver_id)
        db.add(SelfAssessmentRun(
            person_id=str(person_id),
            caregiver_id=str(caregiver_id),
            idempotency_key=uuid.uuid4().hex + uuid.uuid4().hex,
            status="running",
            attempt_count=1,
            force_full=False,
            engine_version="test-engine",
            registry_version="test-registry",
        ))
        db.commit()

    with SessionLocal() as db:
        db.info["scal_person_id"] = str(person_id)
        db.info["scal_caregiver_id"] = str(caregiver_id)
        db.add(SelfAssessmentRun(
            person_id=str(person_id),
            caregiver_id=str(caregiver_id),
            idempotency_key=uuid.uuid4().hex + uuid.uuid4().hex,
            status="running",
            attempt_count=1,
            force_full=False,
            engine_version="test-engine",
            registry_version="test-registry",
        ))
        with pytest.raises(IntegrityError):
            db.commit()
        db.rollback()

def test_quality_engine_evidence_is_append_only_in_postgresql():
    row_id = str(uuid.uuid4())
    with SessionLocal() as db:
        db.execute(text("SELECT set_config('app.quality_evidence_ingestion', 'true', true)"))
        row = QualityEngineEvidence(
            id=row_id,
            commit_sha=(uuid.uuid4().hex + uuid.uuid4().hex)[:40],
            repository="getmycareos-star/SolenOS_backend",
            source_workflow_run_id=str(uuid.uuid4().int % 10**12),
            source_workflow_run_url="https://github.com/getmycareos-star/SolenOS_backend/actions/runs/1",
            certification_workflow_run_id="2",
            certification_workflow_run_url="https://github.com/getmycareos-star/SolenOS_backend/actions/runs/2",
            workflow_ref="getmycareos-star/SolenOS_backend/.github/workflows/quality-engine-release-certification.yml@refs/heads/main",
            artifact_sha256=uuid.uuid4().hex + uuid.uuid4().hex,
            artifact={"gate_result": "passed"},
            certification_manifest={"workflow_runs": []},
            gate_result="passed",
            quality_test_result="passed",
        )
        db.add(row)
        db.commit()
        row.gate_result = "not_certified"
        with pytest.raises(SQLAlchemyError):
            db.commit()
        db.rollback()
        db.execute(text("SELECT set_config('app.quality_evidence_ingestion', 'true', true)"))
        persisted = db.query(QualityEngineEvidence).filter(QualityEngineEvidence.id == row_id).one()
        assert persisted.gate_result == "passed"

