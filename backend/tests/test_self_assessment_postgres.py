"""Real PostgreSQL integration for scoped self-assessment and invalidation."""
import os
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

pytestmark = pytest.mark.skipif(
    not os.getenv("DATABASE_URL"),
    reason="requires migrated PostgreSQL DATABASE_URL; SQLite is not an acceptable substitute",
)

from app.main import app
from app.core.database import SessionLocal, engine
from app.models.care import Caregiver
from app.models.caregiver_access import CaregiverAccessGrant
from app.models.care_continuity import CareAssertion, CareStateRevision
from app.models.self_assessment import SelfAssessmentInvalidationEvent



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
                'trg_sa_inv_corrections'
              )
        """)).scalars().all()
        assert len(triggers) == 9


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
    now = datetime.now(timezone.utc)

    # Seed real canonical PostgreSQL records under the same SCAL/RLS identity
    # used by the authenticated request. No mocked repository or SQLite path.
    with SessionLocal() as db:
        db.info["scal_person_id"] = str(person_id)
        db.info["scal_caregiver_id"] = str(caregiver_id)
        assertion = CareAssertion(
            id=str(uuid.uuid4()),
            person_id=str(person_id),
            subject_type="person",
            subject_id=str(person_id),
            field="care_context",
            assertion_kind="current_state",
            asserted_value="Caregiver-reported routine detail.",
            source_label="Caregiver",
            assertion_status="reported",
            epistemic_state="reported",
            observed_at=now,
            recorded_at=now,
            created_by_caregiver_id=str(caregiver_id),
        )
        db.add(assertion)
        db.flush()
        db.add(CareStateRevision(
            id=str(uuid.uuid4()),
            person_id=str(person_id),
            target_type="care_assertions",
            target_id=str(assertion.id),
            revision_number=1,
            change_kind="created",
            evidence_ids=[],
            changed_by_caregiver_id=str(caregiver_id),
            changed_at=now,
        ))
        db.commit()

    run = client.post("/api/v1/self-assessment/run", headers=headers)
    assert run.status_code == 200, run.text
    payload = run.json()
    assessment = payload["assessment"]
    assert assessment["capability_count"] == 15
    assert assessment["capabilities"]["continuous_care_understanding"]["evidence_count"] >= 1
    assert assessment["capabilities"]["continuous_care_understanding"]["status"] == "partial"
    assert set(assessment["quality_metrics"]) == {
        "information_completeness", "provenance_coverage",
        "contradiction_resolution", "baseline_stability",
        "change_detection_precision", "missed_change_rate",
        "retrieval_accuracy", "handoff_completeness",
        "correction_propagation", "caregiver_effort",
        "persistence_reliability", "unsupported_inference_rate",
    }
    assert assessment["quality_metrics"]["retrieval_accuracy"]["status"] == "insufficient_evidence"
    assert assessment["safety"]["lcr_is_sole_source_of_truth"] is True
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

    # A later canonical revision invalidates the saved derived assessment.
    later = datetime.now(timezone.utc) + timedelta(milliseconds=100)
    with SessionLocal() as db:
        db.info["scal_person_id"] = str(person_id)
        db.info["scal_caregiver_id"] = str(caregiver_id)
        db.add(CareStateRevision(
            id=str(uuid.uuid4()),
            person_id=str(person_id),
            target_type="care_assertions",
            target_id=str(assertion.id),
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
    assert refreshed.json()["refresh"]["mode"] == "full_rebuild"
    assert "care_continuity" in refreshed.json()["refresh"]["affected_capabilities"]
    refresh_events = refreshed.json()["assessment"]["evidence_context"]["refresh_scope"]["events"]
    assert any(event["source_table"] == "care_state_revisions" for event in refresh_events)
    assert refreshed.json()["id"] != payload["id"]
    latest_refreshed = client.get("/api/v1/self-assessment/latest", headers=headers)
    assert latest_refreshed.status_code == 200, latest_refreshed.text
    assert latest_refreshed.json()["freshness"]["status"] == "fresh"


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
    response = client.get(
        "/api/v1/self-assessment/strategic-evolution",
        headers={"X-SolenOS-Learning-Reviewer-Token": token},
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
        db.add(Caregiver(
            id=other_caregiver_id,
            name="Second caregiver",
            email="second-" + uuid.uuid4().hex + "@example.test",
            relationship="family_member",
            person_id=str(person_id),
        ))
        db.flush()
        db.add(CaregiverAccessGrant(
            person_id=str(person_id),
            caregiver_id=other_caregiver_id,
            role="family",
            access_scope="full_record",
            status="active",
            permissions=["view_lcr"],
            granted_by_caregiver_id=str(caregiver_id),
        ))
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
