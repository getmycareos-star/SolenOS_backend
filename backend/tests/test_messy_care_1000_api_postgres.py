"""1,000 end-to-end PostgreSQL uncertainty-analysis API journeys.

Each labelled scenario crosses the real FastAPI route, bearer-session authorization,
SQLAlchemy persistence, and a second HTTP retrieval request. No handler or database
mock is used. The corpus tests missing-evidence behavior only; it is not clinical
accuracy validation and does not replace the 10,000-record persistence corpus.
"""
import hashlib
import os
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, inspect
from sqlalchemy.engine import make_url
from sqlalchemy.orm import sessionmaker

from app.core.database import get_db
from app.main import app
import app.main as main_module
from app.models.anonymous_session import AnonymousSession
from app.models.caregiver_access import CaregiverAccessGrant
from app.models.care import Caregiver, Person, Evidence
from app.models.care_continuity import CareAssertion, CareStateRevision, EvidenceClaimAssessment, EvidenceClaimDependency, EvidenceSourceRelationship
from app.services.information_integrity import build_information_integrity_overview
from app.models.care import CareEvent
from app.models.care_continuity import CareRecordRelationship
from app.services.lcr_context import build_lcr_context, _load_source_schema

DATABASE_URL = os.getenv("SOLENOS_BENCHMARK_DATABASE_URL") or os.getenv("TEST_POSTGRES_URL") or os.getenv("DATABASE_URL", "")
if DATABASE_URL.startswith("postgresql+psycopg://"):
    DATABASE_URL = DATABASE_URL.replace("postgresql+psycopg://", "postgresql+psycopg2://", 1)

def _is_local_disposable_postgres(url: str) -> bool:
    try:
        return make_url(url).host in {"localhost", "127.0.0.1", "::1"}
    except Exception:
        return False


pytestmark = pytest.mark.skipif(
    not DATABASE_URL.startswith(("postgresql://", "postgresql+psycopg2://"))
    or not _is_local_disposable_postgres(DATABASE_URL),
    reason="requires disposable PostgreSQL benchmark database",
)

SCENARIO_COUNT = 1_000


def test_active_assessment_scope_index_matches_persisted_lookup():
    """The repeated assessment lookup must use its complete PostgreSQL scope key."""
    engine = create_engine(DATABASE_URL, pool_pre_ping=True)
    try:
        indexes = {
            item["name"]: item
            for item in inspect(engine).get_indexes("uncertainty_assessments")
        }
        expected_columns = [
            "person_id", "subject_type", "subject_id", "field", "is_active"
        ]
        index = indexes.get("ix_uncertainty_assessments_active_scope")
        assert index is not None, "active assessment scope index is missing"
        assert index.get("column_names") == expected_columns, index
    finally:
        engine.dispose()


def _primary_access_grant(person_id: str, caregiver_id: str) -> CaregiverAccessGrant:
    """Mirror the server-issued anonymous primary-caregiver grant in API fixtures."""
    return CaregiverAccessGrant(
        person_id=person_id,
        caregiver_id=caregiver_id,
        role="primary",
        access_scope="full_record",
        status="active",
        can_manage_members=True,
        granted_by_caregiver_id=caregiver_id,
    )



def test_1000_real_api_scenarios_persist_and_retrieve_unknown_care_threads():
    engine = create_engine(DATABASE_URL, pool_pre_ping=True)
    Session = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    suffix = uuid.uuid4().hex[:10]
    person_id = f"api10kp{suffix}"
    caregiver_id = f"api10kc{suffix}"
    token = f"api10k-token-{suffix}"
    token_hash = hashlib.sha256(token.encode()).hexdigest()

    def override_get_db():
        db = Session()
        try:
            yield db
        finally:
            db.close()

    original_session_local = main_module.SessionLocal
    app.dependency_overrides[get_db] = override_get_db
    main_module.SessionLocal = Session
    try:
        with Session() as db:
            db.add(Person(id=person_id, name="Synthetic API benchmark person"))
            db.flush()
            db.add(Caregiver(
                id=caregiver_id,
                name="Synthetic API benchmark caregiver",
                relationship="family",
                person_id=person_id,
            ))
            db.flush()
            db.add(_primary_access_grant(person_id, caregiver_id))
            db.add(AnonymousSession(
                id=f"api10ks{suffix}",
                person_id=person_id,
                caregiver_id=caregiver_id,
                token_hash=token_hash,
                expires_at=datetime.now(timezone.utc) + timedelta(hours=3),
            ))
            db.commit()

        headers = {"Authorization": f"Bearer {token}"}
        with TestClient(app) as client:
            for index in range(SCENARIO_COUNT):
                subject_id = f"api-thread-{index:04d}"
                response = client.post(
                    "/api/v1/uncertainty/analyze",
                    headers=headers,
                    json={
                        "person_id": person_id,
                        "subject_type": ("appointment", "medication", "mobility", "nutrition", "sleep")[index % 5],
                        "subject_id": subject_id,
                        "field": "current_status",
                        "claim": f"Independently labelled missing-status scenario {index:04d}.",
                        "task": "recommendation",
                        "evidence_ids": [],
                        "required_fields": ["current_status"],
                    },
                )
                assert response.status_code == 200, (
                    f"scenario={index:04d} status={response.status_code} body={response.text}"
                )
                payload = response.json()
                assert payload["analysis"]["epistemic_state"] == "unknown", f"scenario={index:04d}"
                assert payload["analysis"]["conclusion_confidence"] is None, f"scenario={index:04d}"
                assert payload["analysis"]["review_required"] is True, f"scenario={index:04d}"

            # A new HTTP request obtains a new dependency-managed SQLAlchemy session.
            listed = client.get(
                f"/api/v1/uncertainty/assessments/{person_id}",
                headers=headers,
            )
            assert listed.status_code == 200, listed.text
            rows = listed.json()
            actual_subjects = {row["subject_id"] for row in rows}
            expected_subjects = {f"api-thread-{index:04d}" for index in range(SCENARIO_COUNT)}
            assert expected_subjects <= actual_subjects
            assert len(expected_subjects & actual_subjects) == SCENARIO_COUNT
            for row in rows:
                if row["subject_id"] in expected_subjects:
                    assert row["epistemic_state"] == "unknown"
                    assert row.get("confidence") is None

            # A second identity cannot read the benchmark person's assessment set.
            other_person_id = f"api10ko{suffix}"
            other_caregiver_id = f"api10kd{suffix}"
            other_token = f"api10k-other-{suffix}"
            with Session() as db:
                db.add(Person(id=other_person_id, name="Isolated synthetic person"))
                db.flush()
                db.add(Caregiver(
                    id=other_caregiver_id,
                    name="Isolated synthetic caregiver",
                    relationship="family",
                    person_id=other_person_id,
                ))
                db.flush()
                db.add(_primary_access_grant(other_person_id, other_caregiver_id))
                db.add(AnonymousSession(
                    id=f"api10ko-session-{suffix}",
                    person_id=other_person_id,
                    caregiver_id=other_caregiver_id,
                    token_hash=hashlib.sha256(other_token.encode()).hexdigest(),
                    expires_at=datetime.now(timezone.utc) + timedelta(hours=3),
                ))
                db.commit()
            denied = client.get(
                f"/api/v1/uncertainty/assessments/{person_id}",
                headers={"Authorization": f"Bearer {other_token}"},
            )
            assert denied.status_code == 403, denied.text

        print(f"MESSY_CARE_POSTGRES_API_SCENARIOS_EXECUTED={SCENARIO_COUNT}")
        print(f"MESSY_CARE_POSTGRES_API_ASSESSMENTS_RETRIEVED={SCENARIO_COUNT}")
        print("MESSY_CARE_POSTGRES_API_FRESH_HTTP_SESSION=PASS")
        print("MESSY_CARE_POSTGRES_API_CROSS_PERSON_ISOLATION=PASS")
    finally:
        app.dependency_overrides.clear()
        main_module.SessionLocal = original_session_local
        engine.dispose()


