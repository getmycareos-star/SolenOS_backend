"""Real PostgreSQL integration coverage for Daily Care candidate review and LCR writes."""
import hashlib
import json
import os
import secrets
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

from app.api.capture_review import review_capture_candidate
from app.api import collaboration
import app.main as main_module
from app.api.daily_care_intelligence import _history_bundle
from app.core.database import get_db
from app.main import app
from app.models.care import CareEvent, Caregiver, Evidence, Person
from app.models.change import Change
from app.models.capture_analysis import CaptureAnalysis
from app.models.anonymous_session import AnonymousSession
from app.models.caregiver_access import CaregiverAccessGrant
from app.models.care_continuity import CareAssertion, EvidenceObservation
from app.models.uncertainty import Contradiction
from app.models.qwen_background_job import QwenBackgroundJob
from app.schemas.capture_review import CaptureCandidateReview
from app.services.lcr_context import build_lcr_context


def _postgres_url():
    value = os.environ.get("DATABASE_URL", "")
    if value.startswith("postgresql+psycopg://"):
        value = value.replace("postgresql+psycopg://", "postgresql+psycopg2://", 1)
    if not value.startswith(("postgresql://", "postgresql+psycopg2://")):
        pytest.skip("Daily Care review persistence integration requires PostgreSQL DATABASE_URL")
    return value


def _request(person_id, caregiver_id):
    return SimpleNamespace(state=SimpleNamespace(
        scoped_person_id=person_id,
        scoped_caregiver_id=caregiver_id,
    ))


def test_daily_care_structured_measurement_and_medicine_validation_postgres():
    """The authenticated API rejects ambiguous structured entries and preserves event time."""
    engine = create_engine(_postgres_url(), pool_pre_ping=True)
    suffix = uuid.uuid4().hex
    try:
        with TestClient(app) as client:
            created = client.post(
                "/api/v1/sessions/anonymous",
                json={"caregiver_name": f"Daily Care validation {suffix}"},
            )
            assert created.status_code == 201, created.text
            session = created.json()
            headers = {"Authorization": f"Bearer {session['access_token']}"}
            person_id = session["person"]["id"]
            caregiver_id = session["caregiver"]["id"]
            measured_at = "2026-11-11T09:30:00.000Z"

            invalid_pressure = client.post(
                "/api/v1/daily/log",
                headers=headers,
                json={
                    "person_id": person_id,
                    "caregiver_id": caregiver_id,
                    "capture_kind": "measurement",
                    "occurred_at": measured_at,
                    "vitals": [
                        {"vital_type": "bp_systolic", "value": 70, "unit": "mmHg", "measured_at": measured_at},
                        {"vital_type": "bp_diastolic", "value": 120, "unit": "mmHg", "measured_at": measured_at},
                    ],
                },
            )
            assert invalid_pressure.status_code == 422
            assert "top number should be higher" in invalid_pressure.text

            missing_unit = client.post(
                "/api/v1/daily/log",
                headers=headers,
                json={
                    "person_id": person_id,
                    "caregiver_id": caregiver_id,
                    "capture_kind": "measurement",
                    "occurred_at": measured_at,
                    "vitals": [{
                        "vital_type": "other",
                        "measurement_name": "Step count",
                        "value": 100,
                        "unit": "",
                        "measured_at": measured_at,
                    }],
                },
            )
            assert missing_unit.status_code == 422
            assert "unit" in missing_unit.text.lower()

            missing_schedule = client.post(
                "/api/v1/daily/log",
                headers=headers,
                json={
                    "person_id": person_id,
                    "caregiver_id": caregiver_id,
                    "capture_kind": "medicine",
                    "medications": [{
                        "medication_name": "Metformin",
                        "status": "scheduled",
                        "scheduled_for": None,
                    }],
                },
            )
            assert missing_schedule.status_code == 422
            assert "planned date and time" in missing_schedule.text.lower()

            valid_pressure = client.post(
                "/api/v1/daily/log",
                headers=headers,
                json={
                    "person_id": person_id,
                    "caregiver_id": caregiver_id,
                    "capture_kind": "measurement",
                    "occurred_at": measured_at,
                    "vitals": [
                        {"vital_type": "bp_systolic", "value": 120, "unit": "mmHg", "measured_at": measured_at},
                        {"vital_type": "bp_diastolic", "value": 80, "unit": "mmHg", "measured_at": measured_at},
                    ],
                },
            )
            assert valid_pressure.status_code == 200, valid_pressure.text
            assert valid_pressure.json()["structured_detail_count"] == 2

            medication_time = "2026-11-11T08:15:00.000Z"
            refused = client.post(
                "/api/v1/daily/log",
                headers=headers,
                json={
                    "person_id": person_id,
                    "caregiver_id": caregiver_id,
                    "capture_kind": "medicine",
                    "occurred_at": medication_time,
                    "medications": [{
                        "medication_name": "Metformin",
                        "status": "refused",
                        "dose": "500 mg",
                        "administered_at": None,
                        "note": "Care recipient declined the dose.",
                    }],
                },
            )
            assert refused.status_code == 200, refused.text
            assert refused.json()["structured_detail_count"] == 1

        with Session(engine) as db:
            pressure_event = db.query(CareEvent).filter_by(id=valid_pressure.json()["id"]).one()
            pressure_evidence = db.query(Evidence).filter_by(id=pressure_event.evidence_ids[0]).one()
            pressure_details = db.query(EvidenceObservation).filter_by(
                evidence_id=pressure_evidence.id,
                extraction_method="structured_daily_capture",
            ).all()
            assert {row.attribute for row in pressure_details} == {
                "blood_pressure_systolic", "blood_pressure_diastolic",
            }
            medication_event = db.query(CareEvent).filter_by(id=refused.json()["id"]).one()
            medication_evidence = db.query(Evidence).filter_by(id=medication_event.evidence_ids[0]).one()
            medication_detail = db.query(EvidenceObservation).filter_by(
                evidence_id=medication_evidence.id,
                attribute="medication",
                extraction_method="structured_daily_capture",
            ).one()
            assert medication_detail.value_text == "Metformin"
            assert "Status: refused" in medication_detail.context
            assert medication_detail.occurred_at.isoformat().startswith("2026-11-11T08:15:00")
            assert medication_detail.recorded_at.isoformat() != medication_detail.occurred_at.isoformat()
    finally:
        engine.dispose()


