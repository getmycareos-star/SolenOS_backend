"""PostgreSQL route acceptance for source-grounded behavioural intelligence."""
import hashlib
import json
import os
import secrets
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.engine import make_url
from sqlalchemy.orm import sessionmaker

from app.core.database import get_db
from app.main import app
import app.main as main_module
from app.models.anonymous_session import AnonymousSession
from app.models.caregiver_access import CaregiverAccessGrant
from app.models.care import Caregiver, Evidence, Person
from app.models.care_continuity import CareAssertion, EvidenceObservation


pytestmark = pytest.mark.session_security


def _postgres_url() -> str:
    value = (os.environ.get("TEST_POSTGRES_URL") or os.environ.get("DATABASE_URL") or "").strip()
    if value.startswith("postgresql+psycopg://"):
        value = value.replace("postgresql+psycopg://", "postgresql+psycopg2://", 1)
    if not value.startswith(("postgresql://", "postgresql+psycopg2://")):
        pytest.skip("Behavioural intelligence route acceptance requires PostgreSQL")
    if make_url(value).host not in {"localhost", "127.0.0.1", "::1"}:
        pytest.skip("PostgreSQL integration tests are restricted to disposable local databases")
    return value


def test_behavioural_intelligence_is_source_grounded_and_person_scoped(create_cuaf_authorized_assertion):
    engine = create_engine(_postgres_url(), pool_pre_ping=True)
    SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    suffix = uuid.uuid4().hex
    person_id = str(uuid.uuid4())
    other_person_id = str(uuid.uuid4())
    caregiver_id = str(uuid.uuid4())
    token = secrets.token_urlsafe(32)
    now = datetime.now(timezone.utc)
    passage = (
        "Mum became distressed while bathing in a noisy bathroom. "
        "Her daughter turned on familiar music and she settled."
    )
    context = "Source-grounded extraction. Behavioural context (source quoted): " + json.dumps({
        "activity": "bathing", "environment": "noisy bathroom",
        "intervention": "familiar music", "outcome": "she settled",
        "people_present": "Her daughter",
    })

    try:
        with SessionLocal() as db:
            db.add_all([
                Person(id=person_id, name="Behaviour recipient"),
                Person(id=other_person_id, name="Other recipient"),
            ])
            db.flush()
            db.add(Caregiver(
                id=caregiver_id, name="Behaviour caregiver",
                relationship="family", person_id=person_id,
            ))
            db.flush()
            db.add(CaregiverAccessGrant(
                person_id=person_id, caregiver_id=caregiver_id,
                role="primary", access_scope="full_record", status="active",
                can_manage_members=True, granted_by_caregiver_id=caregiver_id,
            ))
            for index, days_ago in enumerate((2, 4, 6), start=1):
                evidence = Evidence(
                    id=f"behaviour-evidence-{index}-{suffix}",
                    person_id=person_id, type="note", source_text=passage,
                    uploaded_by_caregiver_id=caregiver_id,
                    reported_by_caregiver_id=caregiver_id, evidence_status="active",
                )
                db.add(evidence)
                db.flush()
                db.add(EvidenceObservation(
                    id=f"behaviour-observation-{index}-{suffix}",
                    person_id=person_id, evidence_id=evidence.id,
                    observation_kind="caregiver_report", epistemic_status="reported",
                    subject_label="Mum", attribute="distress",
                    value_text="Mum became distressed while bathing",
                    context=context, occurred_at=now - timedelta(days=days_ago),
                    occurred_at_precision="exact", observer_label="Daughter",
                    observer_caregiver_id=caregiver_id, source_passage=passage,
                    source_span_start=0, source_span_end=len(passage),
                    extraction_method="qwen_source_grounded",
                    extraction_version="behavioural-context-test-v1",
                    created_by_caregiver_id=caregiver_id,
                ))
            # A nearby physical observation is surfaced as a possible
            # contributor, while an explicitly negated behavioural report is
            # not counted as an agitation episode.
            pain_passage = "Mum said her hip hurts when standing."
            pain_evidence = Evidence(
                id=f"behaviour-pain-evidence-{suffix}", person_id=person_id,
                type="note", source_text=pain_passage,
                uploaded_by_caregiver_id=caregiver_id,
                reported_by_caregiver_id=caregiver_id, evidence_status="active",
            )
            db.add(pain_evidence)
            db.flush()
            db.add(EvidenceObservation(
                id=f"beh-pain-obs-{suffix}", person_id=person_id,
                evidence_id=pain_evidence.id, observation_kind="caregiver_report",
                epistemic_status="reported", subject_label="Mum", attribute="pain",
                value_text="Hip pain when standing", context={},
                occurred_at=now - timedelta(days=3), occurred_at_precision="exact",
                observer_label="Daughter", observer_caregiver_id=caregiver_id,
                source_passage=pain_passage, source_span_start=0,
                source_span_end=len(pain_passage), extraction_method="qwen_source_grounded",
                extraction_version="behavioural-context-test-v1",
                created_by_caregiver_id=caregiver_id,
            ))
            negative_passage = "No agitation was observed during the visit."
            negative_evidence = Evidence(
                id=f"beh-neg-ev-{suffix}", person_id=person_id,
                type="note", source_text=negative_passage,
                uploaded_by_caregiver_id=caregiver_id,
                reported_by_caregiver_id=caregiver_id, evidence_status="active",
            )
            db.add(negative_evidence)
            db.flush()
            db.add(EvidenceObservation(
                id=f"beh-neg-obs-{suffix}", person_id=person_id,
                evidence_id=negative_evidence.id, observation_kind="caregiver_report",
                epistemic_status="reported", subject_label="Mum", attribute="agitation",
                value_text="No agitation", context={}, occurred_at=now - timedelta(days=1),
                occurred_at_precision="exact", observer_label="Daughter",
                observer_caregiver_id=caregiver_id, source_passage=negative_passage,
                source_span_start=0, source_span_end=len(negative_passage),
                extraction_method="qwen_source_grounded",
                extraction_version="behavioural-context-test-v1",
                created_by_caregiver_id=caregiver_id,
            ))
            companion_assertion = create_cuaf_authorized_assertion(
                db,
                person_id=person_id,
                caregiver_id=caregiver_id,
                assertion_id=str(uuid.uuid4()),
                field="care_observation",
                assertion_kind="time_bound_observation",
                asserted_value="Mum became distressed while bathing in a noisy bathroom.",
                source_label="Caregiver-reviewed Companion conversation",
                source_text=passage,
                source_context={
                    "behavioral_context": {
                        "preceding_activity": "bathing",
                        "environment": "noisy bathroom",
                        "intervention": "familiar music",
                        "outcome": "she settled",
                    },
                    "behavioral_context_status": "caregiver_reported_source_quoted",
                },
                evidence_ids=[],
                assertion_status="caregiver_reviewed",
                epistemic_state="reported",
                observed_at=now - timedelta(days=8),
                prevalidated_scope=True,
            )
            db.add(AnonymousSession(
                id=f"behaviour-session-{suffix}", person_id=person_id,
                caregiver_id=caregiver_id,
                token_hash=hashlib.sha256(token.encode("utf-8")).hexdigest(),
                expires_at=now + timedelta(hours=1),
            ))
            db.commit()

        previous_session_local = main_module.SessionLocal
        main_module.SessionLocal = SessionLocal

        def override_get_db():
            db = SessionLocal()
            try:
                yield db
            finally:
                db.close()

        app.dependency_overrides[get_db] = override_get_db
        try:
            with TestClient(app) as client:
                headers = {"Authorization": f"Bearer {token}"}
                response = client.get(
                    f"/api/v1/change/behavioral-intelligence/{person_id}",
                    headers=headers,
                )
                assert response.status_code == 200, response.text
                body = response.json()
                assert body["status"] == "evidence_bounded_assessment"
                assert body["coverage_and_uncertainty"]["causal_claims_permitted"] is False
                finding = next(x for x in body["behavioural_findings"] if x["category"] == "distress")
                assert finding["pattern_status"] == "recurring_observations"
                assert str(companion_assertion.id) in finding["source_record_ids"]
                assert any(
                    ref["source_record_type"] == "care_assertion"
                    for ref in finding["source_references"]
                )
                assert not any(x["category"] == "agitation" for x in body["behavioural_findings"])
                medical = body["possible_physical_or_medical_contributors"]
                assert any(
                    "possible_pain_or_discomfort" in item["possible_contributors"]
                    for item in medical
                )
                assert any(
                    related["relationship_status"] == "temporal_association_only"
                    for item in medical
                    for related in item["temporally_associated_observations"]
                )
                assert {x["observer_label"] for x in finding["source_references"]} == {"Daughter", "Caregiver-reviewed Companion conversation"}
                associations = body["suspected_context_associations"]
                assert {x["context_dimension"] for x in associations} >= {"preceding_activity", "environment"}
                assert all(x["association_status"] == "suspected_association" for x in associations)
                assert body["intervention_response_history"][0]["recorded_response"] == "reported_improvement"
                cide = body["cide_assessment"]
                assert cide["decision_authority"] == "advisory_only"
                assert cide["automatic_actions_taken"] == []
                assert cide["care_record_writes"] == 0
                assert any(
                    item["candidate_type"] == "caregiver_context_review"
                    for item in cide["decision_candidates"]
                )

                cross_record = client.get(
                    f"/api/v1/change/behavioral-intelligence/{other_person_id}",
                    headers=headers,
                )
                assert cross_record.status_code == 403, cross_record.text
        finally:
            app.dependency_overrides.pop(get_db, None)
            main_module.SessionLocal = previous_session_local
    finally:
        engine.dispose()