def test_100_real_api_care_history_lifecycles_preserve_corrections_conflicts_and_questions():
    """100 PostgreSQL-backed write/read lifecycles across evidence, correction, conflict and question APIs.

    This complements the 1,000 missing-evidence assessment journeys. Each lifecycle
    uses independent source records and exact source spans, then retrieves the
    persisted result through fresh HTTP requests and a fresh SQLAlchemy session.
    """
    from app.models.care import Evidence
    from app.models.care_continuity import EvidenceObservation
    from app.models.uncertainty import Contradiction, OpenQuestion

    engine = create_engine(DATABASE_URL, pool_pre_ping=True)
    Session = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    suffix = uuid.uuid4().hex[:10]
    person_id = f"life10kp{suffix}"
    uploader_id = f"life10ku{suffix}"
    reporter_id = f"life10kr{suffix}"
    observer_id = f"life10ko{suffix}"
    token = f"life10k-token-{suffix}"

    def override_get_db():
        db = Session()
        try:
            yield db
        finally:
            db.close()

    original_session_local = main_module.SessionLocal
    app.dependency_overrides[get_db] = override_get_db
    main_module.SessionLocal = Session
    try:
        with Session() as db:
            db.add(Person(id=person_id, name="Synthetic care lifecycle person"))
            db.flush()
            db.add_all([
                Caregiver(id=uploader_id, name="Uploader", relationship="family", person_id=person_id),
                Caregiver(id=reporter_id, name="Reporter", relationship="family", person_id=person_id),
                Caregiver(id=observer_id, name="Observer", relationship="family", person_id=person_id),
            ])
            db.flush()
            db.add(_primary_access_grant(person_id, uploader_id))
            db.add(AnonymousSession(
                id=f"life10ks{suffix}",
                person_id=person_id,
                caregiver_id=uploader_id,
                token_hash=hashlib.sha256(token.encode()).hexdigest(),
                expires_at=datetime.now(timezone.utc) + timedelta(hours=3),
            ))
            db.commit()

        headers = {"Authorization": f"Bearer {token}"}
        expected = []
        with TestClient(app) as client:
            for index in range(100):
                subject_id = f"mobility-thread-{index:03d}"
                first_text = f"Reporter {index:03d} says walking support was needed at 08:15."
                first_response = client.post(
                    "/api/v1/evidence",
                    headers=headers,
                    json={
                        "person_id": person_id,
                        "type": "note",
                        "evidence_kind": "caregiver_report",
                        "epistemic_status": "unverified",
                        "source_text": first_text,
                        "uploaded_by_caregiver_id": uploader_id,
                        "reported_by_caregiver_id": reporter_id,
                        "reported_by_label": f"Reporter {index:03d}",
                        "collected_by_caregiver_id": observer_id,
                        "original_author": f"Shift handover {index:03d}",
                        "occurred_at": "2026-10-28T08:15:00+00:00",
                        "reported_at": "2026-10-29T09:00:00+00:00",
                        "collected_at": "2026-10-29T09:05:00+00:00",
                        "origin_channel": "family_handover",
                    },
                )
                assert first_response.status_code in {200, 201}, (
                    f"first evidence case={index}: {first_response.status_code} {first_response.text}"
                )
                first_evidence_id = first_response.json()["id"]

                first_passage = "walking support was needed"
                first_start = first_text.index(first_passage)
                first_observation = client.post(
                    f"/api/v1/care-continuity/evidence/{first_evidence_id}/observations",
                    headers=headers,
                    json={
                        "observation_kind": "caregiver_report",
                        "epistemic_status": "reported",
                        "subject_label": "Person receiving care",
                        "attribute": "mobility_support",
                        "value_text": "Needed walking support",
                        "observer_label": f"Reporter {index:03d}",
                        "source_passage": first_passage,
                        "source_span_start": first_start,
                        "source_span_end": first_start + len(first_passage),
                        "extraction_method": "benchmark_manual",
                        "extraction_version": "1",
                        "reported_at": "2026-10-29T09:00:00+00:00",
                    },
                )
                assert first_observation.status_code == 201, (
                    f"first observation case={index}: {first_observation.status_code} {first_observation.text}"
                )
                original_observation_id = first_observation.json()["id"]

                second_text = f"Reporter {index:03d} corrects the earlier wording: walking support was not confirmed."
                second_response = client.post(
                    "/api/v1/evidence",
                    headers=headers,
                    json={
                        "person_id": person_id,
                        "type": "note",
                        "evidence_kind": "caregiver_report",
                        "epistemic_status": "unverified",
                        "source_text": second_text,
                        "uploaded_by_caregiver_id": uploader_id,
                        "reported_by_caregiver_id": reporter_id,
                        "reported_by_label": f"Reporter {index:03d}",
                        "collected_by_caregiver_id": observer_id,
                        "original_author": f"Correction handover {index:03d}",
                        "occurred_at": "2026-10-28T08:15:00+00:00",
                        "reported_at": "2026-10-30T10:00:00+00:00",
                        "origin_channel": "family_handover",
                    },
                )
                assert second_response.status_code in {200, 201}, (
                    f"second evidence case={index}: {second_response.status_code} {second_response.text}"
                )
                second_evidence_id = second_response.json()["id"]
                correction_passage = "walking support was not confirmed"
                correction_start = second_text.index(correction_passage)
                correction = client.post(
                    f"/api/v1/care-continuity/evidence/{second_evidence_id}/observations",
                    headers=headers,
                    json={
                        "observation_kind": "caregiver_report",
                        "epistemic_status": "reported",
                        "subject_label": "Person receiving care",
                        "attribute": "mobility_support",
                        "value_text": "Walking support was not confirmed",
                        "observer_label": f"Reporter {index:03d}",
                        "source_passage": correction_passage,
                        "source_span_start": correction_start,
                        "source_span_end": correction_start + len(correction_passage),
                        "extraction_method": "caregiver_correction",
                        "extraction_version": "1",
                        "reported_at": "2026-10-30T10:00:00+00:00",
                        "supersedes_observation_id": original_observation_id,
                        "correction_rationale": "Reporter corrected the earlier structured interpretation.",
                    },
                )
                assert correction.status_code == 201, (
                    f"correction case={index}: {correction.status_code} {correction.text}"
                )
                correction_id = correction.json()["id"]

                conflict_response = client.post(
                    "/api/v1/uncertainty/contradictions",
                    headers=headers,
                    json={
                        "person_id": person_id,
                        "subject_type": "mobility",
                        "subject_id": subject_id,
                        "field": "mobility_support",
                        "description": "The first report and later correction disagree; retain both pending review.",
                        "evidence_ids": [first_evidence_id, second_evidence_id],
                        "resolution_status": "unresolved",
                    },
                )
                assert conflict_response.status_code == 200, (
                    f"conflict case={index}: {conflict_response.status_code} {conflict_response.text}"
                )
                conflict_id = conflict_response.json()["id"]
                assert conflict_response.json()["resolution_status"] == "unresolved"

                question_response = client.post(
                    "/api/v1/uncertainty/questions",
                    headers=headers,
                    json={
                        "person_id": person_id,
                        "question": f"Can the mobility support report for case {index:03d} be confirmed?",
                        "subject_type": "mobility",
                        "subject_id": subject_id,
                        "status": "open",
                        "evidence_ids": [first_evidence_id, second_evidence_id],
                        "necessity": "necessary",
                        "necessity_rationale": "The next mobility handoff depends on confirming the current support level.",
                        "intended_answerer_role": "reporting_caregiver",
                        "context": [{
                            "source_kind": "caregiver_report",
                            "source_id": first_evidence_id,
                            "necessity_assessment": {
                                "necessity_rationale": "The next mobility handoff depends on confirming the current support level.",
                                "decision_dependency": "The receiving caregiver cannot prepare the transfer plan until the current mobility support is confirmed.",
                                # This context points to first_evidence_id as its source_id.
                                # Keep its source-level evidence set exact; the question
                                # itself separately retains both reports for comparison.
                                "evidence_ids": [first_evidence_id],
                            },
                        }],
                        "created_by_caregiver_id": uploader_id,
                    },
                )
                assert question_response.status_code == 200, (
                    f"question case={index}: {question_response.status_code} {question_response.text}"
                )
                question_id = question_response.json()["id"]
                expected.append({
                    "subject_id": subject_id,
                    "first_evidence_id": first_evidence_id,
                    "second_evidence_id": second_evidence_id,
                    "original_observation_id": original_observation_id,
                    "correction_id": correction_id,
                    "conflict_id": conflict_id,
                    "question_id": question_id,
                })

            # Fresh HTTP retrieval verifies all independently created records.
            evidence_list = client.get(f"/api/v1/evidence/{person_id}", headers=headers)
            assert evidence_list.status_code == 200, evidence_list.text
            evidence_by_id = {row["id"]: row for row in evidence_list.json()}
            observations_seen = set()
            for item in expected:
                for evidence_id in (item["first_evidence_id"], item["second_evidence_id"]):
                    record = evidence_by_id[evidence_id]
                    assert record["uploaded_by_caregiver_id"] == uploader_id
                    assert record["reported_by_caregiver_id"] == reporter_id
                    assert record["collected_by_caregiver_id"] == observer_id
                    assert record["source_text_sha256"]
                    observed = client.get(
                        f"/api/v1/care-continuity/evidence/{evidence_id}/observations",
                        headers=headers,
                    )
                    assert observed.status_code == 200, observed.text
                    observations_seen.update(row["id"] for row in observed.json())

            conflicts = client.get(
                f"/api/v1/uncertainty/contradictions/{person_id}",
                headers=headers,
            )
            assert conflicts.status_code == 200, conflicts.text
            conflict_rows = {row["id"]: row for row in conflicts.json()}
            questions = client.get(
                f"/api/v1/uncertainty/questions/{person_id}",
                headers=headers,
            )
            assert questions.status_code == 200, questions.text
            question_rows = {row["id"]: row for row in questions.json()}

            for item in expected:
                assert item["original_observation_id"] in observations_seen
                assert item["correction_id"] in observations_seen
                conflict = conflict_rows[item["conflict_id"]]
                assert conflict["resolution_status"] == "unresolved"
                assert set(conflict["evidence_ids"]) == {
                    item["first_evidence_id"], item["second_evidence_id"]
                }
                question = question_rows[item["question_id"]]
                assert question["status"] == "open"
                assert set(question["evidence_ids"]) == {
                    item["first_evidence_id"], item["second_evidence_id"]
                }

        with Session() as db:
            assert db.query(Evidence).filter(Evidence.person_id == person_id).count() == 200
            assert db.query(EvidenceObservation).filter(
                EvidenceObservation.person_id == person_id
            ).count() == 200
            assert db.query(Contradiction).filter(Contradiction.person_id == person_id).count() == 100
            assert db.query(OpenQuestion).filter(OpenQuestion.person_id == person_id).count() == 100
            for item in expected:
                correction_row = db.query(EvidenceObservation).filter_by(
                    id=item["correction_id"], person_id=person_id
                ).one()
                assert correction_row.supersedes_observation_id == item["original_observation_id"]
                assert correction_row.correction_rationale
                original_row = db.query(EvidenceObservation).filter_by(
                    id=item["original_observation_id"], person_id=person_id
                ).one()
                assert original_row.supersedes_observation_id is None

        print("MESSY_CARE_POSTGRES_FULL_LIFECYCLES_EXECUTED=100")
        print("MESSY_CARE_POSTGRES_EVIDENCE_RECORDS=200")
        print("MESSY_CARE_POSTGRES_OBSERVATIONS=200")
        print("MESSY_CARE_POSTGRES_CORRECTION_LINEAGE=100")
        print("MESSY_CARE_POSTGRES_UNRESOLVED_CONTRADICTIONS=100")
        print("MESSY_CARE_POSTGRES_OPEN_QUESTIONS=100")
        print("MESSY_CARE_POSTGRES_LIFECYCLE_FRESH_HTTP_RETRIEVAL=PASS")
        print("MESSY_CARE_POSTGRES_LIFECYCLE_FRESH_SESSION=PASS")
    finally:
        app.dependency_overrides.clear()
        main_module.SessionLocal = original_session_local
        engine.dispose()