def test_legacy_daily_capture_queue_payload_is_normalized_and_idempotent_postgres():
    """Old offline queue fields preserve the original report without trusting client source labels."""
    engine = create_engine(_postgres_url(), pool_pre_ping=True)
    suffix = uuid.uuid4().hex
    legacy_note = "Caregiver noticed a new bruise on the left forearm after lunch."
    entry_note = "Caregiver reports the person slept poorly overnight."
    first_body = None
    entry_body = None
    person_id = None
    caregiver_id = None
    try:
        with TestClient(app) as client:
            created = client.post(
                "/api/v1/sessions/anonymous",
                json={"caregiver_name": f"Legacy Daily Care replay {suffix}"},
            )
            assert created.status_code == 201, created.text
            session = created.json()
            headers = {"Authorization": f"Bearer {session['access_token']}"}
            person_id = session["person"]["id"]
            caregiver_id = session["caregiver"]["id"]

            legacy_payload = {
                "person_id": person_id,
                "caregiver_id": caregiver_id,
                "observation": legacy_note,
                "reporter_kind": "self",
                "source": "untrusted-browser-source-label",
                "capture_idempotency_key": f"legacy-daily-log-{suffix}",
            }
            first = client.post("/api/v1/daily/log", headers=headers, json=legacy_payload)
            assert first.status_code == 200, first.text
            first_body = first.json()
            assert first_body["success"] is True
            assert len(first_body["evidence_ids"]) == 1

            replay = client.post("/api/v1/daily/log", headers=headers, json=legacy_payload)
            assert replay.status_code == 200, replay.text
            assert replay.json()["id"] == first_body["id"]
            assert replay.json()["evidence_ids"] == first_body["evidence_ids"]
            assert replay.json()["idempotent_replay"] is True

            conflicting = client.post(
                "/api/v1/daily/log",
                headers=headers,
                json={
                    **legacy_payload,
                    "notes": "A different note must not silently replace the queued observation.",
                    "capture_idempotency_key": f"legacy-conflict-{suffix}",
                },
            )
            assert conflicting.status_code == 422, conflicting.text

            legacy_entry = client.post(
                "/api/v1/daily-care/entries",
                headers=headers,
                json={
                    "person_id": person_id,
                    "caregiver_id": caregiver_id,
                    "observation": entry_note,
                    "source": "untrusted-browser-source-label",
                    "capture_idempotency_key": f"legacy-daily-entry-{suffix}",
                },
            )
            assert legacy_entry.status_code == 200, legacy_entry.text
            entry_body = legacy_entry.json()
            assert entry_body["success"] is True
            assert len(entry_body["evidence_ids"]) == 1

        with Session(engine) as db:
            event = db.query(CareEvent).filter_by(id=first_body["id"]).one()
            detail = json.loads(event.description)
            assert detail["notes"] == legacy_note
            assert "observation" not in detail
            assert "source" not in detail
            assert event.created_by_caregiver_id == caregiver_id

            evidence = db.query(Evidence).filter_by(id=first_body["evidence_ids"][0]).one()
            source_payload = json.loads(evidence.source_text)
            assert source_payload["original_capture"]["notes"] == legacy_note
            assert "source" not in source_payload["original_capture"]
            assert evidence.uploaded_by_caregiver_id == caregiver_id
            assert evidence.reported_by_caregiver_id == caregiver_id
            assert evidence.collected_by_caregiver_id == caregiver_id
            assert evidence.source_type == "caregiver_report"
            assert evidence.origin_channel == "structured_daily_capture"

            entry_event = db.query(CareEvent).filter_by(id=entry_body["id"]).one()
            entry_detail = json.loads(entry_event.description)
            assert entry_event.event_type == "daily_care_entry"
            assert entry_event.created_by_caregiver_id == caregiver_id
            assert entry_detail["notes"] == entry_note
            assert "observation" not in entry_detail
            assert "source" not in entry_detail
            entry_evidence = db.query(Evidence).filter_by(id=entry_body["evidence_ids"][0]).one()
            entry_source_payload = json.loads(entry_evidence.source_text)
            assert entry_source_payload["original_capture"]["notes"] == entry_note
            assert entry_evidence.uploaded_by_caregiver_id == caregiver_id
    finally:
        engine.dispose()


