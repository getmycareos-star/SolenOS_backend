"""Authenticated PostgreSQL appointment workspace write benchmark.

All records are synthetic and created only in the disposable CI PostgreSQL database.
"""
import json
import os
import time
import uuid

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.core.database import get_db
from app.main import app
from app.models.time_location import Appointment, AppointmentRevision
from app.models.care_continuity import CareRecordRelationship
import app.main as main_module

DATABASE_URL = os.environ.get("DATABASE_URL", "")
pytestmark = pytest.mark.skipif(
    not DATABASE_URL.startswith(("postgresql://", "postgresql+psycopg2://", "postgresql+psycopg://")),
    reason="requires the disposable PostgreSQL integration database",
)


def _percentiles(samples: list[float]) -> dict[str, float]:
    ordered = sorted(samples)

    def at(p: float) -> float:
        position = (len(ordered) - 1) * p
        lower = int(position)
        upper = min(lower + 1, len(ordered) - 1)
        fraction = position - lower
        return round(ordered[lower] + (ordered[upper] - ordered[lower]) * fraction, 3)

    return {"p50": at(0.50), "p95": at(0.95), "p99": at(0.99)}


def test_postgres_appointment_workspace_create_update_retry_and_isolation(monkeypatch):
    database_url = DATABASE_URL.replace("postgresql+psycopg://", "postgresql+psycopg2://", 1)
    engine = create_engine(database_url, pool_pre_ping=True)
    test_session_local = sessionmaker(autocommit=False, autoflush=False, bind=engine)

    def override_db():
        db = test_session_local()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = override_db
    monkeypatch.setattr(main_module, "SessionLocal", test_session_local)
    suffix = uuid.uuid4().hex
    sample_count = 20
    create_ms: list[float] = []
    update_ms: list[float] = []
    record_ids: list[str] = []
    linked_appointment_id: str | None = None

    try:
        with TestClient(app) as client:
            owner = client.post("/api/v1/sessions/anonymous", json={"caregiver_name": "Synthetic appointment benchmark owner"})
            other = client.post("/api/v1/sessions/anonymous", json={"caregiver_name": "Synthetic appointment benchmark other"})
            assert owner.status_code == 201, owner.text
            assert other.status_code == 201, other.text
            headers = {"Authorization": "Bearer " + owner.json()["access_token"]}
            other_headers = {"Authorization": "Bearer " + other.json()["access_token"]}

            for index in range(sample_count):
                appointment_id = None
                if index == 0:
                    appointment_id = str(uuid.uuid4())
                    linked_appointment_id = appointment_id
                    setup_db = test_session_local()
                    try:
                        setup_db.add(Appointment(
                            id=appointment_id,
                            person_id=owner.json()["person"]["id"],
                            title="Synthetic dependency-linked appointment",
                            created_by_caregiver_id=owner.json()["caregiver"]["id"],
                        ))
                        setup_db.commit()
                    finally:
                        setup_db.close()
                payload = {
                    "status": "preparation",
                    **({"appointment_id": appointment_id} if appointment_id else {}),
                    "payload": {
                        "visitPurpose": "Synthetic follow-up visit",
                        "caregiverReport": f"Synthetic caregiver report {index}",
                        "unanswered": ["What follow-up is required?"],
                    },
                    "change_reason": "Synthetic benchmark initial save",
                    "idempotency_key": f"appt-create-{suffix}-{index}",
                }
                started = time.perf_counter()
                created = client.post("/api/v1/appointment-workspaces", headers=headers, json=payload)
                create_ms.append((time.perf_counter() - started) * 1000)
                assert created.status_code == 201, created.text
                record_id = created.json()["id"]
                record_ids.append(record_id)
                assert created.json()["version_number"] == 1
                if appointment_id:
                    verify_links_db = test_session_local()
                    try:
                        linked = verify_links_db.query(CareRecordRelationship).filter_by(
                            person_id=owner.json()["person"]["id"],
                            source_type="appointment_workspace_record",
                            source_id=record_id,
                            relationship_type="depends_on",
                            target_type="appointment",
                            target_id=appointment_id,
                        ).count()
                        assert linked == 1, "appointment workspace must persist its appointment dependency edge"
                    finally:
                        verify_links_db.close()

                revision_payload = {
                    "expected_version": 1,
                    "status": "follow_up_pending",
                    "payload": {
                        **payload["payload"],
                        "followUps": [{
                            "action": f"Call clinic for synthetic result {index}",
                            "owner": "Caregiver",
                            "status": "open",
                        }],
                    },
                    "change_reason": "Synthetic benchmark post-appointment update",
                    "idempotency_key": f"appt-update-{suffix}-{index}",
                }
                started = time.perf_counter()
                updated = client.patch(
                    f"/api/v1/appointment-workspaces/{record_id}",
                    headers=headers,
                    json=revision_payload,
                )
                update_ms.append((time.perf_counter() - started) * 1000)
                assert updated.status_code == 200, updated.text
                assert updated.json()["version_number"] == 2

                replay = client.patch(
                    f"/api/v1/appointment-workspaces/{record_id}",
                    headers=headers,
                    json=revision_payload,
                )
                assert replay.status_code == 200, replay.text
                assert replay.json()["version_number"] == 2

                # The same persisted appointment revision must not create a
                # second follow-up or a second creation event on idempotent replay.
                from app.models.open_loop import OpenLoopRecord, OpenLoopEvent
                verification_db = test_session_local()
                try:
                    synced = verification_db.query(OpenLoopRecord).filter(
                        OpenLoopRecord.person_id == owner.json()["person"]["id"],
                        OpenLoopRecord.source_type == "appointment_workspace_follow_up",
                        OpenLoopRecord.source_id.like(record_id + ":%"),
                    ).all()
                    assert len(synced) == 1, "one explicit appointment action must create one shared follow-up"
                    assert verification_db.query(OpenLoopEvent).filter_by(loop_id=synced[0].id).count() == 1, (
                        "an idempotent appointment replay must not append another follow-up creation event"
                    )
                finally:
                    verification_db.close()

                changed_retry = client.patch(
                    f"/api/v1/appointment-workspaces/{record_id}",
                    headers=headers,
                    json={
                        **revision_payload,
                        "payload": {
                            **revision_payload["payload"],
                            "caregiverReport": "changed",
                        },
                    },
                )
                assert changed_retry.status_code == 409, changed_retry.text

            denied = client.get(
                f"/api/v1/appointment-workspaces/{record_ids[0]}",
                headers=other_headers,
            )
            assert denied.status_code == 404, denied.text
            denied_update = client.patch(
                f"/api/v1/appointment-workspaces/{record_ids[0]}",
                headers=other_headers,
                json={
                    "expected_version": 2,
                    "payload": {"private": "must not change"},
                    "change_reason": "cross-person attempt",
                },
            )
            assert denied_update.status_code == 404, denied_update.text

            owner_brief = client.get(
                "/api/v1/appointment-workspaces/preparation-brief?window_days=90",
                headers=headers,
            )
            assert owner_brief.status_code == 200, owner_brief.text
            assert owner_brief.json()["person_id"] == owner.json()["person"]["id"]
            assert owner_brief.json()["next_appointment"] is None, (
                "appointment workspace follow-ups must not be presented as a booked visit"
            )
            assert owner_brief.json()["appointment_context_status"]["code"] == "follow_up_needed"
            assert owner_brief.json()["appointment_related_open_loops"], (
                "persisted appointment follow-ups must be returned in the PostgreSQL-backed preparation brief"
            )

            from app.models.care import Correction
            from app.models.care_continuity import CareDependencyReassessment

            correction_db = test_session_local()
            correction_id = str(uuid.uuid4())
            changed_event_id = "appointment-review-event-" + suffix
            try:
                correction_db.add(Correction(
                    id=correction_id,
                    person_id=owner.json()["person"]["id"],
                    target_type="care_event",
                    target_id=changed_event_id,
                    original_text="The original event date was reported.",
                    corrected_text="The caregiver corrected the event date.",
                    reason="PostgreSQL appointment correction propagation test.",
                    caregiver_id=owner.json()["caregiver"]["id"],
                    idempotency_key="appointment-review-" + suffix,
                    request_sha256=uuid.uuid4().hex + uuid.uuid4().hex,
                    processing_status="completed",
                ))
                correction_db.flush()
                correction_db.add(CareDependencyReassessment(
                    id=str(uuid.uuid4()),
                    person_id=owner.json()["person"]["id"],
                    correction_id=correction_id,
                    changed_record_type="care_event",
                    changed_record_id=changed_event_id,
                    dependent_type="appointment",
                    dependent_id=linked_appointment_id,
                    consumer_kind="appointment",
                    dependency_path=[
                        {"record_type": "care_event", "record_id": changed_event_id},
                        {"record_type": "appointment", "record_id": linked_appointment_id},
                    ],
                    prerequisite_revision_vector=[],
                    outcome_status="review_required",
                    reason_code="prerequisite_corrected",
                    created_by_caregiver_id=owner.json()["caregiver"]["id"],
                ))
                correction_db.commit()
            finally:
                correction_db.close()

            corrected_brief = client.get(
                "/api/v1/appointment-workspaces/preparation-brief?window_days=90",
                headers=headers,
            )
            assert corrected_brief.status_code == 200, corrected_brief.text
            corrected_body = corrected_brief.json()
            assert all(item.get("source_id") != linked_appointment_id for item in corrected_body["appointments"])
            assert corrected_body["appointment_context_status"]["dependency_review_required"] is True
            assert corrected_body["appointment_context_status"]["withheld_appointment_count"] == 1
            assert corrected_body["source_coverage"]["appointments"] == "review_required"

            other_brief = client.get(
                "/api/v1/appointment-workspaces/preparation-brief?window_days=90",
                headers=other_headers,
            )
            assert other_brief.status_code == 200, other_brief.text
            assert other_brief.json()["person_id"] == other.json()["person"]["id"]
            assert other_brief.json()["appointment_related_open_loops"] == [], (
                "the preparation brief must not expose another care recipient's appointment follow-ups"
            )

            print("POSTGRES_APPOINTMENT_HTTP_BENCHMARK=" + json.dumps({
                "sample_count": sample_count,
                "create_post_duration_ms": _percentiles(create_ms),
                "update_patch_duration_ms": _percentiles(update_ms),
                "idempotent_update_replay": "PASS",
                "changed_payload_key_reuse": "409",
                "cross_person_read_and_write": "404",
                "scope": "disposable_postgresql_ci_only",
            }, separators=(",", ":")))
    finally:
        app.dependency_overrides.pop(get_db, None)
        engine.dispose()