def test_postgres_open_question_answer_versions_and_historical_unresolved_retrieval():
    """Answer revisions remain append-only; old unresolved questions remain queryable."""
    from app.models.care import Evidence
    from app.models.uncertainty import OpenQuestion, OpenQuestionAnswerEvent

    engine = create_engine(DATABASE_URL, pool_pre_ping=True)
    Session = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    suffix = uuid.uuid4().hex[:10]
    person_id = f"qhistp{suffix}"
    caregiver_id = f"qhistc{suffix}"
    token = f"qhist-token-{suffix}"

    def override_get_db():
        db = Session()
        try:
            yield db
        finally:
            db.close()

    original_session_local = main_module.SessionLocal
    app.dependency_overrides[get_db] = override_get_db
    main_module.SessionLocal = Session
    try:
        with Session() as db:
            db.add(Person(id=person_id, name="Synthetic question history person"))
            db.flush()
            db.add(Caregiver(
                id=caregiver_id, name="Question history caregiver",
                relationship="family", person_id=person_id,
            ))
            db.flush()
            db.add(_primary_access_grant(person_id, caregiver_id))
            db.add(AnonymousSession(
                id=f"qhists{suffix}", person_id=person_id,
                caregiver_id=caregiver_id,
                token_hash=hashlib.sha256(token.encode()).hexdigest(),
                expires_at=datetime.now(timezone.utc) + timedelta(hours=3),
            ))
            db.commit()

        headers = {"Authorization": f"Bearer {token}"}
        with TestClient(app) as client:
            evidence_ids = []
            for index in range(2):
                response = client.post(
                    "/api/v1/evidence",
                    headers=headers,
                    json={
                        "person_id": person_id,
                        "type": "note",
                        "evidence_kind": "caregiver_report",
                        "epistemic_status": "unverified",
                        "source_text": f"Question answer source {index}: mobility status recorded.",
                        "uploaded_by_caregiver_id": caregiver_id,
                        "reported_by_caregiver_id": caregiver_id,
                        "reported_by_label": "Question history caregiver",
                        "occurred_at": f"2026-10-{20 + index:02d}T08:00:00+00:00",
                        "reported_at": f"2026-10-{21 + index:02d}T09:00:00+00:00",
                        "origin_channel": "family_handover",
                    },
                )
                assert response.status_code in {200, 201}, response.text
                evidence_ids.append(response.json()["id"])

            question_response = client.post(
                "/api/v1/uncertainty/questions",
                headers=headers,
                json={
                    "person_id": person_id,
                    "question": "Was walking support required on the earlier shift?",
                    "subject_type": "mobility",
                    "subject_id": "historical-mobility",
                    "status": "open",
                    "evidence_ids": evidence_ids[:1],
                    "necessity": "necessary",
                    "necessity_rationale": "The appointment preparation depends on knowing whether walking support was required.",
                    "intended_answerer_role": "reporting_caregiver",
                    "context": [{
                        "source_kind": "caregiver_report",
                        "source_id": evidence_ids[0],
                        "necessity_assessment": {
                            "necessity_rationale": "The appointment preparation depends on knowing whether walking support was required.",
                            "decision_dependency": "The caregiver cannot prepare an accurate mobility handoff until this is clarified.",
                            "evidence_ids": [evidence_ids[0]],
                        },
                    }],
                    "created_by_caregiver_id": caregiver_id,
                },
            )
            assert question_response.status_code == 200, question_response.text
            question_id = question_response.json()["id"]

            first_answer = client.patch(
                f"/api/v1/uncertainty/questions/{question_id}",
                headers=headers,
                json={
                    "status": "answered",
                    "answer": "The first source says support was required.",
                    "answer_provenance": "Initial review of source one.",
                    "evidence_ids": [evidence_ids[0]],
                },
            )
            assert first_answer.status_code == 200, first_answer.text

            revised_answer = client.patch(
                f"/api/v1/uncertainty/questions/{question_id}",
                headers=headers,
                json={
                    "status": "answered",
                    "answer": "The second source qualifies the first report; support remains unconfirmed.",
                    "answer_provenance": "Revised after reviewing the later source.",
                    "evidence_ids": [evidence_ids[1]],
                    "context": [{
                        "source_kind": "caregiver_report",
                        "source_id": evidence_ids[1],
                        "source_record_refs": [{
                            "record_type": "evidence",
                            "record_id": evidence_ids[1],
                        }],
                        "necessity_assessment": {
                            "necessity": "necessary",
                            "necessity_rationale": "The appointment preparation depends on knowing whether walking support was required.",
                            "decision_dependency": "The caregiver cannot prepare an accurate mobility handoff until the later source is reconciled with the earlier report.",
                            "evidence_ids": [evidence_ids[1]],
                        },
                    }],
                },
            )
            assert revised_answer.status_code == 200, revised_answer.text

            # Create older unresolved questions and verify the unfiltered history
            # endpoint returns them rather than only the latest item.
            historical_ids = []
            for index in range(50):
                response = client.post(
                    "/api/v1/uncertainty/questions",
                    headers=headers,
                    json={
                        "person_id": person_id,
                        "question": f"Historical unresolved mobility question {index:02d}?",
                        "subject_type": "mobility",
                        "subject_id": f"historical-thread-{index:02d}",
                        "status": "open",
                        "evidence_ids": [evidence_ids[0]],
                        "necessity": "necessary",
                        "necessity_rationale": "The mobility handoff depends on confirming when this was first noticed.",
                        "intended_answerer_role": "reporting_caregiver",
                        "context": [{
                            "source_kind": "caregiver_report",
                            "source_id": evidence_ids[0],
                            "necessity_assessment": {
                                "necessity_rationale": "The mobility handoff depends on confirming when this was first noticed.",
                                "decision_dependency": "The receiving caregiver cannot establish the timeline until this is clarified.",
                                "evidence_ids": [evidence_ids[0]],
                            },
                        }],
                        "created_by_caregiver_id": caregiver_id,
                    },
                )
                assert response.status_code == 200, (
                    f"historical question={index}: {response.status_code} {response.text}"
                )
                historical_ids.append(response.json()["id"])

            history = client.get(
                f"/api/v1/uncertainty/questions/{question_id}/answer-history",
                headers=headers,
            )
            assert history.status_code == 200, history.text
            versions = history.json()
            assert [row["answer_version"] for row in versions] == [1, 2]
            assert versions[0]["answer"] == "The first source says support was required."
            assert versions[1]["answer"] == (
                "The second source qualifies the first report; support remains unconfirmed."
            )
            assert versions[0]["evidence_ids"] == [evidence_ids[0]]
            assert versions[1]["evidence_ids"] == [evidence_ids[1]]

            all_questions = client.get(
                f"/api/v1/uncertainty/questions/{person_id}",
                params={"status": "answered"},
                headers=headers,
            )
            assert all_questions.status_code == 200, all_questions.text
            question_rows = {row["id"]: row for row in all_questions.json()}
            assert question_id in question_rows
            assert question_rows[question_id]["status"] == "answered"
            open_questions = client.get(
                f"/api/v1/uncertainty/questions/{person_id}",
                params={"status": "open"},
                headers=headers,
            )
            assert open_questions.status_code == 200, open_questions.text
            open_question_rows = {row["id"]: row for row in open_questions.json()}
            assert set(historical_ids).issubset(open_question_rows)
            assert all(open_question_rows[item]["status"] == "open" for item in historical_ids)

            # Another person must not be able to retrieve this question or its
            # answer history through the same session-bound API.
            denied = client.get(
                f"/api/v1/uncertainty/questions/other-person-{suffix}",
                headers=headers,
            )
            assert denied.status_code == 403, denied.text
            hidden_history = client.get(
                f"/api/v1/uncertainty/questions/{question_id}/answer-history",
                headers={"Authorization": f"Bearer invalid-{token}"},
            )
            assert hidden_history.status_code in {401, 403}, hidden_history.text

        with Session() as db:
            assert db.query(OpenQuestion).filter(
                OpenQuestion.person_id == person_id
            ).count() == 51
            events = db.query(OpenQuestionAnswerEvent).filter(
                OpenQuestionAnswerEvent.person_id == person_id,
                OpenQuestionAnswerEvent.question_id == question_id,
            ).order_by(OpenQuestionAnswerEvent.answer_version.asc()).all()
            assert len(events) == 2
            assert [event.answer_version for event in events] == [1, 2]
            assert events[0].evidence_ids == [evidence_ids[0]]
            assert events[1].evidence_ids == [evidence_ids[1]]

        print("MESSY_CARE_POSTGRES_QUESTION_ANSWER_VERSIONS=2")
        print("MESSY_CARE_POSTGRES_HISTORICAL_OPEN_QUESTIONS=50")
        print("MESSY_CARE_POSTGRES_QUESTION_HISTORY_FRESH_SESSION=PASS")
        print("MESSY_CARE_POSTGRES_QUESTION_HISTORY_AUTHORIZATION=PASS")
    finally:
        app.dependency_overrides.clear()
        main_module.SessionLocal = original_session_local
        engine.dispose()