def test_daily_care_correction_acceptance_rejection_and_isolation_postgres(monkeypatch, create_cuaf_authorized_assertion):
    engine = create_engine(_postgres_url(), pool_pre_ping=True)
    suffix = uuid.uuid4().hex
    person_id = str(uuid.uuid4())
    caregiver_id = str(uuid.uuid4())
    other_person_id = str(uuid.uuid4())
    other_caregiver_id = str(uuid.uuid4())
    event_id = str(uuid.uuid4())
    evidence_id = str(uuid.uuid4())
    analysis_id = str(uuid.uuid4())
    original_text = "Caregiver reported that Mum woke twice overnight."
    original_observation = "Mum woke twice overnight."
    corrected_observation = "Mum woke three times overnight."
    now = datetime.now(UTC)

    try:
        with Session(engine) as db:
            db.add_all([
                Person(id=person_id, name="Daily Care PostgreSQL fixture"),
                Person(id=other_person_id, name="Other Daily Care PostgreSQL fixture"),
            ])
            db.flush()
            db.add_all([
                Caregiver(id=caregiver_id, name="Caregiver", relationship="family", person_id=person_id),
                Caregiver(id=other_caregiver_id, name="Other caregiver", relationship="family", person_id=other_person_id),
            ])
            db.flush()
            db.add_all([
                CaregiverAccessGrant(person_id=person_id, caregiver_id=caregiver_id, role="primary", access_scope="full_record", status="active", can_manage_members=True, granted_by_caregiver_id=caregiver_id),
                CaregiverAccessGrant(person_id=other_person_id, caregiver_id=other_caregiver_id, role="primary", access_scope="full_record", status="active", can_manage_members=True, granted_by_caregiver_id=other_caregiver_id),
            ])
            db.flush()
            evidence = Evidence(
                id=evidence_id, person_id=person_id, type="note", evidence_kind="caregiver_report",
                epistemic_status="caregiver_reported", source_text=json.dumps({"notes": original_text}),
                uploaded_by_caregiver_id=caregiver_id, reported_by_caregiver_id=caregiver_id,
                collected_by_caregiver_id=caregiver_id, reported_by_label="Caregiver",
                source_type="caregiver_report", occurred_at=now - timedelta(hours=2),
            )
            event = CareEvent(
                id=event_id, person_id=person_id, event_type="structured_daily_capture",
                status="recorded", occurred_at=now - timedelta(hours=2), title="Daily Care observation",
                description=json.dumps({"notes": original_text}), evidence_ids=[evidence_id],
                created_by_caregiver_id=caregiver_id, time_provenance="caregiver_reported",
            )
            # A prior caregiver-accepted observation establishes a real
            # longitudinal comparison. The newly accepted Daily Care
            # observation must be eligible for the same reconciliation pass.
            db.add_all([evidence, event])
            prior_assertion = create_cuaf_authorized_assertion(
                db,
                person_id=person_id,
                caregiver_id=caregiver_id,
                field="sleep",
                assertion_kind="time_bound_observation",
                asserted_value="sleep: Mum woke once overnight.",
                source_label="Earlier caregiver-reported observation",
                source_text="Mum woke once overnight.",
                evidence_ids=[],
                assertion_status="accepted",
                observed_at=now - timedelta(days=1),
            )
            analysis = CaptureAnalysis(
                id=analysis_id, person_id=person_id, caregiver_id=caregiver_id,
                source_event_id=event_id, source_evidence_id=evidence_id,
                source_text=json.dumps({"notes": original_text}), extraction_status="available",
                candidates={"observations": [
                    {"subject": "sleep", "observation": original_observation,
                     "source_quote": original_text, "review_status": "pending_review"},
                    {"subject": "mood", "observation": "Unconfirmed generated suggestion",
                     "source_quote": original_text, "review_status": "pending_review"},
                ]},
                review_history=[],
            )
            db.add(analysis)
            db.commit()

            stale_snapshot_rejected = False
            try:
                review_capture_candidate(
                    analysis_id,
                    CaptureCandidateReview(
                        candidate_index=0,
                        decision="correct", understanding_confirmed=True,
                        expected_source_quote="A stale Daily Care quotation.",
                        expected_subject="sleep",
                        expected_observation=original_observation,
                        corrected_observation=corrected_observation,
                    ),
                    _request(person_id, caregiver_id),
                    db,
                )
            except HTTPException as exc:
                stale_snapshot_rejected = exc.status_code == 409
            assert stale_snapshot_rejected, "a stale Daily Care review snapshot must be rejected"

            changed_observation_snapshot_rejected = False
            try:
                review_capture_candidate(
                    analysis_id,
                    CaptureCandidateReview(
                        candidate_index=0,
                        decision="correct", understanding_confirmed=True,
                        expected_source_quote=original_text,
                        expected_subject="sleep",
                        expected_observation="An older interpretation of the same source quote.",
                        corrected_observation=corrected_observation,
                    ),
                    _request(person_id, caregiver_id),
                    db,
                )
            except HTTPException as exc:
                changed_observation_snapshot_rejected = exc.status_code == 409
            assert changed_observation_snapshot_rejected, (
                "a review must reject a changed observation even when its source quote and subject are unchanged"
            )

            corrected = review_capture_candidate(
                analysis_id,
                CaptureCandidateReview(
                    candidate_index=0, decision="correct", understanding_confirmed=True,
                    expected_source_quote=original_text, expected_subject="sleep",
                    expected_observation=original_observation,
                    corrected_observation=corrected_observation,
                ),
                _request(person_id, caregiver_id),
                db,
            )
            assert corrected["written_to_lcr"] is False
            assert corrected["candidate"]["review_status"] == "corrected_pending_approval"
            assert corrected["candidate"]["observation"] == original_observation
            assert corrected["candidate"]["corrected_observation"] == corrected_observation
            # The pre-existing caregiver assertion is historical source
            # material for the longitudinal comparison. Correcting an unreviewed
            # extraction candidate must not delete or rewrite that assertion.
            assert db.query(CareAssertion).filter_by(person_id=person_id).count() == 1
            assert db.query(CareAssertion).filter_by(id=prior_assertion.id).one()

            stale_pre_correction_accept_rejected = False
            try:
                review_capture_candidate(
                    analysis_id,
                    CaptureCandidateReview(
                        candidate_index=0, decision="accept",
                        expected_source_quote=original_text, expected_subject="sleep",
                        expected_observation=original_observation,
                    ),
                    _request(person_id, caregiver_id),
                    db,
                )
            except HTTPException as exc:
                stale_pre_correction_accept_rejected = exc.status_code == 409
            assert stale_pre_correction_accept_rejected, (
                "approval from the pre-correction screen must not accept the corrected Daily Care candidate"
            )

            accepted = review_capture_candidate(
                analysis_id,
                CaptureCandidateReview(candidate_index=0, decision="accept", understanding_confirmed=True, expected_source_quote=original_text, expected_subject="sleep", expected_observation=original_observation, expected_corrected_observation=corrected_observation),
                _request(person_id, caregiver_id),
                db,
            )
            assert accepted["written_to_lcr"] is True
            assert accepted["change_intelligence_status"] == "available"
            execution_result = accepted["care_continuity_execution"]
            assert execution_result["lifecycle_status"] == "committed"
            assert execution_result["stages"]["reconciliation"] == "committed"
            # Even though the second extracted candidate is still awaiting
            # review, this explicitly accepted assertion must be reconciled.
            transition = db.query(Change).filter(
                Change.person_id == person_id,
                Change.subject_type == "assertion:person.sleep",
                Change.is_active.is_(True),
            ).one()
            assert transition.change_type.value == "transition"
            assert transition.current_state == "sleep: Mum woke three times overnight."
            assertion_id = accepted["assertion_id"]
            assertion = db.query(CareAssertion).filter_by(id=assertion_id).one()
            assert assertion.person_id == person_id
            assert assertion.source_event_id == event_id
            assert assertion.evidence_ids == [evidence_id]
            assert assertion.created_by_caregiver_id == caregiver_id
            assert assertion.updated_by_caregiver_id == caregiver_id
            assert assertion.assertion_status == "caregiver_reviewed"
            assert assertion.asserted_value == f"sleep: {corrected_observation}"
            assert original_text in assertion.source_text

            repeated = False
            try:
                review_capture_candidate(
                    analysis_id,
                    CaptureCandidateReview(candidate_index=0, decision="accept", understanding_confirmed=True, expected_source_quote=original_text, expected_subject="sleep", expected_observation=original_observation, expected_corrected_observation=corrected_observation),
                    _request(person_id, caregiver_id),
                    db,
                )
            except HTTPException as exc:
                repeated = exc.status_code == 409
            assert repeated, "repeated acceptance must be rejected without creating a duplicate"

            rejected = review_capture_candidate(
                analysis_id,
                CaptureCandidateReview(candidate_index=1, decision="reject", expected_source_quote=original_text, expected_subject="mood", expected_observation="Unconfirmed generated suggestion"),
                _request(person_id, caregiver_id),
                db,
            )
            assert rejected["written_to_lcr"] is False
            assert rejected["assertion_id"] is None
            assert rejected["candidate"]["review_status"] == "rejected_by_caregiver"

            rejected_retry = False
            try:
                review_capture_candidate(
                    analysis_id,
                    CaptureCandidateReview(candidate_index=1, decision="accept", understanding_confirmed=True, expected_source_quote=original_text, expected_subject="mood", expected_observation="Unconfirmed generated suggestion"),
                    _request(person_id, caregiver_id),
                    db,
                )
            except HTTPException as exc:
                rejected_retry = exc.status_code == 409
            assert rejected_retry, "rejected candidate must remain final after retry"

            persisted = db.query(CaptureAnalysis).filter_by(id=analysis_id).one()
            saved_candidate = persisted.candidates["observations"][0]
            assert saved_candidate["observation"] == original_observation
            assert saved_candidate["corrected_observation"] == corrected_observation
            assert persisted.candidates["observations"][1]["review_status"] == "rejected_by_caregiver"
            assert len(persisted.review_history) == 3
            assert persisted.review_history[0]["original_candidate"]["observation"] == original_observation
            assert all(entry["reviewed_by_caregiver_id"] == caregiver_id for entry in persisted.review_history)
            saved_event = db.query(CareEvent).filter_by(id=event_id).one()
            assert saved_event.description == json.dumps({"notes": original_text})
            saved_evidence = db.query(Evidence).filter_by(id=evidence_id).one()
            assert saved_evidence.source_text == json.dumps({"notes": original_text})

            projection = build_lcr_context(db, person_id, caregiver_id=caregiver_id, limit_per_source=50)
            assertion_items = projection["sources"]["assertions"]["items"]
            assert sum(item["id"] == assertion_id for item in assertion_items) == 1
            assert not any(item.get("asserted_value") == "Unconfirmed generated suggestion" for item in assertion_items)
            # The accepted correction creates a new assertion while the
            # earlier caregiver assertion remains in append-only history.
            assert db.query(CareAssertion).filter_by(person_id=person_id).count() == 2
            assert db.query(CareAssertion).filter_by(id=prior_assertion.id).one()

            # Retrieve through the authenticated HTTP projection using a newly
            # issued bearer session, not the session that performed the review.
            fresh_token = secrets.token_urlsafe(32)
            foreign_token = secrets.token_urlsafe(32)
            db.add_all([
                AnonymousSession(
                    id=f"daily-session-{suffix}", person_id=person_id, caregiver_id=caregiver_id,
                    token_hash=hashlib.sha256(fresh_token.encode()).hexdigest(),
                    expires_at=now + timedelta(days=1),
                ),
                AnonymousSession(
                    id=f"daily-foreign-session-{suffix}", person_id=other_person_id,
                    caregiver_id=other_caregiver_id,
                    token_hash=hashlib.sha256(foreign_token.encode()).hexdigest(),
                    expires_at=now + timedelta(days=1),
                ),
            ])
            db.commit()
            SessionFactory = sessionmaker(autocommit=False, autoflush=False, bind=engine)
            monkeypatch.setattr(main_module, "SessionLocal", SessionFactory)
            model_calls = []
            monkeypatch.setattr(collaboration, "_ollama_url", lambda: ("http://ollama.test", "qwen-test"))
            monkeypatch.setattr(collaboration, "_ollama_chat", lambda *args, **kwargs: model_calls.append(args))

            def override_db():
                request_db = SessionFactory()
                try:
                    yield request_db
                finally:
                    request_db.close()
            app.dependency_overrides[get_db] = override_db
            try:
                with TestClient(app) as client:
                    fresh_lcr = client.get(
                        "/api/v1/care-continuity/current-care?limit_per_source=50",
                        headers={"Authorization": f"Bearer {fresh_token}"},
                    )
                    assert fresh_lcr.status_code == 200, fresh_lcr.text
                    assert sum(item.get("id") == assertion_id for item in fresh_lcr.json().get("items", [])) == 1

                    assistant_readback = client.post(
                        "/api/v1/conversation/message",
                        headers={"Authorization": f"Bearer {fresh_token}"},
                        json={
                            "person_id": person_id,
                            "text": "What have I told you about sleep?",
                            "client_turn_id": str(uuid.uuid4()),
                        },
                    )
                    assert assistant_readback.status_code == 200, assistant_readback.text
                    assistant_body = assistant_readback.json()
                    assert corrected_observation in assistant_body["reply"]
                    assert assistant_body["written_to_lcr"] is False
                    assert assistant_body["ai_generated"] is False
                    assert assistant_body["response_mode"] == "source_quoted_care_history"
                    assert model_calls == []

                    foreign_lcr = client.get(
                        "/api/v1/care-continuity/current-care?limit_per_source=50",
                        headers={"Authorization": f"Bearer {foreign_token}"},
                    )
                    assert foreign_lcr.status_code == 200, foreign_lcr.text
                    assert not any(item.get("id") == assertion_id for item in foreign_lcr.json().get("items", []))
            finally:
                app.dependency_overrides.pop(get_db, None)

            denied = False
            # A real second HTTP request receives a fresh SQLAlchemy session.
            # Reusing the first request's DB session must remain scope-bound.
            with SessionFactory() as foreign_db:
                try:
                    review_capture_candidate(
                        analysis_id,
                        CaptureCandidateReview(candidate_index=0, decision="accept", understanding_confirmed=True, expected_source_quote=original_text, expected_subject="sleep", expected_observation=original_observation, expected_corrected_observation=corrected_observation),
                        _request(other_person_id, other_caregiver_id),
                        foreign_db,
                    )
                except HTTPException as exc:
                    denied = exc.status_code == 404
                assert foreign_db.query(CareAssertion).filter_by(person_id=other_person_id).count() == 0
            assert denied, "another care recipient must not read or review this analysis"
    finally:
        engine.dispose()