def test_postgres_appointment_outcome_review_retrieves_only_accepted_assertions_in_fresh_session(monkeypatch):
    from app.models.care_continuity import CareAssertion
    from app.models.collaboration import ConversationMessage, ConversationSession
    import app.api.collaboration as collaboration

    database_url = DATABASE_URL.replace("postgresql+psycopg://", "postgresql+psycopg2://", 1)
    engine = create_engine(database_url, pool_pre_ping=True)
    test_session_local = sessionmaker(autocommit=False, autoflush=False, bind=engine)

    def override_db():
        db = test_session_local()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = override_db
    monkeypatch.setattr(main_module, "SessionLocal", test_session_local)
    try:
        with TestClient(app) as client:
            owner = client.post(
                "/api/v1/sessions/anonymous",
                json={"caregiver_name": "PostgreSQL appointment owner"},
            )
            other = client.post(
                "/api/v1/sessions/anonymous",
                json={"caregiver_name": "PostgreSQL appointment other"},
            )
            assert owner.status_code == 201, owner.text
            assert other.status_code == 201, other.text
            headers = {"Authorization": "Bearer " + owner.json()["access_token"]}
            other_headers = {"Authorization": "Bearer " + other.json()["access_token"]}
            person_id = owner.json()["person"]["id"]

            # Date-relative retrieval must use a caregiver-configured timezone;
            # UTC is not a valid substitute for an unknown local calendar.
            from app.models.care import Caregiver
            with test_session_local() as db:
                caregiver = db.query(Caregiver).filter_by(
                    id=owner.json()["caregiver"]["id"]
                ).one()
                caregiver.timezone = "America/New_York"
                caregiver.timezone_configured = True
                db.commit()

            created = client.post(
                "/api/v1/appointment-workspaces",
                headers=headers,
                json={
                    "status": "outcome_pending",
                    "payload": {
                        "caregiverReport": "Caregiver reports that dressing required two-person assistance this morning.",
                        "clinicianFindings": "Caregiver recorded that the clinician requested a call next Tuesday.",
                        "decisions": "Family plans to ask about transport availability.",
                    },
                    "change_reason": "PostgreSQL appointment outcome retrieval test",
                    "idempotency_key": "pg-appointment-outcome-" + uuid.uuid4().hex,
                },
            )
            assert created.status_code == 201, created.text
            record_id = created.json()["id"]

            proposals_response = client.post(
                f"/api/v1/appointment-workspaces/{record_id}/outcome-proposals",
                headers=headers,
            )
            assert proposals_response.status_code == 200, proposals_response.text
            proposals = proposals_response.json()["items"]
            assert len(proposals) == 3

            unconfirmed_acceptance = client.post(
                f"/api/v1/appointment-workspaces/{record_id}/outcome-proposals/{proposals[0]['id']}/review",
                headers=headers,
                json={"decision": "accept"},
            )
            assert unconfirmed_acceptance.status_code == 409, unconfirmed_acceptance.text

            accepted = client.post(
                f"/api/v1/appointment-workspaces/{record_id}/outcome-proposals/{proposals[0]['id']}/review",
                headers=headers,
                json={"decision": "accept", "understanding_confirmed": True},
            )
            assert accepted.status_code == 200, accepted.text
            accepted_assertion_id = accepted.json()["assertion_id"]
            assert accepted.json()["written_to_lcr"] is True
            reconciliation = accepted.json()["reconciliation"]
            assert reconciliation["workflow"] == "appointment_outcome_review"
            assert reconciliation["source_appointment_workspace_id"] == record_id
            assert reconciliation["source_appointment_workspace_revision_id"]
            assert reconciliation["source_assertion_id"] == accepted_assertion_id
            assert reconciliation["stages"]["source_preservation"] == "verified"
            assert reconciliation["stages"]["reconciliation"] == "committed"

            rejected = client.post(
                f"/api/v1/appointment-workspaces/{record_id}/outcome-proposals/{proposals[2]['id']}/review",
                headers=headers,
                json={"decision": "reject"},
            )
            assert rejected.status_code == 200, rejected.text
            assert rejected.json()["written_to_lcr"] is False

            denied = client.get(
                f"/api/v1/appointment-workspaces/{record_id}",
                headers=other_headers,
            )
            assert denied.status_code == 404, denied.text

            refreshed = client.post("/api/v1/sessions/refresh", headers=headers)
            assert refreshed.status_code == 200, refreshed.text
            fresh_headers = {"Authorization": "Bearer " + refreshed.json()["access_token"]}
            assert refreshed.json()["person_id"] == person_id

            captured = {}

            def fake_ollama(base, model, messages, options, audit_context=None):
                captured["messages"] = messages
                return "The caregiver reported that dressing required two-person assistance this morning."

            monkeypatch.setattr(collaboration, "_ollama_url", lambda: ("http://ollama.test", "qwen-test"))
            monkeypatch.setattr(collaboration, "_ollama_chat", fake_ollama)
            # Companion messages are conversation-only; no care-update task is queued.
            companion = client.post(
                "/api/v1/conversation/message",
                headers=fresh_headers,
                json={
                    "person_id": person_id,
                    "text": "What did the caregiver report about dressing?",
                },
            )
            assert companion.status_code == 200, companion.text
            body = companion.json()
            assert body["source_assertion_ids"] == [accepted_assertion_id]
            assert body["written_to_lcr"] is False
            assert body["persistence"] == "conversation_only"
            prompt = "\n".join(
                item["content"]
                for item in captured["messages"]
                if item.get("role") in {"system", "user"}
            )
            assert "two-person assistance this morning" in prompt
            assert "requested a call next Tuesday" not in prompt
            assert "ask about transport availability" not in prompt

            # Appointment follow-ups use the shared Open Loop store, with a
            # stable source reference, explicit owner/deadline provenance and
            # caregiver-reported completion kept distinct from verified closure.
            follow_up_source_id = record_id + ":follow-up-1"
            follow_up_payload = {
                "loop_type": "follow_up",
                "title": "Call the clinic for the test result",
                "description": "Caregiver-recorded appointment follow-up; result is not yet known.",
                "source_type": "appointment_workspace",
                "source_id": follow_up_source_id,
                "owner_role": "caregiver",
                "owner_label": "Family caregiver",
                "deadline_at": "2026-11-10T12:00:00+00:00",
                "deadline_source": "explicit_user",
                "deadline_timezone": "UTC",
                "idempotency_key": "appointment-follow-up:" + follow_up_source_id,
            }
            follow_up = client.post("/api/v1/open-loops", headers=fresh_headers, json=follow_up_payload)
            assert follow_up.status_code == 201, follow_up.text
            loop_id = follow_up.json()["id"]
            assert follow_up.json()["source_type"] == "appointment_workspace"
            assert follow_up.json()["source_id"] == follow_up_source_id
            assert follow_up.json()["owner_label"] == "Family caregiver"
            assert follow_up.json()["deadline_timezone"] == "UTC"
            assert follow_up.json()["status"] == "open"

            follow_up_replay = client.post("/api/v1/open-loops", headers=fresh_headers, json=follow_up_payload)
            assert follow_up_replay.status_code == 201, follow_up_replay.text
            assert follow_up_replay.json()["id"] == loop_id

            follow_up_update = client.patch(
                f"/api/v1/open-loops/{loop_id}",
                headers=fresh_headers,
                json={
                    "title": "Call the clinic and ask for the result",
                    "description": "Caregiver updated the wording; the result remains unconfirmed.",
                    "owner_role": "caregiver",
                    "owner_label": "Family caregiver",
                    "deadline_at": "2026-11-11T12:00:00+00:00",
                    "deadline_source": "explicit_user",
                    "deadline_timezone": "UTC",
                    "reason": "Caregiver updated appointment follow-up details",
                    "idempotency_key": "appointment-follow-up-update:" + follow_up_source_id,
                },
            )
            assert follow_up_update.status_code == 200, follow_up_update.text
            assert follow_up_update.json()["title"] == "Call the clinic and ask for the result"

            reported_done = client.post(
                f"/api/v1/open-loops/{loop_id}/outcomes",
                headers=fresh_headers,
                json={
                    "text": "Caregiver marked the task done; the result has not been independently verified.",
                    "evidence": [],
                    "idempotency_key": "appointment-follow-up-done:" + follow_up_source_id,
                },
            )
            assert reported_done.status_code == 200, reported_done.text
            assert reported_done.json()["outcome_status"] == "outcome_reported"
            assert reported_done.json()["status"] == "open"

            # Closing the appointment workspace with outstanding work must
            # never close or erase the independently persisted Open Loop.
            workspace_state = client.get(
                f"/api/v1/appointment-workspaces/{record_id}",
                headers=fresh_headers,
            )
            assert workspace_state.status_code == 200, workspace_state.text
            workspace_version = workspace_state.json()["version_number"]
            workspace_payload = workspace_state.json()["payload"]
            for next_status, key in (
                ("follow_up_pending", "pg-appointment-follow-up-stage"),
                ("closed_with_outstanding_items", "pg-appointment-close-outstanding"),
            ):
                closed = client.patch(
                    f"/api/v1/appointment-workspaces/{record_id}",
                    headers=fresh_headers,
                    json={
                        "expected_version": workspace_version,
                        "status": next_status,
                        "payload": workspace_payload,
                        "change_reason": "PostgreSQL acceptance: retain outstanding follow-up independently",
                        "idempotency_key": key,
                    },
                )
                assert closed.status_code == 200, closed.text
                workspace_version = closed.json()["version_number"]
                assert closed.json()["status"] == next_status

            still_open = client.get(f"/api/v1/open-loops/{loop_id}", headers=fresh_headers)
            assert still_open.status_code == 200, still_open.text
            assert still_open.json()["loop"]["status"] == "open"

            foreign_follow_up = client.get(f"/api/v1/open-loops/{loop_id}", headers=other_headers)
            assert foreign_follow_up.status_code == 404, foreign_follow_up.text

            with test_session_local() as db:
                assertions = db.query(CareAssertion).filter(
                    CareAssertion.person_id == person_id
                ).all()
                assert len(assertions) == 1
                assert assertions[0].id == accepted_assertion_id
                assert assertions[0].assertion_status == "caregiver_reviewed"
                conversation = db.query(ConversationMessage).join(
                    ConversationSession,
                    ConversationMessage.session_id == ConversationSession.id,
                ).filter(
                    ConversationSession.person_id == person_id,
                    ConversationSession.caregiver_id == owner.json()["caregiver"]["id"],
                ).all()
                assert len(conversation) == 2
                assert {item.role for item in conversation} == {"user", "assistant"}
    finally:
        app.dependency_overrides.pop(get_db, None)
        engine.dispose()