def test_postgres_as_of_reconstruction_uses_recorded_change_time_not_event_time():
    """Late-arriving event facts do not rewrite what the record contained earlier."""
    import json
    from datetime import datetime, timezone
    from app.models.care import Correction
    from app.models.care_continuity import CareStateRevision, CareDependencyReassessment

    engine = create_engine(DATABASE_URL, pool_pre_ping=True)
    Session = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    suffix = uuid.uuid4().hex[:10]
    person_id = f"asofp{suffix}"
    caregiver_id = f"asofc{suffix}"
    token = f"asof-token-{suffix}"
    target_id = f"mobility-claim-{suffix}"
    first_recorded = datetime(2026, 10, 20, 10, 0, tzinfo=timezone.utc)
    late_recorded = datetime(2026, 10, 30, 10, 0, tzinfo=timezone.utc)
    event_time = datetime(2026, 10, 15, 7, 30, tzinfo=timezone.utc)

    def override_get_db():
        db = Session()
        try:
            yield db
        finally:
            db.close()

    original_session_local = main_module.SessionLocal
    app.dependency_overrides[get_db] = override_get_db
    main_module.SessionLocal = Session
    try:
        with Session() as db:
            db.add(Person(id=person_id, name="Synthetic as-of reconstruction person"))
            db.flush()
            db.add(Caregiver(
                id=caregiver_id, name="As-of caregiver",
                relationship="family", person_id=person_id,
            ))
            db.flush()
            db.add(_primary_access_grant(person_id, caregiver_id))
            db.add(AnonymousSession(
                id=f"asofs{suffix}", person_id=person_id,
                caregiver_id=caregiver_id,
                token_hash=hashlib.sha256(token.encode()).hexdigest(),
                expires_at=datetime.now(timezone.utc) + timedelta(hours=3),
            ))
            db.flush()
            # The event occurred on Oct 15, but was not recorded until Oct 30.
            # On Oct 20, the record therefore still contained only revision one.
            db.add_all([
                CareStateRevision(
                    id=f"asof-r1-{suffix}", person_id=person_id,
                    target_type="care_assertions", target_id=target_id,
                    revision_number=1, change_kind="created",
                    before_state=None,
                    after_state=json.dumps({
                        "asserted_value": "no mobility report recorded",
                        "event_time": None,
                        "record_time": first_recorded.isoformat(),
                    }),
                    evidence_ids=[], changed_by_caregiver_id=caregiver_id,
                    changed_at=first_recorded,
                ),
                CareStateRevision(
                    id=f"asof-r2-{suffix}", person_id=person_id,
                    target_type="care_assertions", target_id=target_id,
                    revision_number=2, change_kind="updated",
                    before_state=json.dumps({"asserted_value": "no mobility report recorded"}),
                    after_state=json.dumps({
                        "asserted_value": "caregiver later reported walking support was needed",
                        "event_time": event_time.isoformat(),
                        "record_time": late_recorded.isoformat(),
                        "late_arrival": True,
                    }),
                    evidence_ids=[], changed_by_caregiver_id=caregiver_id,
                    changed_at=late_recorded,
                ),
                CareStateRevision(
                    id=f"asof-monday-event-r1-{suffix}", person_id=person_id,
                    target_type="care_events", target_id=f"asof-mobility-event-{suffix}",
                    revision_number=1, change_kind="created",
                    before_state=None,
                    after_state=json.dumps({
                        "id": f"asof-mobility-event-{suffix}",
                        "description": "Caregiver reported that Mum felt unsteady on Monday.",
                        "occurred_at": "2026-11-02T09:00:00+00:00",
                        "recorded_at": "2026-11-02T10:00:00+00:00",
                        "epistemic_status": "caregiver_reported",
                    }),
                    evidence_ids=[], changed_by_caregiver_id=caregiver_id,
                    changed_at=datetime(2026, 11, 2, 10, 0, tzinfo=timezone.utc),
                ),
                CareStateRevision(
                    id=f"asof-wednesday-event-r2-{suffix}", person_id=person_id,
                    target_type="care_events", target_id=f"asof-mobility-event-{suffix}",
                    revision_number=2, change_kind="updated",
                    before_state=json.dumps({
                        "description": "Caregiver reported that Mum felt unsteady on Monday.",
                        "occurred_at": "2026-11-02T09:00:00+00:00",
                    }),
                    after_state=json.dumps({
                        "id": f"asof-mobility-event-{suffix}",
                        "description": "Caregiver corrected the observation: Mum felt unsteady on Tuesday.",
                        "occurred_at": "2026-11-03T09:00:00+00:00",
                        "recorded_at": "2026-11-04T11:00:00+00:00",
                        "correction_status": "corrected",
                    }),
                    evidence_ids=[], changed_by_caregiver_id=caregiver_id,
                    changed_at=datetime(2026, 11, 4, 11, 0, tzinfo=timezone.utc),
                ),
                CareStateRevision(
                    id=f"asof-friday-document-r1-{suffix}", person_id=person_id,
                    target_type="capture_analyses", target_id=f"asof-late-document-{suffix}",
                    revision_number=1, change_kind="created",
                    before_state=None,
                    after_state=json.dumps({
                        "id": f"asof-late-document-{suffix}",
                        "title": "Uploaded care note",
                        "text": "The note describes an unsteady episode on Sunday, November 1.",
                        "occurred_at": "2026-11-01T09:00:00+00:00",
                        "recorded_at": "2026-11-06T12:00:00+00:00",
                        "source_type": "document_extraction",
                    }),
                    evidence_ids=[], changed_by_caregiver_id=caregiver_id,
                    changed_at=datetime(2026, 11, 6, 12, 0, tzinfo=timezone.utc),
                ),
            ])
            db.add(Correction(
                id=f"asof-correction-{suffix}",
                person_id=person_id,
                target_type="care_event",
                target_id=f"asof-mobility-event-{suffix}",
                original_text="Mum felt unsteady on Monday.",
                corrected_text="Mum felt unsteady on Tuesday.",
                reason="The caregiver corrected the event date.",
                caregiver_id=caregiver_id,
                idempotency_key=f"asof-correction-{suffix}",
                request_sha256=hashlib.sha256(f"asof-correction-{suffix}".encode()).hexdigest(),
                processing_status="completed",
                created_at=datetime(2026, 11, 4, 9, 0, tzinfo=timezone.utc),
                processed_at=datetime(2026, 11, 4, 9, 1, tzinfo=timezone.utc),
            ))
            db.flush()
            db.add(CareDependencyReassessment(
                id=f"asof-dependency-pending-{suffix}",
                person_id=person_id,
                correction_id=f"asof-correction-{suffix}",
                changed_record_type="care_event",
                changed_record_id=f"asof-mobility-event-{suffix}",
                dependent_type="appointment",
                dependent_id=f"asof-appointment-{suffix}",
                consumer_kind="appointment",
                dependency_path=[
                    {"record_type": "care_event", "record_id": f"asof-mobility-event-{suffix}"},
                    {"record_type": "appointment", "record_id": f"asof-appointment-{suffix}"},
                ],
                prerequisite_revision_vector=[],
                outcome_status="review_required",
                reason_code="prerequisite_corrected",
                created_by_caregiver_id=caregiver_id,
                created_at=datetime(2026, 11, 4, 9, 2, tzinfo=timezone.utc),
            ))
            db.flush()
            db.add(CareDependencyReassessment(
                id=f"asof-dependency-reviewed-{suffix}",
                person_id=person_id,
                correction_id=f"asof-correction-{suffix}",
                changed_record_type="care_event",
                changed_record_id=f"asof-mobility-event-{suffix}",
                dependent_type="appointment",
                dependent_id=f"asof-appointment-{suffix}",
                consumer_kind="appointment",
                dependency_path=[
                    {"record_type": "care_event", "record_id": f"asof-mobility-event-{suffix}"},
                    {"record_type": "appointment", "record_id": f"asof-appointment-{suffix}"},
                ],
                prerequisite_revision_vector=[],
                outcome_status="reviewed_current",
                supersedes_id=f"asof-dependency-pending-{suffix}",
                reason_code="caregiver_reviewed_current_output",
                review_rationale="The appointment was checked against the corrected event history.",
                created_by_caregiver_id=caregiver_id,
                created_at=datetime(2026, 11, 6, 12, 0, tzinfo=timezone.utc),
            ))
            db.commit()

        headers = {"Authorization": f"Bearer {token}"}
        with TestClient(app) as client:
            earlier = client.get(
                f"/api/v1/care-continuity/state-revisions/care_assertions/{target_id}/as-of",
                headers=headers,
                params={"as_of": "2026-10-25T10:00:00+00:00"},
            )
            assert earlier.status_code == 200, earlier.text
            earlier_body = earlier.json()
            assert earlier_body["revision_number"] == 1
            assert earlier_body["state"]["asserted_value"] == "no mobility report recorded"

            later = client.get(
                f"/api/v1/care-continuity/state-revisions/care_assertions/{target_id}/as-of",
                headers=headers,
                params={"as_of": "2026-10-31T10:00:00+00:00"},
            )
            assert later.status_code == 200, later.text
            later_body = later.json()
            assert later_body["revision_number"] == 2
            assert later_body["state"]["event_time"] == event_time.isoformat()
            assert later_body["state"]["record_time"] == late_recorded.isoformat()
            assert later_body["recorded_change_at"].startswith("2026-10-30")

            # Equivalent instant expressed with a different UTC offset must
            # select the same revision.
            offset_query = client.get(
                f"/api/v1/care-continuity/state-revisions/care_assertions/{target_id}/as-of",
                headers=headers,
                params={"as_of": "2026-10-25T11:00:00+01:00"},
            )
            assert offset_query.status_code == 200, offset_query.text
            assert offset_query.json()["revision_number"] == 1

            # A Monday observation corrected on Wednesday and a Friday-arriving
            # document describing an earlier Sunday event must remain distinct
            # across historical cutoffs.
            tuesday_projection = client.get(
                "/api/v1/care-continuity/state-reconstruction/as-of",
                headers=headers,
                params={"as_of": "2026-11-03T23:59:00+00:00"},
            )
            assert tuesday_projection.status_code == 200, tuesday_projection.text
            temporal_semantics = tuesday_projection.json()["temporal_semantics"]
            assert temporal_semantics["as_of_basis"] == "recorded_change_at"
            assert temporal_semantics["answers_event_time_question"] is False
            tuesday_items = {item["target_id"]: item for item in tuesday_projection.json()["items"]}
            assert f"asof-mobility-event-{suffix}" in tuesday_items
            assert f"asof-late-document-{suffix}" not in tuesday_items
            assert tuesday_items[f"asof-mobility-event-{suffix}"]["state"]["occurred_at"] == "2026-11-02T09:00:00+00:00"
            assert tuesday_projection.json()["append_only_history"]["corrections"] == []
            assert tuesday_projection.json()["append_only_history"]["dependency_reassessments"] == []

            thursday_projection = client.get(
                "/api/v1/care-continuity/state-reconstruction/as-of",
                headers=headers,
                params={"as_of": "2026-11-05T23:59:00+00:00"},
            )
            assert thursday_projection.status_code == 200, thursday_projection.text
            thursday_items = {item["target_id"]: item for item in thursday_projection.json()["items"]}
            assert thursday_items[f"asof-mobility-event-{suffix}"]["state"]["occurred_at"] == "2026-11-03T09:00:00+00:00"
            assert thursday_items[f"asof-mobility-event-{suffix}"]["state"]["correction_status"] == "corrected"
            assert f"asof-late-document-{suffix}" not in thursday_items
            thursday_history = thursday_projection.json()["append_only_history"]
            assert [item["correction_id"] for item in thursday_history["corrections"]] == [f"asof-correction-{suffix}"]
            assert [item["outcome_status"] for item in thursday_history["dependency_reassessments"]] == ["review_required"]

            saturday_projection = client.get(
                "/api/v1/care-continuity/state-reconstruction/as-of",
                headers=headers,
                params={"as_of": "2026-11-07T23:59:00+00:00"},
            )
            assert saturday_projection.status_code == 200, saturday_projection.text
            saturday_items = {item["target_id"]: item for item in saturday_projection.json()["items"]}
            assert f"asof-late-document-{suffix}" in saturday_items
            assert saturday_items[f"asof-late-document-{suffix}"]["state"]["occurred_at"] == "2026-11-01T09:00:00+00:00"
            assert saturday_items[f"asof-late-document-{suffix}"]["state"]["recorded_at"] == "2026-11-06T12:00:00+00:00"
            saturday_history = saturday_projection.json()["append_only_history"]
            assert [item["outcome_status"] for item in saturday_history["dependency_reassessments"]] == ["review_required", "reviewed_current"]
            assert saturday_history["dependency_reassessments"][1]["supersedes_id"] == f"asof-dependency-pending-{suffix}"
            assert saturday_history["dependency_reassessments"][1]["supersession_scope_validation"] == "same_consumer_verified"

            # The bounded record-wide projection must use the same recorded-time
            # boundary and must not expose another person's revisions.
            projection = client.get(
                "/api/v1/care-continuity/state-reconstruction/as-of",
                headers=headers,
                params={"as_of": "2026-10-25T10:00:00Z"},
            )
            assert projection.status_code == 200, projection.text
            projected = {
                (item["target_type"], item["target_id"]): item
                for item in projection.json()["items"]
            }
            assert ("care_assertions", target_id) in projected
            assert projected[("care_assertions", target_id)]["revision_number"] == 1

            denied = client.get(
                f"/api/v1/care-continuity/state-revisions/care_assertions/{target_id}/as-of",
                headers={"Authorization": f"Bearer invalid-{token}"},
                params={"as_of": "2026-10-31T10:00:00Z"},
            )
            assert denied.status_code in {401, 403}, denied.text

        with Session() as db:
            versions = db.query(CareStateRevision).filter(
                CareStateRevision.person_id == person_id,
                CareStateRevision.target_id == target_id,
            ).order_by(CareStateRevision.revision_number.asc()).all()
            assert [row.revision_number for row in versions] == [1, 2]
            assert versions[0].changed_at == first_recorded
            assert versions[1].changed_at == late_recorded

        print("MESSY_CARE_POSTGRES_AS_OF_BEFORE_LATE_ARRIVAL=PASS")
        print("MESSY_CARE_POSTGRES_AS_OF_AFTER_LATE_ARRIVAL=PASS")
        print("MESSY_CARE_POSTGRES_EVENT_TIME_RECORD_TIME_DISTINCT=PASS")
        print("MESSY_CARE_POSTGRES_AS_OF_OFFSET_NORMALIZATION=PASS")
        print("MESSY_CARE_POSTGRES_AS_OF_PERSON_ISOLATION=PASS")
    finally:
        app.dependency_overrides.clear()
        main_module.SessionLocal = original_session_local
        engine.dispose()