def test_completed_daily_capture_job_without_analysis_is_not_reported_as_queued_postgres():
    """A completed worker with no saved analysis must remain visibly incomplete."""
    engine = create_engine(_postgres_url(), pool_pre_ping=True)
    suffix = uuid.uuid4().hex
    person_id = str(uuid.uuid4())
    caregiver_id = str(uuid.uuid4())
    event_id = str(uuid.uuid4())
    job_id = str(uuid.uuid4())
    now = datetime.now(UTC)

    try:
        with Session(engine) as db:
            db.add(Person(id=person_id, name="Daily Care missing analysis fixture"))
            db.flush()
            db.add(Caregiver(
                id=caregiver_id,
                name="Daily Care caregiver",
                relationship="family",
                person_id=person_id,
            ))
            db.flush()
            db.add(CaregiverAccessGrant(
                person_id=person_id,
                caregiver_id=caregiver_id,
                role="primary",
                access_scope="full_record",
                status="active",
                can_manage_members=True,
                granted_by_caregiver_id=caregiver_id,
            ))
            db.add(CareEvent(
                id=event_id,
                person_id=person_id,
                event_type="daily_care_entry",
                status="recorded",
                occurred_at=now,
                title="Daily care entry",
                description=json.dumps({
                    "capture_idempotency_key": "missing-analysis-case",
                    "general_notes": "Caregiver report remains saved.",
                }),
                evidence_ids=[],
                created_by_caregiver_id=caregiver_id,
                time_provenance="server_recorded_at",
            ))
            db.add(QwenBackgroundJob(
                id=job_id,
                person_id=person_id,
                caregiver_id=caregiver_id,
                status="completed",
                task_text="Extract the saved Daily Care report",
                context_text="",
                evidence_ids_json="[]",
                workflow="daily_capture_extraction",
                source_event_ids_json=json.dumps([event_id]),
                source_evidence_ids_json="[]",
                completed_at=now,
            ))
            db.commit()

            history = _history_bundle(db, person_id, caregiver_id)
            record = next(
                item for item in history["records"]
                if item.get("source_type") == "care_event" and item.get("source_id") == event_id
            )
            processing = record["capture_processing"]
            assert processing["job_status"] == "completed"
            assert processing["extraction_status"] == "unavailable"
            assert processing["review_required"] is False
            assert "could not be organized" in processing["message"]
    finally:
        engine.dispose()