def test_postgres_daily_capture_http_write_latency_idempotency_and_isolation(monkeypatch):
    """Benchmark the real Daily Capture write route with intelligence isolated.

    Qwen extraction and Delta reconciliation are stubbed so this reports the
    durable capture write path only. Synthetic records exist only in disposable
    PostgreSQL CI; no production caregiver data is created.
    """
    from app.api import v1 as v1_module
    from app.services import care_continuity_execution as execution_module

    database_url = DATABASE_URL.replace("postgresql+psycopg://", "postgresql+psycopg2://", 1)
    engine = create_engine(database_url, pool_pre_ping=True)
    test_session_local = sessionmaker(autocommit=False, autoflush=False, bind=engine)

    def override_db():
        db = test_session_local()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = override_db
    monkeypatch.setattr(main_module, "SessionLocal", test_session_local)
    monkeypatch.setattr(v1_module, "extract_review_candidates", lambda *args, **kwargs: {"observations": [], "open_questions": []})
    # Daily Capture delegates to the shared coordinator; isolate its
    # expensive intelligence stage at the actual dependency boundary.
    monkeypatch.setattr(execution_module, "reconcile_person_change_intelligence", lambda *args, **kwargs: None)
    suffix = uuid.uuid4().hex
    sample_count = 20
    write_ms: list[float] = []
    event_ids: list[str] = []

    try:
        with TestClient(app) as client:
            owner = client.post("/api/v1/sessions/anonymous", json={"caregiver_name": "Synthetic Daily Capture benchmark owner"})
            other = client.post("/api/v1/sessions/anonymous", json={"caregiver_name": "Synthetic Daily Capture benchmark other"})
            assert owner.status_code == 201, owner.text
            assert other.status_code == 201, other.text
            owner_headers = {"Authorization": "Bearer " + owner.json()["access_token"]}
            other_headers = {"Authorization": "Bearer " + other.json()["access_token"]}
            person_id = owner.json()["person"]["id"]
            caregiver_id = owner.json()["caregiver"]["id"]

            for index in range(sample_count):
                payload = {
                    "person_id": person_id,
                    "caregiver_id": caregiver_id,
                    "medications": [],
                    "vitals": [],
                    "scales": [],
                    "notes": f"Synthetic Daily Capture benchmark observation {index} ({suffix}).",
                    "capture_idempotency_key": f"daily-capture-{suffix}-{index}",
                }
                started = time.perf_counter()
                response = client.post("/api/v1/daily/log", headers=owner_headers, json=payload)
                write_ms.append((time.perf_counter() - started) * 1000)
                assert response.status_code == 200, response.text
                receipt = response.json()
                assert receipt["success"] is True
                assert receipt["idempotent_replay"] is False
                assert receipt["qwen_written_to_lcr"] is False
                event_ids.append(receipt["id"])

            replay_payload = {
                "person_id": person_id,
                "caregiver_id": caregiver_id,
                "medications": [],
                "vitals": [],
                "scales": [],
                "notes": f"Synthetic Daily Capture benchmark observation 0 ({suffix}).",
                "capture_idempotency_key": f"daily-capture-{suffix}-0",
            }
            replay = client.post("/api/v1/daily/log", headers=owner_headers, json=replay_payload)
            assert replay.status_code == 200, replay.text
            assert replay.json()["id"] == event_ids[0]
            assert replay.json()["idempotent_replay"] is True

            changed = client.post(
                "/api/v1/daily/log",
                headers=owner_headers,
                json={**replay_payload, "notes": "Changed payload must not overwrite the original capture."},
            )
            assert changed.status_code == 409, changed.text

            cross_person = client.post(
                "/api/v1/daily/log",
                headers=other_headers,
                json={**replay_payload, "capture_idempotency_key": f"cross-person-{suffix}"},
            )
            assert cross_person.status_code == 403, cross_person.text

            print("POSTGRES_DAILY_CAPTURE_HTTP_BENCHMARK=" + json.dumps({
                "sample_count": sample_count,
                "daily_log_post_duration_ms": _percentiles(write_ms),
                "idempotent_replay": "PASS",
                "changed_payload_key_reuse": "409",
                "cross_person_visibility": "DENIED",
                "qwen_and_delta": "stubbed_to_isolate_durable_write_path",
                "scope": "disposable_postgresql_ci_only",
            }, separators=(",", ":")))
    finally:
        app.dependency_overrides.pop(get_db, None)
        engine.dispose()