def test_postgres_as_of_projection_preserves_person_scoped_review_and_freshness_history(create_cuaf_authorized_assertion, withdraw_cuaf_authorized_assertion):
    from app.models.care import CareEvent, Evidence
    from app.models.care_continuity import (
        CareAssertion,
        EvidenceClaimAssessment,
        EvidenceReviewRecord,
        EvidenceFreshnessAssessment,
        EvidenceFreshnessPolicy,
        EvidenceCompletenessAssessment,
        EvidenceCompletenessPolicy,
    )
    import app.api.collaboration as collaboration
    from app.services.claim_provenance import build_claim_provenance, unmatched_material_claims

    engine = create_engine(DATABASE_URL, pool_pre_ping=True)
    Session = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    suffix = uuid.uuid4().hex[:10]
    person_id = f"asof-owner-{suffix}"
    caregiver_id = f"asof-owner-caregiver-{suffix}"
    other_person_id = f"asof-other-{suffix}"
    other_caregiver_id = f"asof-other-caregiver-{suffix}"
    token = f"asof-token-{suffix}"
    other_token = f"asof-other-token-{suffix}"
    before = datetime(2026, 10, 28, 10, 0, tzinfo=timezone.utc)
    after = datetime(2026, 10, 28, 13, 0, tzinfo=timezone.utc)
    as_of = datetime(2026, 10, 28, 12, 0, tzinfo=timezone.utc)

    def override_get_db():
        db = Session()
        try:
            yield db
        finally:
            db.close()

    original_session_local = main_module.SessionLocal
    app.dependency_overrides[get_db] = override_get_db
    main_module.SessionLocal = Session
    try:
        with Session() as db:
            db.add_all([
                Person(id=person_id, name="PostgreSQL as-of owner"),
                Person(id=other_person_id, name="PostgreSQL as-of other person"),
            ])
            db.flush()
            db.add_all([
                Caregiver(id=caregiver_id, name="Owner caregiver", relationship="family", person_id=person_id),
                Caregiver(id=other_caregiver_id, name="Other caregiver", relationship="family", person_id=other_person_id),
            ])
            db.flush()
            db.add_all([
                _primary_access_grant(person_id, caregiver_id),
                _primary_access_grant(other_person_id, other_caregiver_id),
                AnonymousSession(
                    id=f"asof-session-{suffix}",
                    person_id=person_id,
                    caregiver_id=caregiver_id,
                    token_hash=hashlib.sha256(token.encode()).hexdigest(),
                    expires_at=datetime.now(timezone.utc) + timedelta(hours=3),
                ),
                AnonymousSession(
                    id=f"asof-other-session-{suffix}",
                    person_id=other_person_id,
                    caregiver_id=other_caregiver_id,
                    token_hash=hashlib.sha256(other_token.encode()).hexdigest(),
                    expires_at=datetime.now(timezone.utc) + timedelta(hours=3),
                ),
            ])

            evidence = Evidence(
                id=f"asof-evidence-{suffix}",
                person_id=person_id,
                type="note",
                source_text="Caregiver reported that Mum woke twice overnight.",
                uploaded_by_caregiver_id=caregiver_id,
                evidence_status="recorded",
                source_type="caregiver_report",
                uploaded_at=before,
            )
            foreign_evidence = Evidence(
                id=f"asof-foreign-evidence-{suffix}",
                person_id=other_person_id,
                type="note",
                source_text="Private evidence belonging to another care record.",
                uploaded_by_caregiver_id=other_caregiver_id,
                evidence_status="recorded",
                source_type="caregiver_report",
                uploaded_at=before,
            )
            freshness_policy = EvidenceFreshnessPolicy(
                id=f"asof-freshness-policy-{suffix}",
                person_id=person_id,
                domain_key="sleep",
                policy_version="freshness-v1",
                max_age_days=30,
                historical_after_days=90,
                rationale="Bounded review interval for sleep evidence.",
                created_by_caregiver_id=caregiver_id,
            )
            foreign_freshness_policy = EvidenceFreshnessPolicy(
                id=f"asof-ffp-{suffix}",
                person_id=other_person_id,
                domain_key="sleep",
                policy_version="freshness-v1",
                max_age_days=30,
                historical_after_days=90,
                rationale="Other person's bounded review interval.",
                created_by_caregiver_id=other_caregiver_id,
            )
            completeness_policy = EvidenceCompletenessPolicy(
                id=f"asof-completeness-policy-{suffix}",
                person_id=person_id,
                domain_key="sleep",
                purpose_key="companion_response",
                policy_version="completeness-v1",
                required_fields=["source", "event_time"],
                rationale="Required provenance for a longitudinal sleep answer.",
                created_by_caregiver_id=caregiver_id,
            )
            foreign_completeness_policy = EvidenceCompletenessPolicy(
                id=f"asof-fcp-{suffix}",
                person_id=other_person_id,
                domain_key="sleep",
                purpose_key="companion_response",
                policy_version="completeness-v1",
                required_fields=["source", "event_time"],
                rationale="Other person's required provenance.",
                created_by_caregiver_id=other_caregiver_id,
            )
            owner_event = CareEvent(
                id=f"asof-owner-event-{suffix}",
                person_id=person_id,
                event_type="observation",
                status="recorded",
                occurred_at=before,
                title="Mobility report",
                description="Caregiver reported that Mum felt unsteady near the kitchen.",
                evidence_ids=[evidence.id],
                created_by_caregiver_id=caregiver_id,
                time_provenance="caregiver_reported",
            )
            foreign_event = CareEvent(
                id=f"asof-foreign-event-{suffix}",
                person_id=other_person_id,
                event_type="observation",
                status="recorded",
                occurred_at=before,
                title="Mobility report",
                description="Caregiver reported that Mum felt unsteady.",
                evidence_ids=[],
                created_by_caregiver_id=other_caregiver_id,
                time_provenance="caregiver_reported",
            )
            db.add_all([
                evidence, foreign_evidence, freshness_policy, foreign_freshness_policy,
                completeness_policy, foreign_completeness_policy, owner_event, foreign_event,
            ])
            db.flush()
            claim = create_cuaf_authorized_assertion(
                db, person_id=person_id, caregiver_id=caregiver_id,
                assertion_id=f"asof-claim-{suffix}", subject_type="care_recipient",
                subject_id=person_id, field="sleep", assertion_kind="current_state",
                asserted_value="Caregiver reported waking twice overnight.",
                source_label="Caregiver report",
                source_text="Caregiver reported that Mum woke twice overnight.",
                evidence_ids=[evidence.id], assertion_status="reported",
                recorded_at=before, prevalidated_scope=True,
            )
            claim_v2 = create_cuaf_authorized_assertion(
                db, person_id=person_id, caregiver_id=caregiver_id,
                assertion_id=f"asof-claim-v2-{suffix}", subject_type="care_recipient",
                subject_id=person_id, field="sleep", assertion_kind="current_state",
                asserted_value="Earlier caregiver report withdrawn after correction.",
                source_label="Caregiver correction",
                source_text="The caregiver withdrew the earlier sleep report.",
                evidence_ids=[evidence.id], assertion_status="reported",
                recorded_at=before + timedelta(minutes=30), prevalidated_scope=True,
            )
            withdraw_cuaf_authorized_assertion(
                db, claim_v2, person_id=person_id, caregiver_id=caregiver_id,
                prevalidated_scope=True,
            )
            foreign_reviewer_claim = create_cuaf_authorized_assertion(
                db, person_id=person_id, caregiver_id=caregiver_id,
                assertion_id=f"asof-frc-{suffix}",
                subject_type="care_recipient", subject_id=person_id,
                field="mobility", assertion_kind="current_state",
                asserted_value="Caregiver reported that Mum walked independently.",
                source_label="Caregiver report",
                source_text="Caregiver reported that Mum walked independently.",
                evidence_ids=[evidence.id], assertion_status="reported",
                recorded_at=before, prevalidated_scope=True,
            )
            conflict_claim = create_cuaf_authorized_assertion(
                db, person_id=person_id, caregiver_id=caregiver_id,
                assertion_id=f"asof-conflict-claim-{suffix}",
                subject_type="care_recipient", subject_id=person_id,
                field="mobility", assertion_kind="current_state",
                asserted_value="Caregiver reported that Mum felt unsteady near the kitchen.",
                source_label="Caregiver report",
                source_text="Caregiver reported that Mum felt unsteady near the kitchen.",
                evidence_ids=[evidence.id], assertion_status="reported",
                recorded_at=before, prevalidated_scope=True,
            )
            foreign_claim = create_cuaf_authorized_assertion(
                db, person_id=other_person_id, caregiver_id=other_caregiver_id,
                assertion_id=f"asof-foreign-claim-{suffix}",
                subject_type="care_recipient", subject_id=other_person_id,
                field="sleep", assertion_kind="current_state",
                asserted_value="Other caregiver report.",
                source_label="Other caregiver report",
                source_text="Other caregiver reported a sleep change.",
                evidence_ids=[foreign_evidence.id], assertion_status="reported",
                recorded_at=before, prevalidated_scope=True,
            )
            db.info["scal_person_id"] = person_id
            db.info["scal_caregiver_id"] = caregiver_id
            db.execute(
                text(
                    "SELECT set_config('app.current_person_id', :person_id, true), "
                    "set_config('app.current_caregiver_id', :caregiver_id, true)"
                ),
                {"person_id": person_id, "caregiver_id": caregiver_id},
            )
            db.add_all([
                EvidenceReviewRecord(
                    id=f"asof-review-before-{suffix}",
                    person_id=person_id,
                    evidence_id=evidence.id,
                    review_type="reliability",
                    outcome="unverified",
                    rationale="The original author remains unconfirmed.",
                    criteria=[{"criterion": "source attribution", "result": "incomplete"}],
                    policy_version="review-v1",
                    source_attribution_snapshot="{}",
                    reviewed_by_caregiver_id=caregiver_id,
                    created_at=before,
                ),
                EvidenceReviewRecord(
                    id=f"asof-rfr-{suffix}",
                    person_id=person_id,
                    evidence_id=evidence.id,
                    review_type="reliability",
                    outcome="unverified",
                    rationale="Reviewer belongs to another care record.",
                    criteria=[],
                    policy_version="review-v1",
                    source_attribution_snapshot="{}",
                    reviewed_by_caregiver_id=other_caregiver_id,
                    created_at=before,
                ),
                EvidenceReviewRecord(
                    id=f"asof-review-after-{suffix}",
                    person_id=person_id,
                    evidence_id=evidence.id,
                    review_type="reliability",
                    outcome="supported",
                    rationale="This review occurred after the requested instant.",
                    criteria=[],
                    policy_version="review-v1",
                    source_attribution_snapshot="{}",
                    reviewed_by_caregiver_id=caregiver_id,
                    created_at=after,
                ),
                EvidenceReviewRecord(
                    id=f"asof-review-foreign-{suffix}",
                    person_id=other_person_id,
                    evidence_id=foreign_evidence.id,
                    review_type="reliability",
                    outcome="supported",
                    rationale="Cross-person review must not appear.",
                    criteria=[],
                    policy_version="review-v1",
                    source_attribution_snapshot="{}",
                    reviewed_by_caregiver_id=other_caregiver_id,
                    created_at=before + timedelta(minutes=2),
                ),
                EvidenceClaimAssessment(
                    id=f"asof-cab-{suffix}",
                    person_id=person_id,
                    claim_id=claim.id,
                    claim_version=1,
                    status="unverified",
                    rationale="The caregiver report is retained without independent confirmation.",
                    policy_version="claim-v1",
                    evidence_links=[
                        {"evidence_id": evidence.id, "relationship": "supports"},
                        {"evidence_id": foreign_evidence.id, "relationship": "neutral"},
                    ],
                    reviewed_by_caregiver_id=caregiver_id,
                    created_at=before,
                ),
                EvidenceClaimAssessment(
                    id=f"asof-cab2-{suffix}",
                    person_id=person_id,
                    claim_id=claim.id,
                    claim_version=2,
                    status="withdrawn",
                    rationale="The caregiver withdrew the earlier report after correction.",
                    policy_version="claim-v1",
                    evidence_links=[{"evidence_id": evidence.id, "relationship": "supersedes"}],
                    reviewed_by_caregiver_id=caregiver_id,
                    supersedes_assessment_id=f"asof-cab-{suffix}",
                    superseded_by_claim_id=claim_v2.id,
                    created_at=before + timedelta(minutes=30),
                ),
                EvidenceClaimAssessment(
                    id=f"asof-cca-{suffix}",
                    person_id=person_id,
                    claim_id=conflict_claim.id,
                    claim_version=1,
                    status="conflicting",
                    rationale="Two persisted sources disagree about the mobility observation.",
                    policy_version="claim-assessment-v1",
                    evidence_links=[{"evidence_id": evidence.id, "relationship": "conflicts"}],
                    reviewed_by_caregiver_id=caregiver_id,
                    created_at=before + timedelta(minutes=10),
                ),
                EvidenceClaimAssessment(
                    id=f"asof-frca-{suffix}",
                    person_id=person_id,
                    claim_id=foreign_reviewer_claim.id,
                    claim_version=1,
                    status="supported",
                    rationale="This assessment was deliberately written by a caregiver from another care record.",
                    policy_version="claim-assessment-v1",
                    evidence_links=[{"evidence_id": evidence.id, "relationship": "supports"}],
                    reviewed_by_caregiver_id=other_caregiver_id,
                    created_at=before + timedelta(minutes=10),
                ),
                EvidenceClaimAssessment(
                    id=f"asof-caa-{suffix}",
                    person_id=person_id,
                    claim_id=claim.id,
                    claim_version=3,
                    status="supported",
                    rationale="This assessment occurred after the requested instant.",
                    policy_version="claim-v1",
                    evidence_links=[{"evidence_id": evidence.id, "relationship": "supports"}],
                    reviewed_by_caregiver_id=caregiver_id,
                    created_at=after,
                ),
                EvidenceClaimAssessment(
                    id=f"asof-caf-{suffix}",
                    person_id=other_person_id,
                    claim_id=foreign_claim.id,
                    claim_version=1,
                    status="supported",
                    rationale="Cross-person assessment must not appear.",
                    policy_version="claim-v1",
                    evidence_links=[{"evidence_id": foreign_evidence.id, "relationship": "supports"}],
                    reviewed_by_caregiver_id=other_caregiver_id,
                    created_at=before,
                ),
                EvidenceFreshnessAssessment(
                    id=f"asof-freshness-before-{suffix}",
                    person_id=person_id,
                    evidence_id=evidence.id,
                    policy_id=freshness_policy.id,
                    policy_version="freshness-v1",
                    freshness_status="needs_review",
                    source_time=before,
                    source_time_kind="event_occurrence",
                    assessed_at=before,
                    age_days=1,
                    rationale="The source has an explicit review boundary.",
                    assessed_by_caregiver_id=caregiver_id,
                ),
                EvidenceFreshnessAssessment(
                    id=f"asof-freshness-after-{suffix}",
                    person_id=person_id,
                    evidence_id=evidence.id,
                    policy_id=freshness_policy.id,
                    policy_version="freshness-v1",
                    freshness_status="current",
                    source_time=after,
                    source_time_kind="event_occurrence",
                    assessed_at=after,
                    age_days=0,
                    rationale="This assessment occurred after the requested instant.",
                    assessed_by_caregiver_id=caregiver_id,
                ),
                EvidenceFreshnessAssessment(
                    id=f"asof-freshness-foreign-{suffix}",
                    person_id=other_person_id,
                    evidence_id=foreign_evidence.id,
                    policy_id=foreign_freshness_policy.id,
                    policy_version="freshness-v1",
                    freshness_status="current",
                    source_time=before,
                    source_time_kind="event_occurrence",
                    assessed_at=before,
                    age_days=0,
                    rationale="Cross-person assessment must not appear.",
                    assessed_by_caregiver_id=other_caregiver_id,
                ),
                EvidenceCompletenessAssessment(
                    id=f"asof-completeness-before-{suffix}",
                    person_id=person_id,
                    policy_id=completeness_policy.id,
                    policy_version="completeness-v1",
                    subject_type="evidence",
                    subject_id=evidence.id,
                    assessment_status="partial",
                    required_fields=["source", "event_time"],
                    satisfied_fields=["event_time"],
                    missing_fields=["source"],
                    field_evidence_json="{}",
                    evidence_ids=[evidence.id, foreign_evidence.id],
                    rationale="Source attribution remains incomplete.",
                    assessment_basis="linked_source_coverage_only",
                    semantic_sufficiency="not_automatically_verified",
                    assessed_by_caregiver_id=caregiver_id,
                    assessed_at=before,
                ),
                EvidenceCompletenessAssessment(
                    id=f"asof-completeness-after-{suffix}",
                    person_id=person_id,
                    policy_id=completeness_policy.id,
                    policy_version="completeness-v1",
                    subject_type="evidence",
                    subject_id=evidence.id,
                    assessment_status="complete",
                    required_fields=["source", "event_time"],
                    satisfied_fields=["source", "event_time"],
                    missing_fields=[],
                    field_evidence_json="{}",
                    evidence_ids=[evidence.id],
                    rationale="This assessment occurred after the requested instant.",
                    assessment_basis="linked_source_coverage_only",
                    semantic_sufficiency="not_automatically_verified",
                    assessed_by_caregiver_id=caregiver_id,
                    assessed_at=after,
                ),
                EvidenceCompletenessAssessment(
                    id=f"asof-cfs-{suffix}",
                    person_id=person_id,
                    policy_id=completeness_policy.id,
                    policy_version="completeness-v1",
                    subject_type="evidence",
                    subject_id=foreign_evidence.id,
                    assessment_status="complete",
                    required_fields=["source", "event_time"],
                    satisfied_fields=["source", "event_time"],
                    missing_fields=[],
                    field_evidence_json="{}",
                    evidence_ids=[foreign_evidence.id],
                    rationale="This assessment points at another person's evidence.",
                    assessment_basis="linked_source_coverage_only",
                    semantic_sufficiency="not_automatically_verified",
                    assessed_by_caregiver_id=caregiver_id,
                    assessed_at=before,
                ),
                EvidenceCompletenessAssessment(
                    id=f"asof-completeness-foreign-{suffix}",
                    person_id=other_person_id,
                    policy_id=foreign_completeness_policy.id,
                    policy_version="completeness-v1",
                    subject_type="evidence",
                    subject_id=foreign_evidence.id,
                    assessment_status="complete",
                    required_fields=["source", "event_time"],
                    satisfied_fields=["source", "event_time"],
                    missing_fields=[],
                    field_evidence_json="{}",
                    evidence_ids=[foreign_evidence.id],
                    rationale="Cross-person assessment must not appear.",
                    assessment_basis="linked_source_coverage_only",
                    semantic_sufficiency="not_automatically_verified",
                    assessed_by_caregiver_id=other_caregiver_id,
                    assessed_at=before + timedelta(minutes=2),
                ),
            ])
            db.commit()

        with TestClient(app) as client:
            response = client.get(
                "/api/v1/care-continuity/state-reconstruction/as-of",
                headers={"Authorization": f"Bearer {token}"},
                params={"as_of": as_of.isoformat()},
            )
            assert response.status_code == 200, response.text
            history = response.json()["append_only_history"]
            assert history["evidence_reviews_status"] == "available"
            review_rows = history["evidence_reviews"]
            assert [row["review_id"] for row in review_rows] == [
                f"asof-review-before-{suffix}",
                f"asof-rfr-{suffix}",
            ]
            assert review_rows[0]["source_attribution_snapshot"] == "{}"
            assert review_rows[1]["reviewed_by_caregiver_id"] is None
            assert review_rows[1]["reviewer_scope_validation"] == "reviewer_not_verified"

            assert history["claim_assessments_status"] == "available"
            claim_rows = history["claim_assessments"]
            assert [row["assessment_id"] for row in claim_rows] == [
                f"asof-cab-{suffix}",
                f"asof-cca-{suffix}",
                f"asof-frca-{suffix}",
                f"asof-cab2-{suffix}",
            ]
            # Same-person conflict history remains visible; a reviewer from a
            # different care recipient is retained as unverified, not trusted.
            assert claim_rows[1]["status"] == "conflicting"
            assert claim_rows[2]["reviewed_by_caregiver_id"] is None
            assert claim_rows[2]["reviewer_scope_validation"] == "reviewer_not_verified"
            assert claim_rows[3]["supersedes_assessment_id"] == f"asof-cab-{suffix}"
            assert claim_rows[3]["superseded_by_claim_id"] == claim_v2.id
            assert [link["evidence_id"] for link in claim_rows[0]["evidence_links"]] == [evidence.id]

            assert history["freshness_assessments_status"] == "available"
            assert [row["assessment_id"] for row in history["freshness_assessments"]] == [
                f"asof-freshness-before-{suffix}"
            ]
            assert history["freshness_assessments"][0]["policy_domain"] == "sleep"
            assert history["freshness_assessments"][0]["policy_max_age_days"] == 30

            assert history["completeness_assessments_status"] == "available"
            assert [row["assessment_id"] for row in history["completeness_assessments"]] == [
                f"asof-completeness-before-{suffix}"
            ]
            assert history["completeness_assessments"][0]["evidence_ids"] == [evidence.id]
            assert history["completeness_assessments"][0]["semantic_sufficiency"] == "not_automatically_verified"
            assert history["completeness_assessments"][0]["policy_purpose"] == "companion_response"
            for forbidden_id in (
                f"asof-review-after-{suffix}",
                f"asof-review-foreign-{suffix}",
                f"asof-caa-{suffix}",
                f"asof-caf-{suffix}",
                f"asof-freshness-after-{suffix}",
                f"asof-freshness-foreign-{suffix}",
                f"asof-completeness-after-{suffix}",
                f"asof-cfs-{suffix}",
                f"asof-completeness-foreign-{suffix}",
            ):
                assert forbidden_id not in response.text

        with Session() as db:
            enriched = collaboration._enrich_qwen_claim_source_records(
                db,
                person_id,
                [
                    {
                        "record_type": "care_event",
                        "record_id": foreign_event.id,
                        "source_text": "Caregiver reported that Mum felt unsteady.",
                    },
                    {
                        "record_type": "care_record",
                        "record_id": f"unverified-context-id-{suffix}",
                        "source_text": "Mum's mobility has worsened.",
                    },
                ],
            )
            assert enriched == []
            owner_sources = collaboration._enrich_qwen_claim_source_records(
                db,
                person_id,
                [{
                    "record_type": "care_event",
                    "record_id": owner_event.id,
                    "source_text": "Caregiver reported that Mum felt unsteady near the kitchen.",
                }],
            )
            conflict_context = "Caregiver-attributed LCR assertion: " + __import__("json").dumps({
                "source_type": "assertions",
                "assertion_id": conflict_claim.id,
                "record": {
                    "id": conflict_claim.id,
                    "person_id": person_id,
                    "source_text": conflict_claim.source_text,
                    "assertion_status": conflict_claim.assertion_status,
                    "epistemic_state": conflict_claim.epistemic_state,
                },
            })
            conflict_sources = collaboration._enrich_qwen_claim_source_records(
                db, person_id, collaboration.context_lines_to_source_records([conflict_context])
            )
            assert len(conflict_sources) == 1
            assert conflict_sources[0]["claim_assessment_status"] == "conflicting"
            foreign_reviewer_context = "Caregiver-attributed LCR assertion: " + __import__("json").dumps({
                "source_type": "assertions",
                "assertion_id": foreign_reviewer_claim.id,
                "record": {
                    "id": foreign_reviewer_claim.id,
                    "person_id": person_id,
                    "source_text": foreign_reviewer_claim.source_text,
                    "assertion_status": foreign_reviewer_claim.assertion_status,
                    "epistemic_state": foreign_reviewer_claim.epistemic_state,
                },
            })
            foreign_reviewer_sources = collaboration._enrich_qwen_claim_source_records(
                db, person_id, collaboration.context_lines_to_source_records([foreign_reviewer_context])
            )
            assert len(foreign_reviewer_sources) == 1
            assert foreign_reviewer_sources[0]["claim_assessment_status"] == "invalid_reviewer"
            foreign_reviewer_provenance = build_claim_provenance(
                "Caregiver reported that Mum walked independently.",
                foreign_reviewer_sources,
                expected_person_id=person_id,
            )
            assert foreign_reviewer_provenance["claims"][0]["support_status"] == "matched_non_current_only"
            assert unmatched_material_claims(foreign_reviewer_provenance)
            unassessed_context = "Caregiver-attributed LCR assertion: " + __import__("json").dumps({
                "source_type": "assertions",
                "assertion_id": claim_v2.id,
                "record": {
                    "id": claim_v2.id,
                    "person_id": person_id,
                    "source_text": claim_v2.source_text,
                    "assertion_status": claim_v2.assertion_status,
                    "epistemic_state": claim_v2.epistemic_state,
                },
            })
            unassessed_sources = collaboration._enrich_qwen_claim_source_records(
                db, person_id, collaboration.context_lines_to_source_records([unassessed_context])
            )
            assert len(unassessed_sources) == 1
            assert unassessed_sources[0]["claim_assessment_status"] == "not_assessed"
            unassessed_provenance = build_claim_provenance(
                "The caregiver withdrew the earlier sleep report.",
                unassessed_sources,
                expected_person_id=person_id,
            )
            # The exact wording describes a withdrawal event, but the assertion itself is withdrawn;\n            # preserve the match as historical-only rather than treating it as current support.\n            assert unassessed_provenance["claims"][0]["support_status"] == "matched_historical_only"
            # This statement describes the withdrawal action, not a current
            # material care assertion. Its historical-only provenance and
            # unmatched statement count are the relevant contract here.
            assert unassessed_provenance["unmatched_statement_count"] == 1
            conflict_provenance = build_claim_provenance(
                "Caregiver reported that Mum felt unsteady near the kitchen.",
                conflict_sources,
                expected_person_id=person_id,
            )
            assert conflict_provenance["claims"][0]["support_status"] == "matched_non_current_only"
            assert unmatched_material_claims(conflict_provenance)

            supported = build_claim_provenance(
                "According to the caregiver: “Mum felt unsteady near the kitchen.”",
                owner_sources,
            )
            assert unmatched_material_claims(supported) == []
            unsupported = build_claim_provenance(
                "Mum's mobility has worsened.",
                owner_sources,
            )
            assert unmatched_material_claims(unsupported)
    finally:
        app.dependency_overrides.pop(get_db, None)
        main_module.SessionLocal = original_session_local
        engine.dispose()