def test_daily_care_qwen_proposal_acceptance_deduplicates_across_analyses_postgres():
    """The same source-backed Qwen proposal must not create duplicate LCR assertions."""
    engine = create_engine(_postgres_url(), pool_pre_ping=True)
    suffix = uuid.uuid4().hex
    person_id = str(uuid.uuid4())
    caregiver_id = str(uuid.uuid4())
    event_id = str(uuid.uuid4())
    evidence_id = str(uuid.uuid4())
    second_event_id = str(uuid.uuid4())
    second_evidence_id = str(uuid.uuid4())
    analysis_ids = [f"daily-proposal-dedupe-analysis-{suffix}-{index}" for index in range(3)]
    token = secrets.token_urlsafe(32)
    now = datetime.now(UTC)
    source_ids = [event_id, evidence_id]
    second_source_ids = [second_event_id, second_evidence_id]
    proposed_value = "Mum woke twice overnight."
    conflicting_value = "Mum slept through the night."

    try:
        with Session(engine) as db:
            db.add(Person(id=person_id, name="Daily Care proposal dedupe fixture"))
            db.flush()
            db.add(Caregiver(
                id=caregiver_id,
                name="Daily Care caregiver",
                relationship="family",
                person_id=person_id,
            ))
            db.flush()
            db.add(CaregiverAccessGrant(
                person_id=person_id,
                caregiver_id=caregiver_id,
                role="primary",
                access_scope="full_record",
                status="active",
                can_manage_members=True,
                granted_by_caregiver_id=caregiver_id,
            ))
            db.flush()
            db.add(Evidence(
                id=evidence_id,
                person_id=person_id,
                type="note",
                evidence_kind="caregiver_report",
                epistemic_status="caregiver_reported",
                source_text="Caregiver reported that Mum woke twice overnight.",
                uploaded_by_caregiver_id=caregiver_id,
                reported_by_caregiver_id=caregiver_id,
                collected_by_caregiver_id=caregiver_id,
                reported_by_label="Caregiver",
                source_type="caregiver_report",
                occurred_at=now - timedelta(hours=2),
            ))
            db.add_all([
                CareEvent(
                    id=event_id,
                    person_id=person_id,
                    event_type="structured_daily_capture",
                    status="recorded",
                    occurred_at=now - timedelta(hours=2),
                    title="Daily Care sleep observation",
                    description="Caregiver reported that Mum woke twice overnight.",
                    evidence_ids=[evidence_id],
                    created_by_caregiver_id=caregiver_id,
                    time_provenance="caregiver_reported",
                ),
                Evidence(
                    id=second_evidence_id,
                    person_id=person_id,
                    type="note",
                    evidence_kind="caregiver_report",
                    epistemic_status="caregiver_reported",
                    source_text="Caregiver reported that Mum woke twice overnight again.",
                    uploaded_by_caregiver_id=caregiver_id,
                    reported_by_caregiver_id=caregiver_id,
                    collected_by_caregiver_id=caregiver_id,
                    reported_by_label="Caregiver",
                    source_type="caregiver_report",
                    occurred_at=now - timedelta(hours=1),
                ),
                CareEvent(
                    id=second_event_id,
                    person_id=person_id,
                    event_type="structured_daily_capture",
                    status="recorded",
                    occurred_at=now - timedelta(hours=1),
                    title="Second Daily Care sleep observation",
                    description="Caregiver reported that Mum woke twice overnight again.",
                    evidence_ids=[second_evidence_id],
                    created_by_caregiver_id=caregiver_id,
                    time_provenance="caregiver_reported",
                ),
            ])
            for index, analysis_id in enumerate(analysis_ids):
                proposal_source_ids = source_ids if index < 2 else second_source_ids
                proposal_event_id = event_id if index < 2 else second_event_id
                proposal_evidence_id = evidence_id if index < 2 else second_evidence_id
                proposal_source_text = (
                    "Caregiver reported that Mum woke twice overnight."
                    if index < 2 else
                    "Caregiver reported that Mum woke twice overnight again."
                )
                db.add(CaptureAnalysis(
                    id=analysis_id,
                    person_id=person_id,
                    caregiver_id=caregiver_id,
                    source_event_id=proposal_event_id,
                    source_evidence_id=proposal_evidence_id,
                    source_text=proposal_source_text,
                    extraction_status="available",
                    candidates={
                        "kind": "daily_care_qwen_lcr_proposals",
                        "proposals": [{
                            "title": "Sleep observation",
                            "field": "sleep",
                            "proposed_value": conflicting_value if index == 2 else proposed_value,
                            "source_ids": proposal_source_ids,
                            "uncertainty": "Caregiver report; not independently verified.",
                            "reason": "Preserve the reported sleep observation in the longitudinal record.",
                            "review_status": "pending_review",
                        }],
                    },
                    review_history=[],
                ))
            db.add(AnonymousSession(
                id=str(uuid.uuid4()),
                person_id=person_id,
                caregiver_id=caregiver_id,
                token_hash=hashlib.sha256(token.encode()).hexdigest(),
                expires_at=now + timedelta(days=1),
            ))
            db.commit()

        SessionFactory = sessionmaker(autocommit=False, autoflush=False, bind=engine)

        def override_db():
            request_db = SessionFactory()
            try:
                yield request_db
            finally:
                request_db.close()

        app.dependency_overrides[get_db] = override_db
        with TestClient(app) as client:
            headers = {"Authorization": f"Bearer {token}"}
            first = client.post(
                f"/api/v1/daily-care/intelligence/proposals/{analysis_ids[0]}/0/review",
                headers=headers,
                json={"decision": "accept"},
            )
            assert first.status_code == 200, first.text
            first_body = first.json()
            assert first_body["written_to_lcr"] is True
            assert first_body["reused_existing_assertion"] is False
            assertion_id = first_body["assertion_id"]
            first_replay = client.post(
                f"/api/v1/daily-care/intelligence/proposals/{analysis_ids[0]}/0/review",
                headers=headers,
                json={"decision": "accept"},
            )
            assert first_replay.status_code == 200, first_replay.text
            assert first_replay.json()["idempotent_replay"] is True
            assert first_replay.json()["assertion_id"] == assertion_id

            second = client.post(
                f"/api/v1/daily-care/intelligence/proposals/{analysis_ids[1]}/0/review",
                headers=headers,
                json={"decision": "accept"},
            )
            assert second.status_code == 200, second.text
            second_body = second.json()
            assert second_body["written_to_lcr"] is True
            assert second_body["reused_existing_assertion"] is True
            assert "No duplicate entry was created" in second_body["message"]
            assert second_body["assertion_id"] == assertion_id

            third = client.post(
                f"/api/v1/daily-care/intelligence/proposals/{analysis_ids[2]}/0/review",
                headers=headers,
                json={"decision": "accept"},
            )
            assert third.status_code == 200, third.text
            third_body = third.json()
            assert third_body["written_to_lcr"] is True
            assert third_body["reused_existing_assertion"] is False
            second_assertion_id = third_body["assertion_id"]
            assert second_assertion_id != assertion_id

            current_care = client.get(
                "/api/v1/care-continuity/current-care?limit_per_source=50",
                headers=headers,
            )
            assert current_care.status_code == 200, current_care.text
            current_ids = {item.get("id") for item in current_care.json().get("items", [])}
            assert assertion_id in current_ids
            assert second_assertion_id in current_ids

        with Session(engine) as db:
            assertions = db.query(CareAssertion).filter(
                CareAssertion.person_id == person_id,
                CareAssertion.assertion_kind == "caregiver_reviewed_daily_care",
            ).all()
            assert len(assertions) == 2
            assertions_by_source = {row.source_event_id: row for row in assertions}
            assert assertions_by_source[event_id].id == assertion_id
            assert assertions_by_source[event_id].evidence_ids == [evidence_id]
            assert assertions_by_source[second_event_id].id == second_assertion_id
            assert assertions_by_source[second_event_id].evidence_ids == [second_evidence_id]
            assert assertions_by_source[event_id].asserted_value == proposed_value
            assert assertions_by_source[second_event_id].asserted_value == conflicting_value
            contradiction = db.query(Contradiction).filter(
                Contradiction.person_id == person_id,
                Contradiction.subject_type == "person",
                Contradiction.subject_id == person_id,
                Contradiction.field == "sleep",
            ).one()
            assert contradiction.resolution_status == "unresolved"
            assert set(contradiction.source_assertion_ids) == {assertion_id, second_assertion_id}
            assert set(contradiction.evidence_ids) == {evidence_id, second_evidence_id}
            saved_analyses = db.query(CaptureAnalysis).filter(
                CaptureAnalysis.id.in_(analysis_ids)
            ).all()
            assert len(saved_analyses) == 3
            analyses_by_id = {row.id: row for row in saved_analyses}
            assert analyses_by_id[analysis_ids[0]].candidates["proposals"][0]["accepted_assertion_id"] == assertion_id
            assert analyses_by_id[analysis_ids[1]].candidates["proposals"][0]["accepted_assertion_id"] == assertion_id
            assert analyses_by_id[analysis_ids[2]].candidates["proposals"][0]["accepted_assertion_id"] == second_assertion_id
            assert analyses_by_id[analysis_ids[1]].review_history[-1]["reused_existing_assertion"] is True
            assert analyses_by_id[analysis_ids[2]].review_history[-1]["reused_existing_assertion"] is False
    finally:
        app.dependency_overrides.pop(get_db, None)
        engine.dispose()