def test_postgres_appointment_callback_promise_survives_session_refresh_and_retrieval(monkeypatch):
    """An appointment recommendation stays open when the clinic only promises a callback.

    The test uses disposable PostgreSQL, real API routes, a fresh authenticated
    session after the write, and the persisted Open Loop audit history.
    """
    database_url = DATABASE_URL.replace("postgresql+psycopg://", "postgresql+psycopg2://", 1)
    engine = create_engine(database_url, pool_pre_ping=True)
    test_session_local = sessionmaker(autocommit=False, autoflush=False, bind=engine)

    def override_db():
        db = test_session_local()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = override_db
    monkeypatch.setattr(main_module, "SessionLocal", test_session_local)
    suffix = uuid.uuid4().hex
    try:
        with TestClient(app) as client:
            owner = client.post(
                "/api/v1/sessions/anonymous",
                json={"caregiver_name": "Synthetic callback-promise caregiver"},
            )
            assert owner.status_code == 201, owner.text
            headers = {"Authorization": "Bearer " + owner.json()["access_token"]}

            workspace = client.post(
                "/api/v1/appointment-workspaces",
                headers=headers,
                json={
                    "status": "preparation",
                    "payload": {"visitPurpose": "Specialist follow-up recommended at discharge."},
                    "change_reason": "Synthetic discharge follow-up recommendation",
                    "idempotency_key": "callback-workspace-create-" + suffix,
                },
            )
            assert workspace.status_code == 201, workspace.text
            workspace_id = workspace.json()["id"]

            revised_payload = {
                "expected_version": 1,
                "status": "follow_up_pending",
                "payload": {
                    "visitPurpose": "Specialist follow-up recommended at discharge.",
                    "followUps": [{
                        "id": "specialist-follow-up-" + suffix,
                        "action": "Arrange specialist follow-up within two weeks",
                        "owner": "Sarah",
                        "owner_role": "caregiver",
                        "due": "2026-11-27T12:00:00+00:00",
                        "status": "open",
                    }],
                },
                "change_reason": "Preserve original specialist recommendation as an open commitment",
                "idempotency_key": "callback-workspace-followup-" + suffix,
            }
            revised = client.patch(
                f"/api/v1/appointment-workspaces/{workspace_id}",
                headers=headers,
                json=revised_payload,
            )
            assert revised.status_code == 200, revised.text

            # Editing wording in a later workspace revision must update the
            # original follow-up rather than cancel/recreate it as a new task.
            edited_payload = {
                "expected_version": 2,
                "status": "follow_up_pending",
                "payload": {
                    "visitPurpose": "Specialist follow-up recommended at discharge.",
                    "followUps": [{
                        "id": "specialist-follow-up-" + suffix,
                        "action": "Confirm the specialist appointment date",
                        "owner": "Sarah",
                        "owner_role": "caregiver",
                        "due": "2026-11-27T12:00:00+00:00",
                        "status": "open",
                    }],
                },
                "change_reason": "Clarify the same outstanding follow-up without replacing its identity",
                "idempotency_key": "callback-workspace-followup-edit-" + suffix,
            }
            edited = client.patch(
                f"/api/v1/appointment-workspaces/{workspace_id}",
                headers=headers,
                json=edited_payload,
            )
            assert edited.status_code == 200, edited.text

            listed = client.get("/api/v1/open-loops?limit=100", headers=headers)
            assert listed.status_code == 200, listed.text
            matches = [
                item for item in listed.json()["items"]
                if item.get("source_type") == "appointment_workspace_follow_up"
                and item.get("source_id", "").startswith(workspace_id + ":")
            ]
            assert len(matches) == 1, "the appointment recommendation must create exactly one linked follow-up"
            loop_id = matches[0]["id"]
            assert matches[0]["title"] == "Confirm the specialist appointment date"
            original_title = matches[0]["title"]
            original_deadline = matches[0]["deadline_at"]
            assert original_deadline is not None

            callback_payload = {
                "text": "Sarah reports the clinic promised to call back. No appointment date has been confirmed.",
                "response_outcome": "callback_promised",
                "evidence": [{
                    "kind": "caregiver_recorded",
                    "text": "Sarah's report of the clinic conversation; not independently verified.",
                }],
                "idempotency_key": "callback-promised-" + suffix,
            }
            callback = client.post(
                f"/api/v1/open-loops/{loop_id}/responses",
                headers=headers,
                json=callback_payload,
            )
            assert callback.status_code == 200, callback.text
            assert callback.json()["status"] == "waiting"
            assert callback.json()["outcome_status"] == "outcome_unknown"
            assert callback.json()["title"] == original_title
            assert callback.json()["deadline_at"] == original_deadline
            assert callback.json()["response_evidence"][-1]["response_outcome"] == "callback_promised"
            assert callback.json()["response_evidence"][-1]["independently_verified"] is False

            replay = client.post(
                f"/api/v1/open-loops/{loop_id}/responses",
                headers=headers,
                json=callback_payload,
            )
            assert replay.status_code == 200, replay.text
            assert len(replay.json()["response_evidence"]) == 1

            refreshed = client.post("/api/v1/sessions/refresh", headers=headers)
            assert refreshed.status_code == 200, refreshed.text
            fresh_headers = {"Authorization": "Bearer " + refreshed.json()["access_token"]}

        # A new client instance and a refreshed token must retrieve the same
        # outstanding commitment and its append-only response history.
        with TestClient(app) as restarted_client:
            restored = restarted_client.get(
                f"/api/v1/open-loops/{loop_id}",
                headers=fresh_headers,
            )
            assert restored.status_code == 200, restored.text
            restored_loop = restored.json()["loop"]
            assert restored_loop["status"] == "waiting"
            assert restored_loop["outcome_status"] == "outcome_unknown"
            assert restored_loop["title"] == original_title
            assert restored_loop["deadline_at"] == original_deadline
            assert restored_loop["response_evidence"][-1]["response_outcome"] == "callback_promised"
            assert restored_loop["response_evidence"][-1]["reported_by"] == "session_caregiver"
            assert restored_loop["response_evidence"][-1]["independently_verified"] is False

            history = restarted_client.get(
                f"/api/v1/open-loops/{loop_id}/history?limit=100",
                headers=fresh_headers,
            )
            assert history.status_code == 200, history.text
            events = history.json()
            event_types = {event.get("event_type") for event in events}
            assert "created_from_appointment_follow_up" in event_types
            assert "source_reconciled" in event_types, "wording edit must be an audited update to the original commitment"
            assert "source_follow_up_removed" not in event_types, "wording edit must not cancel the original commitment"
            callback_events = [
                event for event in events
                if event.get("event_type") in {"response_recorded", "response_received"}
            ]
            assert len(callback_events) == 1, "callback promise must be persisted once in the audit history"
    finally:
        app.dependency_overrides.pop(get_db, None)
        engine.dispose()