def test_postgres_relationship_projection_rejects_foreign_or_unresolved_endpoints():
    """A relationship row cannot connect records across care-recipient boundaries."""
    engine = create_engine(DATABASE_URL, pool_pre_ping=True)
    Session = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    suffix = uuid.uuid4().hex[:10]
    person_a = f"rel-person-a-{suffix}"
    person_b = f"rel-person-b-{suffix}"
    caregiver_a = f"rel-caregiver-a-{suffix}"
    caregiver_b = f"rel-caregiver-b-{suffix}"
    event_a = f"rel-event-a-{suffix}"
    event_b = f"rel-event-b-{suffix}"
    foreign_event = f"rel-event-foreign-{suffix}"
    try:
        _load_source_schema.cache_clear()
        with Session() as db:
            db.add_all([
                Person(id=person_a, name="Relationship projection person A"),
                Person(id=person_b, name="Relationship projection person B"),
            ])
            db.flush()
            db.add_all([
                Caregiver(id=caregiver_a, name="Caregiver A", relationship="family", person_id=person_a),
                Caregiver(id=caregiver_b, name="Caregiver B", relationship="family", person_id=person_b),
            ])
            db.flush()
            db.add_all([
                CareEvent(id=event_a, person_id=person_a, event_type="mobility", title="Event A",
                          description="Same-person event A", created_by_caregiver_id=caregiver_a),
                CareEvent(id=event_b, person_id=person_a, event_type="mobility", title="Event B",
                          description="Same-person event B", created_by_caregiver_id=caregiver_a),
                CareEvent(id=foreign_event, person_id=person_b, event_type="mobility", title="Foreign event",
                          description="Belongs to another care record", created_by_caregiver_id=caregiver_b),
            ])
            db.flush()
            db.add_all([
                CareRecordRelationship(
                    id=f"rel-valid-{suffix}", person_id=person_a,
                    source_type="care_event", source_id=event_a,
                    relationship_type="related_to", relationship_version=1,
                    target_type="care_event", target_id=event_b,
                    provenance="Caregiver recorded a relationship for review.",
                    created_by_caregiver_id=caregiver_a,
                ),
                CareRecordRelationship(
                    id=f"rel-foreign-{suffix}", person_id=person_a,
                    source_type="care_event", source_id=event_a,
                    relationship_type="possible_contributor", relationship_version=1,
                    target_type="care_event", target_id=foreign_event,
                    provenance="Invalid cross-person endpoint.",
                    created_by_caregiver_id=caregiver_a,
                ),
            ])
            db.commit()

            context = build_lcr_context(
                db, person_a, limit_per_source=20,
                include_all_history=True, only_sources={"events", "relationships"},
            )
            relationship_source = context["sources"]["relationships"]
            assert relationship_source["status"] == "available"
            by_id = {row["id"]: row for row in relationship_source["items"]}
            assert by_id[f"rel-valid-{suffix}"]["source_endpoint_status"] == "verified_same_person"
            assert by_id[f"rel-valid-{suffix}"]["target_endpoint_status"] == "verified_same_person"
            assert by_id[f"rel-valid-{suffix}"]["source_endpoint"]["label"] == "Event A"
            assert by_id[f"rel-valid-{suffix}"]["target_endpoint"]["label"] == "Event B"
            assert by_id[f"rel-foreign-{suffix}"]["source_endpoint_status"] == "verified_same_person"
            assert by_id[f"rel-foreign-{suffix}"]["target_endpoint_status"] == "not_found_in_same_person"
    finally:
        _load_source_schema.cache_clear()
        engine.dispose()