def test_daily_capture_delta_does_not_promote_server_recorded_time_to_event_time(monkeypatch):
    """A server timestamp records when a note arrived, not when care occurred."""
    from app.models.care_continuity import CareDeltaRun
    from app.services import qwen_background_worker as worker

    engine = create_engine(_postgres_url(), pool_pre_ping=True)
    Session = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    monkeypatch.setattr(worker, "SessionLocal", Session)
    suffix = uuid.uuid4().hex
    person_id = str(uuid.uuid4())
    caregiver_id = str(uuid.uuid4())
    evidence_id = str(uuid.uuid4())
    event_id = str(uuid.uuid4())
    recorded_at = datetime.now(UTC)
    server_assigned_occurred_at = recorded_at

    try:
        with Session() as db:
            db.add(Person(id=person_id, name="Daily Care time provenance test"))
            db.flush()
            db.add(Caregiver(
                id=caregiver_id,
                name="Family caregiver",
                relationship="family",
                person_id=person_id,
            ))
            db.flush()
            # The asynchronous Delta Engine must prove a live membership and
            # the exact operation permission before deriving care-state data.
            db.add(CaregiverAccessGrant(
                person_id=person_id,
                caregiver_id=caregiver_id,
                role="family",
                access_scope="full_record",
                status="active",
                permissions=["add_evidence"],
            ))
            db.flush()
            db.add(Evidence(
                id=evidence_id,
                person_id=person_id,
                type="note",
                source_text="Caregiver reported that Mum slept poorly overnight.",
                uploaded_by_caregiver_id=caregiver_id,
                evidence_status="active",
            ))
            db.add(CareEvent(
                id=event_id,
                person_id=person_id,
                event_type="daily_observation",
                status="recorded",
                occurred_at=server_assigned_occurred_at,
                recorded_at=recorded_at,
                time_provenance="server_recorded_at",
                title="Daily Care observation",
                description="Caregiver reported that Mum slept poorly overnight.",
                evidence_ids=[evidence_id],
                created_by_caregiver_id=caregiver_id,
            ))
            db.commit()

        # Verify the exact persisted grant before invoking the background worker.
        # This separates a bad fixture/migration from a worker authorization bug.
        from app.services.scal_authorization import evaluate_caregiver_grant
        with Session() as db:
            persisted_grant = db.query(CaregiverAccessGrant).filter(
                CaregiverAccessGrant.person_id == person_id,
                CaregiverAccessGrant.caregiver_id == caregiver_id,
            ).one()
            policy = evaluate_caregiver_grant(persisted_grant, "add_evidence")
            assert policy.allowed, {
                "reason_code": policy.reason_code,
                "status": persisted_grant.status,
                "access_scope": persisted_grant.access_scope,
                "permissions": persisted_grant.permissions,
            }

        result = worker._reconcile_daily_capture_delta(
            person_id=person_id,
            caregiver_id=caregiver_id,
            source_event_id=event_id,
            source_evidence_id=evidence_id,
        )
        assert result["status"] == "completed", result

        with Session() as db:
            saved_run = db.query(CareDeltaRun).filter(CareDeltaRun.id == result["run_id"]).one()
            saved = json.loads(saved_run.delta_json)
        assert saved["provenance"]["event_time_basis"] == "not_established"
        assert saved["provenance"]["event_date"] is None
    finally:
        engine.dispose()