def test_postgres_appointment_continuity_is_shared_and_linked_across_authorised_caregivers(monkeypatch):
    """A second authorised caregiver sees persisted appointment context and updates the same follow-up."""
    import hashlib
    from datetime import datetime, timedelta, timezone

    from app.models.anonymous_session import AnonymousSession
    from app.models.appointment_workspace import AppointmentWorkspaceRecord
    from app.models.care import Caregiver
    from app.models.caregiver_access import CaregiverAccessGrant
    from app.models.open_loop import OpenLoopEvent, OpenLoopRecord
    from app.models.time_location import Appointment

    database_url = DATABASE_URL.replace("postgresql+psycopg://", "postgresql+psycopg2://", 1)
    engine = create_engine(database_url, pool_pre_ping=True)
    test_session_local = sessionmaker(autocommit=False, autoflush=False, bind=engine)

    def override_db():
        db = test_session_local()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = override_db
    monkeypatch.setattr(main_module, "SessionLocal", test_session_local)
    try:
        with TestClient(app) as client:
            owner = client.post(
                "/api/v1/sessions/anonymous",
                json={"caregiver_name": "PostgreSQL appointment continuity owner"},
            )
            unrelated = client.post(
                "/api/v1/sessions/anonymous",
                json={"caregiver_name": "Unrelated care recipient"},
            )
            assert owner.status_code == 201, owner.text
            assert unrelated.status_code == 201, unrelated.text
            person_id = owner.json()["person"]["id"]
            owner_caregiver_id = owner.json()["caregiver"]["id"]
            owner_headers = {"Authorization": "Bearer " + owner.json()["access_token"]}

            now = datetime.now(timezone.utc)
            with test_session_local() as db:
                appointment = Appointment(
                    person_id=person_id,
                    created_by_caregiver_id=owner_caregiver_id,
                    title="Primary care follow-up",
                    scheduled_at=now + timedelta(days=4),
                    status="scheduled",
                )
                db.add(appointment)
                db.commit()
                appointment_id = appointment.id

            payload = {
                "caregiverReport": "Caregiver recorded that the clinic will call with the result.",
                "followUps": [{
                    "id": "clinic-result-call",
                    "action": "Check whether the clinic called with the result",
                    "status": "open",
                }],
            }
            created = client.post(
                "/api/v1/appointment-workspaces",
                headers=owner_headers,
                json={
                    "appointment_id": appointment_id,
                    "status": "follow_up_pending",
                    "payload": payload,
                    "change_reason": "Save appointment continuity",
                    "idempotency_key": "pg-shared-appointment-" + uuid.uuid4().hex,
                },
            )
            assert created.status_code == 201, created.text
            workspace_id = created.json()["id"]

            proposals = client.post(
                f"/api/v1/appointment-workspaces/{workspace_id}/outcome-proposals",
                headers=owner_headers,
                json={},
            )
            assert proposals.status_code == 200, proposals.text
            assert proposals.json()["count"] == 1
            proposal_id = proposals.json()["items"][0]["id"]

            # The second caregiver is a separate identity with an explicit,
            # server-side grant for the same person and care record.
            raw_token = uuid.uuid4().hex
            with test_session_local() as db:
                shared_caregiver = Caregiver(
                    name="Authorised second appointment caregiver",
                    relationship="family",
                    person_id=person_id,
                )
                db.add(shared_caregiver)
                db.flush()
                db.add(CaregiverAccessGrant(
                    person_id=person_id,
                    caregiver_id=shared_caregiver.id,
                    role="family",
                    access_scope="full_record",
                    status="active",
                    can_manage_members=False,
                    permissions=["view_lcr", "add_evidence", "correct_records"],
                    granted_by_caregiver_id=owner_caregiver_id,
                ))
                db.add(AnonymousSession(
                    person_id=person_id,
                    caregiver_id=shared_caregiver.id,
                    token_hash=hashlib.sha256(raw_token.encode("utf-8")).hexdigest(),
                    expires_at=now + timedelta(days=1),
                ))
                db.commit()
            shared_headers = {"Authorization": "Bearer " + raw_token}

            shared_record = client.get(
                f"/api/v1/appointment-workspaces/{workspace_id}",
                headers=shared_headers,
            )
            assert shared_record.status_code == 200, shared_record.text
            assert shared_record.json()["appointment_id"] == appointment_id
            assert shared_record.json()["payload"]["caregiverReport"] == payload["caregiverReport"]

            shared_proposals = client.get(
                f"/api/v1/appointment-workspaces/{workspace_id}/outcome-proposals",
                headers=shared_headers,
            )
            assert shared_proposals.status_code == 200, shared_proposals.text
            assert [item["id"] for item in shared_proposals.json()["items"]] == [proposal_id]

            reviewed = client.post(
                f"/api/v1/appointment-workspaces/{workspace_id}/outcome-proposals/{proposal_id}/review",
                headers=shared_headers,
                json={"decision": "accept", "understanding_confirmed": True},
            )
            assert reviewed.status_code == 200, reviewed.text
            assert reviewed.json()["written_to_lcr"] is True

            updated = client.patch(
                f"/api/v1/appointment-workspaces/{workspace_id}",
                headers=shared_headers,
                json={
                    "expected_version": 1,
                    "status": "follow_up_pending",
                    "payload": payload,
                    "change_reason": "Second caregiver reviewed the same appointment follow-up",
                },
            )
            assert updated.status_code == 200, updated.text

            with test_session_local() as db:
                loops = db.query(OpenLoopRecord).filter(
                    OpenLoopRecord.person_id == person_id,
                    OpenLoopRecord.source_type == "appointment_workspace_follow_up",
                    OpenLoopRecord.source_id.like(f"{workspace_id}:%"),
                ).all()
                assert len(loops) == 1
                assert loops[0].evidence[0]["appointment_id"] == appointment_id

            brief = client.get(
                "/api/v1/appointment-workspaces/preparation-brief",
                headers=shared_headers,
            )
            assert brief.status_code == 200, brief.text
            linked = [
                item for item in brief.json()["open_loops"]
                if item.get("source_workspace_id") == workspace_id
            ]
            assert len(linked) == 1
            assert linked[0]["appointment_id"] == appointment_id

            # The same authorised caregiver must see the follow-up in the
            # existing Open Loops surface and its persisted source history.
            shared_loops = client.get("/api/v1/open-loops", headers=shared_headers)
            assert shared_loops.status_code == 200, shared_loops.text
            shared_loop = next(
                item for item in shared_loops.json()["items"]
                if item.get("source_type") == "appointment_workspace_follow_up"
                and item.get("source_id", "").startswith(workspace_id + ":")
            )
            assert shared_loop["appointment_id"] == appointment_id
            assert shared_loop["appointment_workspace_id"] == workspace_id
            shared_loop_detail = client.get(
                f"/api/v1/open-loops/{shared_loop['id']}",
                headers=shared_headers,
            )
            assert shared_loop_detail.status_code == 200, shared_loop_detail.text
            occurrences = client.get(
                f"/api/v1/open-loops/{shared_loop['id']}/occurrences",
                headers=shared_headers,
            )
            assert occurrences.status_code == 200, occurrences.text
            assert occurrences.json()
            history = client.get(
                f"/api/v1/open-loops/{shared_loop['id']}/history",
                headers=shared_headers,
            )
            assert history.status_code == 200, history.text
            history_types = {item["event_type"] for item in history.json()}
            assert "created_from_appointment_follow_up" in history_types
            assert "source_reconciled" in history_types

            # If a later revision removes the follow-up, the cancellation
            # remains in the same appointment's durable history.
            removed = client.patch(
                f"/api/v1/appointment-workspaces/{workspace_id}",
                headers=shared_headers,
                json={
                    "expected_version": 2,
                    "status": "follow_up_pending",
                    "payload": {"caregiverReport": payload["caregiverReport"]},
                    "change_reason": "The clinic follow-up was removed from the latest appointment revision",
                },
            )
            assert removed.status_code == 200, removed.text
            with test_session_local() as db:
                loop = db.query(OpenLoopRecord).filter(
                    OpenLoopRecord.person_id == person_id,
                    OpenLoopRecord.source_type == "appointment_workspace_follow_up",
                    OpenLoopRecord.source_id.like(f"{workspace_id}:%"),
                ).one()
                assert loop.status == "cancelled"
                removal_event = db.query(OpenLoopEvent).filter(
                    OpenLoopEvent.loop_id == loop.id,
                    OpenLoopEvent.event_type == "source_follow_up_removed",
                ).one()
                assert removal_event.evidence[0]["appointment_id"] == appointment_id

            unrelated_headers = {"Authorization": "Bearer " + unrelated.json()["access_token"]}
            denied = client.get(
                f"/api/v1/appointment-workspaces/{workspace_id}",
                headers=unrelated_headers,
            )
            assert denied.status_code == 404, denied.text
            unrelated_loops = client.get("/api/v1/open-loops", headers=unrelated_headers)
            assert unrelated_loops.status_code == 200, unrelated_loops.text
            assert all(
                item.get("source_id", "").split(":", 1)[0] != workspace_id
                for item in unrelated_loops.json()["items"]
            )
            denied_loop = client.get(
                f"/api/v1/open-loops/{shared_loop['id']}",
                headers=unrelated_headers,
            )
            assert denied_loop.status_code == 404, denied_loop.text
    finally:
        app.dependency_overrides.pop(get_db, None)
        engine.dispose()