def test_postgres_information_integrity_overview_and_history_are_session_scoped(create_cuaf_authorized_assertion):
    """Exercise the new integrity surfaces against real PostgreSQL and HTTP auth."""
    engine = create_engine(DATABASE_URL, pool_pre_ping=True)
    Session = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    suffix = uuid.uuid4().hex[:10]
    owner_id = f"integrity-owner-{suffix}"
    owner_caregiver_id = f"integrity-owner-caregiver-{suffix}"
    other_id = f"integrity-other-{suffix}"
    other_caregiver_id = f"integrity-other-caregiver-{suffix}"
    owner_token = f"integrity-owner-token-{suffix}"
    other_token = f"integrity-other-token-{suffix}"

    def override_get_db():
        db = Session()
        try:
            yield db
        finally:
            db.close()

    original_session_local = main_module.SessionLocal
    app.dependency_overrides[get_db] = override_get_db
    main_module.SessionLocal = Session
    try:
        with Session() as db:
            db.add_all([
                Person(id=owner_id, name="Integrity owner"),
                Person(id=other_id, name="Separate care recipient"),
            ])
            db.flush()
            db.add_all([
                Caregiver(
                    id=owner_caregiver_id, name="Owner caregiver",
                    relationship="family", person_id=owner_id,
                ),
                Caregiver(
                    id=other_caregiver_id, name="Other caregiver",
                    relationship="family", person_id=other_id,
                ),
            ])
            db.flush()
            db.add_all([
                _primary_access_grant(owner_id, owner_caregiver_id),
                _primary_access_grant(other_id, other_caregiver_id),
                AnonymousSession(
                    id=f"integrity-owner-session-{suffix}", person_id=owner_id,
                    caregiver_id=owner_caregiver_id,
                    token_hash=hashlib.sha256(owner_token.encode()).hexdigest(),
                    expires_at=datetime.now(timezone.utc) + timedelta(hours=2),
                ),
                AnonymousSession(
                    id=f"integrity-other-session-{suffix}", person_id=other_id,
                    caregiver_id=other_caregiver_id,
                    token_hash=hashlib.sha256(other_token.encode()).hexdigest(),
                    expires_at=datetime.now(timezone.utc) + timedelta(hours=2),
                ),
            ])
            db.flush()
            db.add(Evidence(
                id=f"int-fe-{suffix}", person_id=other_id,
                type="text", source_text="Private information from another care record.",
                uploaded_by_caregiver_id=other_caregiver_id,
            ))
            db.flush()
            create_cuaf_authorized_assertion(
                db,
                person_id=owner_id,
                caregiver_id=owner_caregiver_id,
                assertion_id=f"integrity-owner-claim-{suffix}",
                field="possible_change",
                asserted_value="possible change",
                source_label="Caregiver report",
                source_text="A caregiver reported a possible change.",
                evidence_ids=[f"int-fe-{suffix}"],
                assertion_status="reported",
                recorded_at=datetime(2026, 12, 1, 9, tzinfo=timezone.utc),
            )
            db.add(CareStateRevision(
                id=f"integrity-owner-revision-{suffix}", person_id=owner_id,
                target_type="care_assertions", target_id=f"integrity-owner-claim-{suffix}",
                revision_number=2, change_kind="updated",
                before_state='{"asserted_value":"earlier caregiver report"}',
                after_state='{"asserted_value":"corrected caregiver report"}',
                changed_by_caregiver_id=owner_caregiver_id,
                changed_at=datetime(2026, 12, 3, 9, tzinfo=timezone.utc),
            ))
            db.commit()

        with TestClient(app) as client:
            owner_headers = {"Authorization": f"Bearer {owner_token}"}
            overview = client.get(
                "/api/v1/care-continuity/information-integrity/overview",
                headers=owner_headers,
            )
            assert overview.status_code == 200, overview.text
            payload = overview.json()
            assert payload["person_id"] == owner_id
            assert payload["trust_score"] is None
            assert payload["assertions"]["missing_or_cross_person_evidence_references"] == 1
            assert payload["evidence_reference_integrity"]["unresolvable_references_by_source_family"]["assertions"] == 1
            assert f"int-fe-{suffix}" not in overview.text

            history = client.get(
                "/api/v1/care-continuity/information-integrity/history",
                params={"as_of": "2026-12-02T00:00:00Z"},
                headers=owner_headers,
            )
            assert history.status_code == 200, history.text
            history_payload = history.json()
            assert history_payload["person_id"] == owner_id
            assert history_payload["complete_historical_lcr_snapshot"] is False
            assert any(
                item["target_id"] == f"integrity-owner-claim-{suffix}"
                and item["state_at_as_of"]["asserted_value"] == "earlier caregiver report"
                for item in history_payload["reconstructed_targets"]
            )

            other_overview = client.get(
                "/api/v1/care-continuity/information-integrity/overview",
                headers={"Authorization": f"Bearer {other_token}"},
            )
            assert other_overview.status_code == 200, other_overview.text
            assert other_overview.json()["person_id"] == other_id
            assert owner_id not in other_overview.text
    finally:
        app.dependency_overrides.clear()
        main_module.SessionLocal = original_session_local
        engine.dispose()


def test_postgres_information_integrity_propagates_corrections_through_dependency_graph(create_cuaf_authorized_assertion):
    """Real PostgreSQL verifies transitive invalidation and alternative support semantics."""
    engine = create_engine(DATABASE_URL, pool_pre_ping=True)
    Session = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    suffix = uuid.uuid4().hex[:10]
    person_id = f"integrity-graph-person-{suffix}"
    caregiver_id = f"integrity-graph-caregiver-{suffix}"
    base = datetime(2026, 12, 1, 8, tzinfo=timezone.utc)
    try:
        with Session() as db:
            db.add(Person(id=person_id, name="Integrity dependency test person"))
            db.flush()
            db.add(Caregiver(
                id=caregiver_id, name="Integrity reviewer",
                relationship="family", person_id=person_id,
            ))
            db.flush()

            specs = [
                ("root", "original root report", base),
                ("middle", "derived intermediate conclusion", base + timedelta(hours=1)),
                ("downstream", "derived downstream conclusion", base + timedelta(hours=3)),
                ("support_a", "first support source", base),
                ("support_b", "independent current support", base + timedelta(hours=2)),
                ("supported", "conclusion with alternative support", base + timedelta(hours=3)),
                ("support_c", "second support source", base),
                ("unsupported", "conclusion whose all supports changed", base + timedelta(hours=3)),
            ]
            claims = {
                key: create_cuaf_authorized_assertion(
                    db,
                    person_id=person_id,
                    caregiver_id=caregiver_id,
                    assertion_id=f"integrity-{key}-{suffix}",
                    field=key,
                    asserted_value=value,
                    source_label="Caregiver report",
                    source_text=f"Synthetic source for {value}.",
                    assertion_status="accepted",
                    recorded_at=recorded_at,
                    prevalidated_scope=True,
                )
                for key, value, recorded_at in specs
            }
            db.flush()

            db.add_all([
                CareStateRevision(
                    id=f"integrity-rev-middle-{suffix}", person_id=person_id,
                    target_type="care_assertions", target_id=claims["middle"].id,
                    revision_number=2, change_kind="updated",
                    before_state='{"asserted_value":"old middle"}',
                    after_state='{"asserted_value":"reviewed middle"}',
                    changed_at=base + timedelta(hours=2),
                ),
                CareStateRevision(
                    id=f"integrity-rev-root-{suffix}", person_id=person_id,
                    target_type="care_assertions", target_id=claims["root"].id,
                    revision_number=2, change_kind="updated",
                    before_state='{"asserted_value":"original root"}',
                    after_state='{"asserted_value":"corrected root"}',
                    changed_at=base + timedelta(hours=4),
                ),
                CareStateRevision(
                    id=f"integrity-rev-support-a-{suffix}", person_id=person_id,
                    target_type="care_assertions", target_id=claims["support_a"].id,
                    revision_number=2, change_kind="updated",
                    before_state='{"asserted_value":"old support"}',
                    after_state='{"asserted_value":"corrected support"}',
                    changed_at=base + timedelta(hours=4),
                ),
                CareStateRevision(
                    id=f"integrity-rev-support-c-{suffix}", person_id=person_id,
                    target_type="care_assertions", target_id=claims["support_c"].id,
                    revision_number=2, change_kind="updated",
                    before_state='{"asserted_value":"old support"}',
                    after_state='{"asserted_value":"corrected support"}',
                    changed_at=base + timedelta(hours=4),
                ),
            ])
            db.flush()

            edges = [
                ("middle", "root", "derived_from"),
                ("downstream", "middle", "derived_from"),
                ("supported", "support_a", "supports"),
                ("supported", "support_b", "supports"),
                ("unsupported", "support_a", "supports"),
                ("unsupported", "support_c", "supports"),
            ]
            db.add_all([
                EvidenceClaimDependency(
                    id=f"integrity-edge-{dependent}-{upstream}-{suffix}",
                    person_id=person_id,
                    claim_id=claims[dependent].id,
                    depends_on_claim_id=claims[upstream].id,
                    dependency_type=relationship,
                    rationale="PostgreSQL transitive integrity regression.",
                    created_by_caregiver_id=caregiver_id,
                )
                for dependent, upstream, relationship in edges
            ])
            db.commit()

            result = build_information_integrity_overview(db, person_id)
            stale = set(result["dependencies"]["potentially_stale_dependent_claim_ids"])
            assert claims["middle"].id in stale
            assert claims["downstream"].id in stale
            assert claims["unsupported"].id in stale
            assert claims["supported"].id not in stale
            assert result["dependencies"]["dependent_claims_potentially_requiring_reassessment"] == 3
    finally:
        engine.dispose()