def test_postgres_appointment_brief_preserves_multiple_older_person_voice_entries(monkeypatch, create_cuaf_authorized_assertion):
    from datetime import datetime, timedelta, timezone
    from app.models.care_continuity import CareAssertion

    database_url = DATABASE_URL.replace("postgresql+psycopg://", "postgresql+psycopg2://", 1)
    engine = create_engine(database_url, pool_pre_ping=True)
    test_session_local = sessionmaker(autocommit=False, autoflush=False, bind=engine)

    def override_db():
        db = test_session_local()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = override_db
    monkeypatch.setattr(main_module, "SessionLocal", test_session_local)
    try:
        with TestClient(app) as client:
            owner = client.post(
                "/api/v1/sessions/anonymous",
                json={"caregiver_name": "PostgreSQL Person Voice appointment owner"},
            )
            other = client.post(
                "/api/v1/sessions/anonymous",
                json={"caregiver_name": "PostgreSQL Person Voice appointment other"},
            )
            assert owner.status_code == 201, owner.text
            assert other.status_code == 201, other.text
            headers = {"Authorization": "Bearer " + owner.json()["access_token"]}
            other_headers = {"Authorization": "Bearer " + other.json()["access_token"]}
            person_id = owner.json()["person"]["id"]
            caregiver_id = owner.json()["caregiver"]["id"]
            now = datetime.now(timezone.utc)

            db = test_session_local()
            try:
                for index in range(45):
                    create_cuaf_authorized_assertion(
                        db,
                        person_id=person_id,
                        caregiver_id=caregiver_id,
                        field=f"caregiver_report.note_{index}",
                        assertion_kind="current_state",
                        asserted_value=f"Recent caregiver report {index}.",
                        source_label="Caregiver report",
                        source_text=f"Recent caregiver report {index}.",
                        source_context={"kind": "caregiver_report"},
                        recorded_at=now - timedelta(minutes=index),
                    )
                first = create_cuaf_authorized_assertion(
                    db,
                    person_id=person_id,
                    caregiver_id=caregiver_id,
                    field="persons_voice.personal_priorities",
                    assertion_kind="current_state",
                    asserted_value="I want to keep choosing which music I listen to.",
                    source_label="Person's Voice",
                    source_text="I want to keep choosing which music I listen to.",
                    source_context={
                        "kind": "persons_voice",
                        "category": "personal_priorities",
                        "source_kind": "direct_expression",
                        "contributor_label": "Daughter",
                        "communication_method": "supported_communication",
                        "support_used": "One question at a time and extra response time.",
                    },
                    recorded_at=now - timedelta(days=180),
                )
                second = create_cuaf_authorized_assertion(
                    db,
                    person_id=person_id,
                    caregiver_id=caregiver_id,
                    field="persons_voice.personal_priorities",
                    assertion_kind="current_state",
                    asserted_value="I want to choose the music when family visits.",
                    source_label="Person's Voice",
                    source_text="I want to choose the music when family visits.",
                    source_context={
                        "kind": "persons_voice",
                        "category": "personal_priorities",
                        "source_kind": "direct_expression",
                        "contributor_label": "Daughter",
                        "communication_method": "spoken",
                    },
                    recorded_at=now - timedelta(days=181),
                )
                decision = create_cuaf_authorized_assertion(
                    db,
                    person_id=person_id,
                    caregiver_id=caregiver_id,
                    field="persons_voice.decision_participation",
                    assertion_kind="event",
                    asserted_value="Decision considered: whether to change the morning routine.",
                    source_label="Person's Voice — decision participation",
                    source_text="The person was offered picture choices and preferred the current routine.",
                    source_context={
                        "kind": "persons_voice",
                        "category": "decision_participation",
                        "record_kind": "care_decision_participation",
                        "source_kind": "direct_expression",
                        "contributor_label": "Daughter",
                        "communication_method": "supported_communication",
                        "support_used": "Picture choices and extra time.",
                        "decision_under_consideration": "Whether to change the morning routine",
                        "decision_context": "The person was offered two options.",
                        "participation": "shared_preference",
                        "person_expression": "I prefer the current routine.",
                        "support_provided": "Picture choices and extra time.",
                        "outcome": "deferred",
                        "relationship_to_wishes": "not_assessed",
                        "rationale": "The family agreed to revisit the question.",
                        "unresolved_questions": "Whether the preference is consistent.",
                        "assent_inferred": False,
                        "decision_record_version": "person-voice-decision.v1",
                    },
                    recorded_at=now - timedelta(days=2),
                )
                db.commit()
                first_id, second_id, decision_id = str(first.id), str(second.id), str(decision.id)
            finally:
                db.close()

            brief = client.get(
                "/api/v1/appointment-workspaces/preparation-brief?window_days=90",
                headers=headers,
            )
            assert brief.status_code == 200, brief.text
            body = brief.json()
            assert body["person_id"] == person_id
            person_voice_entries = [
                item for item in body["assertions"]
                if item.get("source_context_kind") == "persons_voice"
            ]
            returned_ids = {item["source_id"] for item in person_voice_entries}
            assert first_id in returned_ids
            assert second_id in returned_ids
            assert decision_id in returned_ids
            assert body["source_completeness"]["person_voice"]["status"] == "available"
            assert body["source_completeness"]["person_voice"]["returned_count"] == 3
            assert body["source_completeness"]["person_voice"]["has_more"] is False

            first_entry = next(item for item in person_voice_entries if item["source_id"] == first_id)
            assert first_entry["person_voice_context"]["source_kind"] == "direct_expression"
            assert first_entry["person_voice_context"]["communication_method"] == "supported_communication"
            assert first_entry["person_voice_context"]["support_used"] == "One question at a time and extra response time."
            assert "current wish or preference is not established" in first_entry["interpretation_limit"]
            decision_entry = next(item for item in person_voice_entries if item["source_id"] == decision_id)
            decision_context = decision_entry["person_voice_context"]
            assert decision_context["record_kind"] == "care_decision_participation"
            assert decision_context["decision_under_consideration"] == "Whether to change the morning routine"
            assert decision_context["participation"] == "shared_preference"
            assert decision_context["person_expression"] == "I prefer the current routine."
            assert decision_context["outcome"] == "deferred"
            assert decision_context["assent_inferred"] is False

            other_brief = client.get(
                "/api/v1/appointment-workspaces/preparation-brief?window_days=90",
                headers=other_headers,
            )
            assert other_brief.status_code == 200, other_brief.text
            assert other_brief.json()["person_id"] == other.json()["person"]["id"]
            assert all(
                item["source_id"] not in {first_id, second_id}
                for item in other_brief.json()["assertions"]
            )
    finally:
        app.dependency_overrides.pop(get_db, None)
        engine.dispose()