def test_postgres_information_integrity_surfaces_exact_duplicate_candidates_without_claiming_origin():
    """Identical text is a review signal, never automatic shared-origin proof."""
    engine = create_engine(DATABASE_URL, pool_pre_ping=True)
    Session = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    suffix = uuid.uuid4().hex[:10]
    person_id = f"int-dup-person-{suffix}"
    caregiver_id = str(uuid.uuid4())
    source_text = "Caregiver reports that the person seemed unusually tired after lunch."
    try:
        with Session() as db:
            db.add(Person(id=person_id, name="Duplicate candidate test person"))
            db.flush()
            db.add(Caregiver(
                id=caregiver_id, name="Uploader",
                relationship="family", person_id=person_id,
            ))
            db.flush()
            db.add_all([
                Evidence(
                    id=f"integrity-duplicate-a-{suffix}", person_id=person_id,
                    type="text", source_text=source_text,
                    uploaded_by_caregiver_id=caregiver_id,
                    reported_by_label="Caregiver A",
                ),
                Evidence(
                    id=f"integrity-duplicate-b-{suffix}", person_id=person_id,
                    type="text", source_text=source_text,
                    uploaded_by_caregiver_id=caregiver_id,
                    reported_by_label="Caregiver B",
                ),
            ])
            db.commit()

            result = build_information_integrity_overview(db, person_id)
            duplicate_summary = result["exact_content_duplicate_candidates"]
            assert duplicate_summary["candidate_groups"] == 1
            candidate = duplicate_summary["items"][0]
            assert set(candidate["evidence_ids"]) == {
                f"integrity-duplicate-a-{suffix}",
                f"integrity-duplicate-b-{suffix}",
            }
            assert candidate["common_origin_established"] is False
            assert candidate["independent_corroboration_established"] is False
            assert candidate["review_required"] is True
            assert any("Exact source-text duplicates" in warning for warning in result["warnings"])
    finally:
        engine.dispose()


def test_postgres_information_integrity_excludes_foreign_reviewer_from_source_independence(create_cuaf_authorized_assertion):
    """A relationship row cannot establish independence when its reviewer is foreign."""
    engine = create_engine(DATABASE_URL, pool_pre_ping=True)
    Session = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    suffix = uuid.uuid4().hex[:10]
    person_id = str(uuid.uuid4())
    caregiver_id = str(uuid.uuid4())
    foreign_person_id = str(uuid.uuid4())
    foreign_caregiver_id = str(uuid.uuid4())
    try:
        with Session() as db:
            db.add_all([
                Person(id=person_id, name="Relationship owner"),
                Person(id=foreign_person_id, name="Foreign reviewer owner"),
            ])
            db.flush()
            db.add_all([
                Caregiver(id=caregiver_id, name="Owner caregiver", relationship="family", person_id=person_id),
                Caregiver(id=foreign_caregiver_id, name="Foreign reviewer", relationship="family", person_id=foreign_person_id),
            ])
            db.flush()
            evidence_a = Evidence(
                id=f"int-rev-ea-{suffix}", person_id=person_id,
                type="text", source_text="First report.", uploaded_by_caregiver_id=caregiver_id,
            )
            evidence_b = Evidence(
                id=f"int-rev-eb-{suffix}", person_id=person_id,
                type="text", source_text="Second report.", uploaded_by_caregiver_id=caregiver_id,
            )
            db.add_all([evidence_a, evidence_b])
            db.flush()
            foreign_evidence = Evidence(
                id=f"int-rev-fe-{suffix}", person_id=foreign_person_id,
                type="text", source_text="Foreign care record source.",
                uploaded_by_caregiver_id=foreign_caregiver_id,
            )
            db.add(foreign_evidence)
            db.flush()
            claim = create_cuaf_authorized_assertion(
                db,
                person_id=person_id,
                caregiver_id=caregiver_id,
                assertion_id=f"integrity-review-claim-{suffix}",
                field="reported_change",
                asserted_value="possible change",
                source_label="Caregiver report",
                source_text="A caregiver reported a possible change.",
                assertion_status="reported",
                prevalidated_scope=True,
            )
            db.flush()
            db.add_all([
                EvidenceSourceRelationship(
                    id=f"integrity-review-link-{suffix}", person_id=person_id,
                    source_evidence_id=evidence_a.id, related_evidence_id=evidence_b.id,
                    relationship_type="corroborates",
                    source_independence_status="independent",
                    rationale="Deliberately invalid foreign reviewer fixture.",
                    reviewed_by_caregiver_id=foreign_caregiver_id,
                ),
                EvidenceClaimAssessment(
                    id=f"int-rev-ca-{suffix}",
                    person_id=person_id, claim_id=claim.id, claim_version=1,
                    status="supported", rationale="Deliberately invalid foreign lineage fixture.",
                    policy_version="test-v1",
                    evidence_links=[{"evidence_id": foreign_evidence.id, "relationship": "neutral"}],
                    reviewed_by_caregiver_id=foreign_caregiver_id,
                ),
            ])
            db.commit()

            result = build_information_integrity_overview(db, person_id)
            source_independence = result["source_independence"]
            assert source_independence["relationships_examined"] == 1
            assert source_independence["valid_same_person_relationships"] == 0
            assert source_independence["invalid_or_cross_person_relationships"] == 1
            assert source_independence["status_counts"] == {}
            assert result["claim_assessments"]["examined"] == 1
            assert result["claim_assessments"]["unresolvable_or_cross_person_claim_references"] == 0
            assert result["claim_assessments"]["unresolvable_or_cross_person_reviewer_references"] == 1
            assert result["evidence_reference_integrity"]["unresolvable_references_by_source_family"]["claim_assessments"] == 1
            assert result["trust_score"] is None
            assert any("reviewer outside this person's care record" in warning for warning in result["warnings"])
    finally:
        engine.dispose()


def test_postgres_information_integrity_rejects_foreign_evidence_inside_claim_assessment_links(create_cuaf_authorized_assertion):
    """A same-person review row cannot launder another person's evidence ID."""
    engine = create_engine(DATABASE_URL, pool_pre_ping=True)
    Session = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    suffix = uuid.uuid4().hex[:10]
    owner_id = str(uuid.uuid4())
    foreign_id = str(uuid.uuid4())
    owner_caregiver_id = str(uuid.uuid4())
    foreign_caregiver_id = str(uuid.uuid4())
    try:
        with Session() as db:
            db.add_all([
                Person(id=owner_id, name="Assessment owner"),
                Person(id=foreign_id, name="Foreign evidence owner"),
            ])
            db.flush()
            db.add_all([
                Caregiver(
                    id=owner_caregiver_id, name="Owner reviewer",
                    relationship="family", person_id=owner_id,
                ),
                Caregiver(
                    id=foreign_caregiver_id, name="Foreign uploader",
                    relationship="family", person_id=foreign_id,
                ),
            ])
            db.flush()
            db.add(Evidence(
                id=f"int-fe-{suffix}", person_id=foreign_id,
                type="text", source_text="Private evidence for another person.",
                uploaded_by_caregiver_id=foreign_caregiver_id,
            ))
            db.flush()
            claim = create_cuaf_authorized_assertion(
                db,
                person_id=owner_id,
                caregiver_id=owner_caregiver_id,
                assertion_id=f"integrity-owner-claim-{suffix}",
                field="reported_change",
                asserted_value="possible change",
                source_label="Caregiver report",
                source_text="A caregiver reported a possible change.",
                assertion_status="reported",
                prevalidated_scope=True,
            )
            db.flush()
            db.add(EvidenceClaimAssessment(
                id=f"int-ca-{suffix}", person_id=owner_id,
                claim_id=claim.id, claim_version=1, status="reviewed",
                rationale="Adversarial cross-person evidence-link fixture.",
                policy_version="test.v1",
                evidence_links=[{"evidence_id": f"int-fe-{suffix}", "role": "support"}],
                reviewed_by_caregiver_id=owner_caregiver_id,
            ))
            db.commit()

            result = build_information_integrity_overview(db, owner_id)
            references = result["evidence_reference_integrity"]
            assert references["unresolvable_references_by_source_family"]["claim_assessments"] == 1
            assert references["unresolvable_reference_total_across_families"] == 1
            assert result["claim_assessments"]["unresolvable_or_cross_person_claim_references"] == 0
            assert result["claim_assessments"]["unresolvable_or_cross_person_reviewer_references"] == 0
            assert f"int-fe-{suffix}" not in str(result)
    finally:
        engine.dispose()


def test_postgres_integrity_overview_marks_care_event_truncation_as_attention_required():
    """A bounded care-event inventory must never yield a clean-looking status."""
    engine = create_engine(DATABASE_URL, pool_pre_ping=True)
    Session = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    suffix = uuid.uuid4().hex[:10]
    person_id = str(uuid.uuid4())
    caregiver_id = str(uuid.uuid4())
    try:
        with Session() as db:
            db.add(Person(id=person_id, name="Truncation test person"))
            db.flush()
            db.add(Caregiver(
                id=caregiver_id, name="Reporter",
                relationship="family", person_id=person_id,
            ))
            db.flush()
            db.add_all([
                CareEvent(
                    id=f"integrity-event-a-{suffix}", person_id=person_id,
                    event_type="care_note", title="First event",
                    created_by_caregiver_id=caregiver_id,
                ),
                CareEvent(
                    id=f"integrity-event-b-{suffix}", person_id=person_id,
                    event_type="care_note", title="Second event",
                    created_by_caregiver_id=caregiver_id,
                ),
            ])
            db.commit()
            result = build_information_integrity_overview(db, person_id, limit=1)
            assert result["care_events"]["examined"] == 1
            assert result["coverage"]["truncated"] is True
            assert result["status"] == "attention_required"
            assert any(
                "reached the requested bound" in warning
                for warning in result["warnings"]
            )
    finally:
        engine.dispose()


def test_postgres_integrity_overview_marks_claim_assessment_truncation(create_cuaf_authorized_assertion):
    """Claim-assessment bounds participate in both coverage and attention status."""
    engine = create_engine(DATABASE_URL, pool_pre_ping=True)
    Session = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    suffix = uuid.uuid4().hex[:10]
    person_id = str(uuid.uuid4())
    caregiver_id = str(uuid.uuid4())
    try:
        with Session() as db:
            db.add(Person(id=person_id, name="Assessment bound test person"))
            db.flush()
            db.add(Caregiver(
                id=caregiver_id, name="Reviewer",
                relationship="family", person_id=person_id,
            ))
            db.flush()
            claim = create_cuaf_authorized_assertion(
                db,
                person_id=person_id,
                caregiver_id=caregiver_id,
                assertion_id=f"int-ab-{suffix}",
                field="reported_change",
                asserted_value="possible change",
                source_label="Caregiver report",
                source_text="A caregiver reported a possible change.",
                assertion_status="reported",
                prevalidated_scope=True,
            )
            db.flush()
            first = EvidenceClaimAssessment(
                id=f"int-ab-v1-{suffix}",
                person_id=person_id, claim_id=claim.id, claim_version=1,
                status="reviewed", rationale="Initial review.",
                policy_version="test.v1", evidence_links=[],
                reviewed_by_caregiver_id=caregiver_id,
            )
            db.add(first)
            db.flush()
            db.add(EvidenceClaimAssessment(
                id=f"int-ab-v2-{suffix}",
                person_id=person_id, claim_id=claim.id, claim_version=2,
                status="reviewed", rationale="Second review.",
                policy_version="test.v1", evidence_links=[],
                reviewed_by_caregiver_id=caregiver_id,
                supersedes_assessment_id=first.id,
            ))
            db.commit()

            result = build_information_integrity_overview(db, person_id, limit=1)
            assert result["claim_assessments"]["truncated"] is True
            assert result["coverage"]["truncated"] is True
            assert result["status"] == "attention_required"
            assert any(
                "reached the requested bound" in warning
                for warning in result["warnings"]
            )
    finally:
        engine.dispose()