def test_booking_lifecycle_requires_provider_evidence_and_is_idempotent(monkeypatch):
    """Exercise the API against disposable PostgreSQL and its revision trigger."""
    from datetime import datetime, timezone
    from app.models.care import Evidence

    database_url = DATABASE_URL.replace("postgresql+psycopg://", "postgresql+psycopg2://", 1)
    engine = create_engine(database_url, pool_pre_ping=True)
    test_session_local = sessionmaker(autocommit=False, autoflush=False, bind=engine)

    def override_db():
        db = test_session_local()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = override_db
    monkeypatch.setattr(main_module, "SessionLocal", test_session_local)
    try:
        with TestClient(app) as client:
            owner = client.post("/api/v1/sessions/anonymous", json={
                "caregiver_name": "Synthetic booking lifecycle owner",
            })
            assert owner.status_code == 201, owner.text
            person_id = owner.json()["person"]["id"]
            caregiver_id = owner.json()["caregiver"]["id"]
            headers = {"Authorization": "Bearer " + owner.json()["access_token"]}

            appointment_id = str(uuid.uuid4())
            with test_session_local() as db:
                appointment = Appointment(
                    id=appointment_id, person_id=person_id,
                    title="Synthetic provider follow-up",
                    created_by_caregiver_id=caregiver_id,
                )
                db.add(appointment)
                db.commit()
                db.refresh(appointment)
                initial_revision = int(appointment.revision or 1)

            request_key = "booking-request-" + uuid.uuid4().hex[:16]
            requested_payload = {
                "status": "booking_requested",
                "expected_revision": initial_revision,
                "reason": "Caregiver is contacting the provider.",
                "idempotency_key": request_key,
            }
            requested = client.patch(
                f"/api/v1/appointment-workspaces/appointments/{appointment_id}/booking-status",
                headers=headers, json=requested_payload,
            )
            assert requested.status_code == 200, requested.text
            assert requested.json()["booking_status"] == "booking_requested"
            assert requested.json()["booking_confirmation_evidence_id"] is None
            conflicting_replay = client.patch(
                f"/api/v1/appointment-workspaces/appointments/{appointment_id}/booking-status",
                headers=headers,
                json={**requested_payload, "reason": "A different request reusing the same key."},
            )
            assert conflicting_replay.status_code == 409, conflicting_replay.text

            confirmed_payload = {
                "status": "confirmed",
                "expected_revision": requested.json()["revision"],
                "reason": "Provider confirmed directly with the caregiver.",
                "idempotency_key": "booking-confirm-" + uuid.uuid4().hex[:16],
                "evidence": {
                    "confirmation_method": "phone",
                    "provider_contact_name": "Clinic reception",
                    "provider_contact_role": "Reception",
                    "provider_reference": "SYNTHETIC-REF-001",
                    "confirmation_notes": "Synthetic confirmation for integration testing.",
                    "confirmed_at": datetime.now(timezone.utc).isoformat(),
                },
            }
            confirmed = client.patch(
                f"/api/v1/appointment-workspaces/appointments/{appointment_id}/booking-status",
                headers=headers, json=confirmed_payload,
            )
            assert confirmed.status_code == 200, confirmed.text
            assert confirmed.json()["booking_status"] == "confirmed"
            evidence_id = confirmed.json()["booking_confirmation_evidence_id"]
            assert evidence_id

            replay = client.patch(
                f"/api/v1/appointment-workspaces/appointments/{appointment_id}/booking-status",
                headers=headers, json=confirmed_payload,
            )
            assert replay.status_code == 200, replay.text
            assert replay.json()["idempotent_replay"] is True
            assert replay.json()["booking_confirmation_evidence_id"] == evidence_id

            with test_session_local() as db:
                saved = db.query(Appointment).filter_by(id=appointment_id, person_id=person_id).one()
                evidence = db.query(Evidence).filter_by(id=evidence_id, person_id=person_id).one()
                assert saved.booking_status == "confirmed"
                assert saved.booking_confirmation_evidence_id == evidence.id
                assert evidence.reported_by_caregiver_id == caregiver_id
                assert evidence.evidence_kind == "caregiver_report"
                assert "Synthetic confirmation" in evidence.source_text
                revision = db.query(AppointmentRevision).filter_by(
                    appointment_id=appointment_id,
                    person_id=person_id,
                ).order_by(AppointmentRevision.revision_number.desc()).first()
                assert revision is not None
                assert revision.after_snapshot["booking_status"] == "confirmed"
                assert revision.after_snapshot["booking_confirmation_evidence_id"] == evidence_id
                assert revision.actor_type == "caregiver"
                assert revision.actor_id == caregiver_id

            invalid_transition = client.patch(
                f"/api/v1/appointment-workspaces/appointments/{appointment_id}/booking-status",
                headers=headers,
                json={
                    "status": "booking_requested",
                    "expected_revision": confirmed.json()["revision"],
                    "reason": "This transition must not erase an existing provider confirmation.",
                    "idempotency_key": "booking-invalid-transition-" + uuid.uuid4().hex[:16],
                },
            )
            assert invalid_transition.status_code == 409, invalid_transition.text
            assert invalid_transition.json()["detail"]["code"] == "invalid_appointment_booking_transition"

            cancelled = client.patch(
                f"/api/v1/appointment-workspaces/appointments/{appointment_id}/booking-status",
                headers=headers,
                json={
                    "status": "cancelled",
                    "expected_revision": confirmed.json()["revision"],
                    "reason": "Provider cancellation was reported by the caregiver.",
                    "idempotency_key": "booking-cancel-" + uuid.uuid4().hex[:16],
                },
            )
            assert cancelled.status_code == 200, cancelled.text
            assert cancelled.json()["booking_status"] == "cancelled"
            assert cancelled.json()["booking_confirmation_evidence_id"] is None

            invalid_timezone = client.patch(
                f"/api/v1/appointment-workspaces/appointments/{appointment_id}/booking-status",
                headers=headers,
                json={
                    "status": "rescheduled",
                    "expected_revision": cancelled.json()["revision"],
                    "reason": "Invalid timezone must not be persisted.",
                    "scheduled_at": "2027-02-05T10:00:00+00:00",
                    "scheduled_at_timezone": "Mars/Olympus",
                    "idempotency_key": "booking-invalid-timezone-" + uuid.uuid4().hex[:16],
                },
            )
            assert invalid_timezone.status_code == 422, invalid_timezone.text

            rescheduled = client.patch(
                f"/api/v1/appointment-workspaces/appointments/{appointment_id}/booking-status",
                headers=headers,
                json={
                    "status": "rescheduled",
                    "expected_revision": cancelled.json()["revision"],
                    "reason": "Caregiver recorded a new proposed appointment date.",
                    "scheduled_date": "2027-02-05",
                    "idempotency_key": "booking-reschedule-" + uuid.uuid4().hex[:16],
                },
            )
            assert rescheduled.status_code == 200, rescheduled.text
            assert rescheduled.json()["booking_status"] == "rescheduled"
            assert rescheduled.json()["scheduled_date"] == "2027-02-05"
            assert rescheduled.json()["booking_confirmation_evidence_id"] is None

            not_booked = client.patch(
                f"/api/v1/appointment-workspaces/appointments/{appointment_id}/booking-status",
                headers=headers,
                json={
                    "status": "not_booked",
                    "expected_revision": rescheduled.json()["revision"],
                    "reason": "Caregiver clarified that the replacement date has not been confirmed.",
                    "idempotency_key": "booking-not-booked-" + uuid.uuid4().hex[:16],
                },
            )
            assert not_booked.status_code == 200, not_booked.text
            assert not_booked.json()["booking_status"] == "not_booked"
            assert not_booked.json()["booking_confirmation_evidence_id"] is None

            with test_session_local() as db:
                saved = db.query(Appointment).filter_by(id=appointment_id, person_id=person_id).one()
                assert saved.booking_status == "not_booked"
                assert saved.booking_confirmation_evidence_id is None
                assert saved.scheduled_date.isoformat() == "2027-02-05"
                revisions = db.query(AppointmentRevision).filter_by(
                    appointment_id=appointment_id, person_id=person_id,
                ).order_by(AppointmentRevision.revision_number.asc()).all()
                booking_states = [row.after_snapshot.get("booking_status") for row in revisions]
                assert "confirmed" in booking_states
                assert "cancelled" in booking_states
                assert "rescheduled" in booking_states
                assert booking_states[-1] == "not_booked"
    finally:
        app.dependency_overrides.clear()
        engine.dispose()
