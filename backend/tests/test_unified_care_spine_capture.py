"""PostgreSQL HTTP integration for Daily Care -> LCR -> Companion retrieval.

This test intentionally runs only against the migrated PostgreSQL service. It
must not silently fall back to SQLite or a mocked persistence layer.
"""
import asyncio
import hashlib
import json
import os
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from fastapi import HTTPException
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import sessionmaker

from app.core.database import get_db
from app.api.document_lifecycle import _verify_persisted_extraction
from app.api.care_continuity import _build_situation_understanding_assessment
from app.main import app
from app.models.anonymous_session import AnonymousSession
from app.models.caregiver_access import CaregiverAccessGrant
from app.models.care import CareEvent, Caregiver, Correction, Evidence, Person
from app.models.capture_analysis import CaptureAnalysis
from app.models.care_continuity import CareAssertion, CareContinuityExecutionReceipt, CareDeltaRun, CareRecordRelationship, CareStateRevision
from app.models.ai_output_governance import AIOutputLCRProposal
from app.models.collaboration import ConversationMessage, ConversationSession, EvidenceUpload
from app.models.memory import LearningEvent
from app.models.qwen_background_job import QwenBackgroundJob, QwenJobEvent, QwenModelOutput, QwenSafetyEvaluation
import app.api.daily_care_intelligence as daily_care_intelligence
import app.api.collaboration as collaboration
import app.services.qwen_background_worker as qwen_background_worker
from app.services.unified_lcr_retrieval import build_unified_lcr_context
from app.schemas.care_continuity import CareAssertionCreate
from app.services.care_continuity import create_assertion


def _postgres_url() -> str:
    value = (os.environ.get("TEST_POSTGRES_URL") or os.environ.get("DATABASE_URL") or "").strip()
    if value.startswith("postgresql+psycopg://"):
        value = value.replace("postgresql+psycopg://", "postgresql+psycopg2://", 1)
    if not value.startswith(("postgresql://", "postgresql+psycopg2://")):
        pytest.skip("Unified care spine integration requires PostgreSQL DATABASE_URL")
    if make_url(value).host not in {"localhost", "127.0.0.1", "::1"}:
        pytest.skip("Unified care spine integration requires a disposable local PostgreSQL service")
    return value


def test_daily_capture_is_durable_and_retrievable_by_authorized_companion_context(monkeypatch):
    engine = create_engine(_postgres_url(), pool_pre_ping=True)
    SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    suffix = uuid.uuid4().hex
    person_id = str(uuid.uuid4())
    caregiver_id = str(uuid.uuid4())
    other_person_id = str(uuid.uuid4())
    other_caregiver_id = str(uuid.uuid4())
    token = f"unified-spine-token-{suffix}"
    other_token = f"unified-spine-other-token-{suffix}"
    headers = {"Authorization": f"Bearer {token}"}

    def override_get_db():
        db = SessionLocal()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = override_get_db
    try:
        with SessionLocal() as db:
            db.add_all([
                Person(id=person_id, name="PostgreSQL care spine recipient"),
                Person(id=other_person_id, name="Isolated PostgreSQL recipient"),
            ])
            db.flush()
            same_person_peer_caregiver_id = str(uuid.uuid4())
            db.add_all([
                Caregiver(
                    id=caregiver_id, name="Family caregiver",
                    relationship="Family", person_id=person_id,
                ),
                Caregiver(
                    id=same_person_peer_caregiver_id, name="Other authorised caregiver",
                    relationship="Family", person_id=person_id,
                ),
                Caregiver(
                    id=other_caregiver_id, name="Other caregiver",
                    relationship="Family", person_id=other_person_id,
                ),
            ])
            db.flush()
            db.add_all([
                CaregiverAccessGrant(person_id=person_id, caregiver_id=caregiver_id, role="primary", access_scope="full_record", status="active", can_manage_members=True, granted_by_caregiver_id=caregiver_id),
                CaregiverAccessGrant(person_id=other_person_id, caregiver_id=other_caregiver_id, role="primary", access_scope="full_record", status="active", can_manage_members=True, granted_by_caregiver_id=other_caregiver_id),
            ])
            db.flush()
            own_document_text = "Care document reports interrupted sleep overnight."
            peer_document_text = "PRIVATE_PEER_DOCUMENT: another caregiver's separately scoped upload."
            own_document_bytes = b"CI document fixture: own caregiver upload"
            peer_document_bytes = b"CI document fixture: peer caregiver upload"
            own_document_evidence = Evidence(
                person_id=person_id, type="document", source_text=own_document_text,
                uploaded_by_caregiver_id=caregiver_id,
                reported_by_caregiver_id=caregiver_id,
                epistemic_status="caregiver_reported", evidence_kind="caregiver_report",
            )
            peer_document_evidence = Evidence(
                person_id=person_id, type="document", source_text=peer_document_text,
                uploaded_by_caregiver_id=same_person_peer_caregiver_id,
                reported_by_caregiver_id=same_person_peer_caregiver_id,
                epistemic_status="caregiver_reported", evidence_kind="caregiver_report",
            )
            db.add_all([own_document_evidence, peer_document_evidence])
            db.flush()
            own_document_analysis = CaptureAnalysis(
                person_id=person_id, caregiver_id=caregiver_id,
                source_evidence_id=own_document_evidence.id,
                source_text=own_document_text, extraction_status="available",
                candidates={
                    "kind": "document_extraction_v1", "filename": "own.pdf",
                    "binary_sha256": hashlib.sha256(own_document_bytes).hexdigest(),
                    "source_text_sha256": hashlib.sha256(own_document_text.encode()).hexdigest(),
                },
                review_history=[],
            )
            peer_document_analysis = CaptureAnalysis(
                person_id=person_id, caregiver_id=same_person_peer_caregiver_id,
                source_evidence_id=peer_document_evidence.id,
                source_text=peer_document_text, extraction_status="available",
                candidates={
                    "kind": "document_extraction_v1", "filename": "peer.pdf",
                    "binary_sha256": hashlib.sha256(peer_document_bytes).hexdigest(),
                    "source_text_sha256": hashlib.sha256(peer_document_text.encode()).hexdigest(),
                },
                review_history=[],
            )
            db.add_all([own_document_analysis, peer_document_analysis])
            db.flush()
            db.add_all([
                EvidenceUpload(
                    evidence_id=own_document_evidence.id, filename="own.pdf",
                    mime_type="application/pdf", content=own_document_bytes,
                    size_bytes=len(own_document_bytes),
                    sha256=hashlib.sha256(own_document_bytes).hexdigest(),
                ),
                EvidenceUpload(
                    evidence_id=peer_document_evidence.id, filename="peer.pdf",
                    mime_type="application/pdf", content=peer_document_bytes,
                    size_bytes=len(peer_document_bytes),
                    sha256=hashlib.sha256(peer_document_bytes).hexdigest(),
                ),
            ])
            db.flush()
            own_document_analysis_id = own_document_analysis.id
            peer_document_analysis_id = peer_document_analysis.id
            db.add_all([
                AnonymousSession(
                    person_id=person_id, caregiver_id=caregiver_id,
                    token_hash=hashlib.sha256(token.encode()).hexdigest(),
                    expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
                ),
                AnonymousSession(
                    person_id=other_person_id, caregiver_id=other_caregiver_id,
                    token_hash=hashlib.sha256(other_token.encode()).hexdigest(),
                    expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
                ),
            ])
            # Put a directly relevant historical event behind more than 250
            # newer unrelated records. Companion must still retrieve it by query.
            old_history_event = CareEvent(
                person_id=person_id,
                event_type="daily_capture",
                status="recorded",
                occurred_at=datetime.now(timezone.utc) - timedelta(days=500),
                title="Night waking report from last year",
                description="Caregiver reported repeated waking overnight for several nights.",
                evidence_ids=[],
                created_by_caregiver_id=caregiver_id,
            )
            db.add(old_history_event)
            db.flush()
            old_history_event_id = old_history_event.id
            now = datetime.now(timezone.utc)
            db.add_all([
                CareEvent(
                    person_id=person_id,
                    event_type="daily_capture",
                    status="recorded",
                    occurred_at=now - timedelta(minutes=index + 1),
                    title="Routine meal delivery",
                    description="Caregiver recorded meal delivery; no other details.",
                    evidence_ids=[],
                    created_by_caregiver_id=caregiver_id,
                )
                for index in range(260)
            ])
            db.commit()

        # Daily Care's history projection must apply the authenticated caregiver
        # filter to document extractions, just as the direct evidence list does.
        with SessionLocal() as db:
            original_builder = daily_care_intelligence.build_lcr_context
            observed_scopes = []

            def scoped_builder(*args, **kwargs):
                observed_scopes.append(kwargs.get("caregiver_id"))
                return original_builder(*args, **kwargs)

            monkeypatch.setattr(daily_care_intelligence, "build_lcr_context", scoped_builder)
            daily_care_intelligence._history_bundle(db, person_id, caregiver_id)
            assert observed_scopes == [caregiver_id]
            scoped_context = original_builder(
                db, person_id, caregiver_id=caregiver_id, limit_per_source=50,
                can_view_documents=True,
            )
            document_ids = {row["id"] for row in scoped_context["sources"]["document_extractions"]["items"]}
            assert own_document_analysis_id in document_ids
            assert peer_document_analysis_id not in document_ids

        reported_event_time = datetime.now(timezone.utc) - timedelta(seconds=30)
        with TestClient(app) as client:
            response = client.post(
                "/api/v1/daily/log",
                headers=headers,
                json={
                    "person_id": person_id,
                    "caregiver_id": caregiver_id,
                    "capture_idempotency_key": "daily-capture-" + suffix,
                    "occurred_at": reported_event_time.isoformat(),
                    "occurred_at_timezone": "Africa/Lagos",
                    "notes": "Mum was unusually confused this afternoon and refused lunch.",
                },
            )
            assert response.status_code == 200, response.text
            receipt = response.json()
            daily_request_id = response.headers.get("x-request-id")
            assert daily_request_id and len(daily_request_id) == 32
            assert receipt["success"] is True
            assert len(receipt["evidence_ids"]) == 1
            assert receipt["qwen_processing_status"] == "queued"
            assert receipt["qwen_extraction_status"] == "queued"
            event_id = receipt["id"]
            evidence_id = receipt["evidence_ids"][0]
            job_id = receipt["qwen_job_id"]
            assert job_id

            # The caregiver-facing receipt must not wait for extraction or
            # longitudinal reconciliation. Complete the durable work separately.
            def fake_capture_extraction(source_text, *, workflow_id, source_event_id, source_evidence_id, audit_context=None):
                assert workflow_id == "daily_capture_extraction"
                assert "Mum was unusually confused this afternoon and refused lunch." in source_text
                return {
                    "observations": [
                        {
                            "source_quote": "Mum was unusually confused this afternoon",
                            "observation": "unusually confused this afternoon",
                            "review_status": "pending_review",
                        },
                        {
                            "source_quote": "refused lunch",
                            "observation": "refused lunch",
                            "review_status": "pending_review",
                        },
                    ],
                    "open_questions": [],
                }

            monkeypatch.setattr(
                qwen_background_worker, "extract_review_candidates", fake_capture_extraction
            )
            # This test supplies a deterministic extraction implementation, so
            # exercise the successful extraction state rather than the global
            # CI no-model bypass state.
            monkeypatch.setenv("SOLENOS_TEST_DISABLE_QWEN", "0")
            assert asyncio.run(qwen_background_worker.process_one_qwen_job(job_id=job_id)) is True
            with SessionLocal() as db:
                completed_job = db.query(QwenBackgroundJob).filter_by(
                    id=job_id, person_id=person_id, caregiver_id=caregiver_id
                ).one()
                job_context = json.loads(completed_job.context_text or "{}")
                assert job_context["originating_request_id"] == daily_request_id
                queued_event = db.query(QwenJobEvent).filter_by(
                    job_id=job_id, event_type="job_queued"
                ).one()
                assert queued_event.metadata_json["request_id"] == daily_request_id
                execution_receipt = db.query(CareContinuityExecutionReceipt).filter(
                    CareContinuityExecutionReceipt.person_id == person_id,
                    CareContinuityExecutionReceipt.workflow == "daily_care_entry",
                ).one()
                assert event_id in execution_receipt.source_refs["source_event_ids"]
                assert execution_receipt.source_refs["trace"]["request_id"] == daily_request_id
                completed_analysis = db.query(CaptureAnalysis).filter_by(
                    person_id=person_id, caregiver_id=caregiver_id,
                    source_event_id=event_id, source_evidence_id=evidence_id,
                ).one()
                assert completed_job.status == "completed"
                assert completed_analysis.extraction_status == "available"
                assert len(completed_analysis.candidates["observations"]) == 2
                assert all(
                    candidate["review_status"] == "pending_review"
                    for candidate in completed_analysis.candidates["observations"]
                )
                assert all(
                    candidate["source_quote"] in "Mum was unusually confused this afternoon and refused lunch."
                    for candidate in completed_analysis.candidates["observations"]
                )
                assert completed_analysis.execution_status["review"] == "required"
                assert completed_analysis.execution_status["projection"] == "verified"
                assert completed_analysis.execution_status["longitudinal_retrieval"] == "verified"
                # The Delta Engine is not mocked in this PostgreSQL journey:
                # require a persisted run tied to this exact source event.
                assert completed_analysis.execution_status["delta_reconciliation"] == "completed"
                delta_run_id = completed_analysis.execution_status["delta_run_id"]
                assert delta_run_id
                assert db.query(CareDeltaRun).filter_by(
                    id=delta_run_id,
                    person_id=person_id,
                    source_event_id=event_id,
                    source="SolenOS Daily Capture",
                ).one_or_none() is not None
                analysis_id = completed_analysis.id

            job_status_response = client.get(
                f"/api/v1/assistant/jobs/{job_id}", headers=headers
            )
            assert job_status_response.status_code == 200, job_status_response.text
            assert job_status_response.json()["status"] == "completed"
            assert job_status_response.json()["daily_capture"]["projection_status"] == "verified"
            assert job_status_response.json()["review_required"] is True

            analysis_response = client.get(
                f"/api/v1/capture/analyses/{analysis_id}", headers=headers
            )
            assert analysis_response.status_code == 200, analysis_response.text
            assert analysis_response.json()["review_required"] is True
            assert len(analysis_response.json()["candidates"]["observations"]) == 2
            assert analysis_response.json()["candidates"]["observations"][0]["review_status"] == "pending_review"
            assert analysis_response.json()["candidates"]["observations"][1]["review_status"] == "pending_review"
            foreign_analysis_response = client.get(
                f"/api/v1/capture/analyses/{analysis_id}",
                headers={"Authorization": "Bearer " + other_token},
            )
            assert foreign_analysis_response.status_code == 404

            history_response = client.get(
                "/api/v1/daily-care/intelligence/history?limit=200&offset=0",
                headers=headers,
            )
            assert history_response.status_code == 200, history_response.text
            history_capture = next(
                row for row in history_response.json()["records"]
                if row.get("source_id") == event_id
            )
            assert history_capture["capture_processing"]["analysis_id"] == analysis_id
            assert history_capture["capture_processing"]["extraction_status"] == "available"
            assert history_capture["capture_processing"]["review_required"] is True

            # AI-extracted detail must remain pending until this caregiver explicitly approves it.
            # The accepted assertion must preserve the original source and be visible to a fresh LCR read.
            review_response = client.post(
                f"/api/v1/capture/analyses/{analysis_id}/review",
                headers=headers,
                json={
                    "candidate_index": 0,
                    "decision": "accept",
                    "understanding_confirmed": True,
                    "expected_source_quote": analysis_response.json()["candidates"]["observations"][0].get("source_quote") or "",
                    "expected_subject": analysis_response.json()["candidates"]["observations"][0].get("subject") or "",
                    "expected_observation": analysis_response.json()["candidates"]["observations"][0].get("observation") or "",
                },
            )
            assert review_response.status_code == 200, review_response.text
            review_body = review_response.json()
            assert review_body["review_decision"] == "accept"
            assert review_body["written_to_lcr"] is True
            assert review_body["assertion_id"]
            assert review_body["longitudinal_retrieval_status"] == "verified"

            accepted_analysis = client.get(
                f"/api/v1/capture/analyses/{analysis_id}", headers=headers
            )
            assert accepted_analysis.status_code == 200, accepted_analysis.text
            assert accepted_analysis.json()["review_required"] is True
            assert accepted_analysis.json()["candidates"]["observations"][0]["review_status"] == "accepted_by_caregiver"
            assert accepted_analysis.json()["candidates"]["observations"][1]["review_status"] == "pending_review", (
                "accepting one observation must not silently accept the other extracted observation"
            )

            with SessionLocal() as db:
                accepted_assertion = db.query(CareAssertion).filter_by(
                    id=review_body["assertion_id"], person_id=person_id
                ).one()
                assert accepted_assertion.assertion_status == "caregiver_reviewed"
                assert accepted_assertion.source_event_id == event_id
                assert accepted_assertion.evidence_ids == [evidence_id]
                accepted_context = build_unified_lcr_context(
                    db, person_id, caregiver_id, query="confused lunch", limit_per_source=50
                )
                accepted_ids = {
                    row["id"] for row in accepted_context["sources"]["assertions"]["items"]
                }
                assert accepted_assertion.id in accepted_ids

            reviewed_history = client.get(
                "/api/v1/daily-care/intelligence/history?limit=200&offset=0",
                headers=headers,
            )
            assert reviewed_history.status_code == 200, reviewed_history.text
            reviewed_capture = next(
                row for row in reviewed_history.json()["records"]
                if row.get("source_id") == event_id
            )
            assert reviewed_capture["capture_processing"]["review_required"] is True, (
                "one accepted observation must not clear the remaining observation's review requirement"
            )

            retry = client.post(
                "/api/v1/daily/log",
                headers=headers,
                json={
                    "person_id": person_id,
                    "caregiver_id": caregiver_id,
                    "capture_idempotency_key": "daily-capture-" + suffix,
                    "occurred_at": reported_event_time.isoformat(),
                    "occurred_at_timezone": "Africa/Lagos",
                    "notes": "Mum was unusually confused this afternoon and refused lunch.",
                },
            )
            assert retry.status_code == 200, retry.text
            assert retry.json()["id"] == event_id
            assert retry.json()["evidence_ids"] == [evidence_id]
            assert retry.json()["idempotent_replay"] is True

            conflicting_retry = client.post(
                "/api/v1/daily/log",
                headers=headers,
                json={
                    "person_id": person_id,
                    "caregiver_id": caregiver_id,
                    "capture_idempotency_key": "daily-capture-" + suffix,
                    "notes": "Different content with the same request key.",
                },
            )
            assert conflicting_retry.status_code == 409, conflicting_retry.text

            # A separate database session must read the committed write.
            with SessionLocal() as db:
                event = db.query(CareEvent).filter_by(
                    id=event_id, person_id=person_id
                ).one()
                evidence = db.query(Evidence).filter_by(
                    id=evidence_id, person_id=person_id
                ).one()
                assert event.evidence_ids == [evidence_id]
                assert event.created_by_caregiver_id == caregiver_id
                assert event.occurred_at == reported_event_time
                assert event.occurred_at_timezone == "Africa/Lagos"
                assert evidence.occurred_at == reported_event_time
                assert evidence.occurred_at_timezone == "Africa/Lagos"
                assert evidence.reported_by_caregiver_id == caregiver_id
                assert evidence.epistemic_status == "caregiver_reported"

                # Companion uses this shared retrieval composition. It must
                # retrieve the same committed source IDs from a fresh session.
                context = build_unified_lcr_context(
                    db, person_id, caregiver_id,
                    query="confused lunch",
                    limit_per_source=50,
                )
                situation = _build_situation_understanding_assessment(db, person_id)
                situation_event = next(
                    item for item in situation["current_care_reality"]["records"]
                    if item.get("source") == "events" and item.get("id") == event_id
                )
                assert evidence_id in situation_event["evidence_ids"]
                situation_timeline_entry = next(
                    item for item in situation["situation_trajectory"]["entries"]
                    if item.get("record_id") == event_id
                )
                assert evidence_id in situation_timeline_entry["evidence_ids"]
                assert situation["assessment_method"] == "deterministic_composition_of_persisted_lcr_sources"

            event_rows = [
                row for row in context["sources"]["events"]["items"]
                if row["id"] == event_id
            ]
            evidence_rows = [
                row for row in context["sources"]["evidence"]["items"]
                if row["id"] == evidence_id
            ]
            assert len(event_rows) == 1, context["sources"]["events"]
            assert len(evidence_rows) == 1, context["sources"]["evidence"]
            assert event_rows[0]["evidence_ids"] == [evidence_id]
            assert event_rows[0]["occurred_at_timezone"] == "Africa/Lagos"
            assert event_rows[0]["occurred_at"] == reported_event_time.isoformat()
            assert evidence_rows[0]["occurred_at_timezone"] == "Africa/Lagos"
            assert evidence_rows[0]["epistemic_status"] == "caregiver_reported"
            assert context["retrieval_contract"]["caregiver_scope_applied"] is True

            lcr = client.get(
                "/api/v1/care-continuity/current-care?limit_per_source=50",
                headers=headers,
            )
            assert lcr.status_code == 200, lcr.text
            lcr_matches = [
                item for item in lcr.json()["items"] if item["id"] == event_id
            ]
            assert len(lcr_matches) == 1, (
                "Daily Capture event missing from current-care projection; "
                f"response={lcr.json()}"
            )
            assert lcr_matches[0]["evidence_ids"] == [evidence_id]

            # A topic-specific historical lookup must scan beyond the newest
            # 250 unrelated events before the HTTP/model layer is involved.
            with SessionLocal() as db:
                historical_context = build_unified_lcr_context(
                    db, person_id, caregiver_id,
                    query="What was recorded about waking overnight?",
                    limit_per_source=50,
                )
                historical_ids = {
                    row["id"] for row in historical_context["sources"]["events"]["items"]
                }
                assert old_history_event_id in historical_ids, (
                    "query-aware PostgreSQL retrieval omitted a directly matching old event; "
                    f"retrieved={sorted(historical_ids)}"
                )

            # Exercise the actual Companion HTTP path, not only the retrieval
            # helper. The saved Daily Care event and its linked evidence must be
            # supplied to the model and cited in the response metadata.
            captured_prompts = []

            def fake_companion_inference(request_id, model, messages, options, retrieval_duration_ms, audit_context=None):
                captured_prompts.append(messages)
                return "The care record contains the saved caregiver report."

            monkeypatch.setattr(
                collaboration,
                "_run_companion_inference_with_metrics",
                fake_companion_inference,
            )
            monkeypatch.setattr(
                collaboration,
                "_ollama_url",
                lambda: ("http://ollama.test", "qwen-test"),
            )
            companion_daily = client.post(
                "/api/v1/conversation/message",
                headers=headers,
                json={
                    "person_id": person_id,
                    "text": "What was recorded about Mum being unusually confused and refusing lunch?",
                    "client_turn_id": str(uuid.uuid4()),
                },
            )
            assert companion_daily.status_code == 200, companion_daily.text
            companion_request_id = companion_daily.headers.get("x-request-id")
            assert companion_request_id and len(companion_request_id) == 32
            companion_daily_body = companion_daily.json()
            assert companion_daily_body["retrieval_receipt"]["request_id"] == companion_request_id
            with SessionLocal() as db:
                persisted_companion_turn = db.query(ConversationMessage).filter(
                    ConversationMessage.session_id == companion_daily_body["session_id"],
                    ConversationMessage.role == "assistant",
                ).order_by(ConversationMessage.created_at.desc()).first()
                assert persisted_companion_turn is not None
                persisted_companion_metadata = json.loads(persisted_companion_turn.response_metadata_json or "{}")
                assert persisted_companion_metadata["retrieval_receipt"]["request_id"] == companion_request_id
                assert event_id in persisted_companion_metadata["source_event_ids"]
                assert evidence_id in persisted_companion_metadata["source_evidence_ids"]
            assert event_id in companion_daily_body.get("source_event_ids", [])
            assert evidence_id in companion_daily_body.get("source_evidence_ids", [])
            assert review_body["assertion_id"] in companion_daily_body.get("source_assertion_ids", []), "Companion must retrieve the same caregiver-approved assertion from the shared LCR"
            assert companion_daily_body["written_to_lcr"] is False
            daily_prompt = (
                "\\n".join(
                    str(message.get("content", "")) for message in captured_prompts[-1]
                )
                if captured_prompts else ""
            )
            if not captured_prompts:
                # A source-grounded history answer may be deterministic and
                # model-free. In that case, verify the exact reviewed value in
                # the caregiver response rather than requiring an inference call.
                assert "Mum was unusually confused this afternoon and refused lunch." in companion_daily_body["reply"]
                assert "saved notes mention" in companion_daily_body["reply"].casefold()

            historical_prompt_count_before = len(captured_prompts)
            historical_companion = client.post(
                "/api/v1/conversation/message",
                headers=headers,
                json={
                    "person_id": person_id,
                    "text": "What was recorded about waking overnight?",
                    "client_turn_id": str(uuid.uuid4()),
                },
            )
            assert historical_companion.status_code == 200, historical_companion.text
            historical_body = historical_companion.json()
            assert old_history_event_id in historical_body.get("source_event_ids", [])
            historical_prompt = (
                "\\n".join(
                    str(message.get("content", "")) for message in captured_prompts[-1]
                )
                if len(captured_prompts) > historical_prompt_count_before else ""
            )
            # Internal IDs belong in response provenance metadata, not
            # caregiver-facing prose. Verify the source content either in the
            # model context or in the deterministic source-grounded answer.
            assert old_history_event_id in historical_body.get("source_event_ids", [])
            if historical_prompt:
                assert "repeated waking overnight" in historical_prompt
            else:
                assert "repeated waking overnight" in historical_body["reply"]
            if daily_prompt:
                assert "Mum was unusually confused this afternoon and refused lunch." in daily_prompt
                assert "caregiver_reported" in daily_prompt
            assert event_id in companion_daily_body.get("source_event_ids", [])
            assert evidence_id in companion_daily_body.get("source_evidence_ids", [])

            # Prove the exact join used by Companion can see the upload,
            # analysis, and uploader identity before exercising the HTTP path.
            with SessionLocal() as db:
                linked_document = (
                    db.query(CaptureAnalysis, Evidence)
                    .join(Evidence, Evidence.id == CaptureAnalysis.source_evidence_id)
                    .filter(
                        CaptureAnalysis.id == own_document_analysis_id,
                        CaptureAnalysis.person_id == person_id,
                        CaptureAnalysis.caregiver_id == caregiver_id,
                        CaptureAnalysis.extraction_status == "available",
                        Evidence.person_id == person_id,
                        Evidence.uploaded_by_caregiver_id == caregiver_id,
                    )
                    .one_or_none()
                )
                assert linked_document is not None, "caregiver-scoped document analysis/evidence join returned no row"
                assert linked_document[1].type == "document"
                linked_upload = db.query(EvidenceUpload).filter_by(
                    evidence_id=linked_document[1].id
                ).one_or_none()
                assert linked_upload is not None
                assert _verify_persisted_extraction(
                    linked_document[0], linked_upload, db
                ) == own_document_bytes

            # The Companion document question must include this caregiver's
            # persisted document extraction and exclude a peer caregiver's
            # private document from the same person's account.
            companion_document = client.post(
                "/api/v1/conversation/message",
                headers=headers,
                json={
                    "person_id": person_id,
                    "text": "What does the discharge summary say about sleep?",
                    "client_turn_id": str(uuid.uuid4()),
                },
            )
            assert companion_document.status_code == 200, companion_document.text
            companion_document_body = companion_document.json()
            assert own_document_analysis_id in companion_document_body.get(
                "source_document_analysis_ids", []
            ), (
                "verified document extraction was not cited in Companion response; "
                f"source_ids={companion_document_body.get('source_document_analysis_ids')}, "
                f"coverage={companion_document_body.get('lcr_context_coverage')}, "
                f"prompt={captured_prompts[-1]}"
            )
            assert peer_document_analysis_id not in companion_document_body.get(
                "source_document_analysis_ids", []
            )
            document_prompt = "\\n".join(
                str(message.get("content", "")) for message in captured_prompts[-1]
            )
            # Internal analysis IDs remain response provenance metadata;
            # only the document's relevant source content enters model prose.
            assert own_document_analysis_id in companion_document_body.get(
                "source_document_analysis_ids", []
            )
            assert "Care document reports interrupted sleep overnight." in document_prompt
            assert "PRIVATE_PEER_DOCUMENT" not in document_prompt
            assert companion_document_body["written_to_lcr"] is False

            foreign_capture = client.post(
                "/api/v1/daily/log",
                headers={"Authorization": "Bearer " + other_token},
                json={
                    "person_id": person_id,
                    "caregiver_id": caregiver_id,
                    "notes": "Unauthorized cross-recipient write attempt.",
                },
            )
            assert foreign_capture.status_code == 403, foreign_capture.text
            foreign_history = client.get(
                "/api/v1/events/" + person_id,
                headers={"Authorization": "Bearer " + other_token},
            )
            assert foreign_history.status_code == 403, foreign_history.text

            # A different server-issued session cannot read this recipient's LCR.
            foreign = client.get(
                "/api/v1/care-continuity/current-care?limit_per_source=50",
                headers={"Authorization": f"Bearer {other_token}"},
            )
            assert foreign.status_code == 200, foreign.text
            assert not any(
                item["id"] == event_id for item in foreign.json()["items"]
            )
    finally:
        app.dependency_overrides.pop(get_db, None)
        engine.dispose()

def test_postgres_worker_recovers_stale_qwen_job_after_restart(monkeypatch):
    """A crashed worker's processing lease is reclaimed and its result is durable in PostgreSQL."""
    engine = create_engine(_postgres_url(), pool_pre_ping=True)
    SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    suffix = uuid.uuid4().hex
    person_id = str(uuid.uuid4())
    caregiver_id = str(uuid.uuid4())
    job_id = None
    monkeypatch.setattr(qwen_background_worker, "SessionLocal", SessionLocal)

    try:
        now = datetime.now(timezone.utc)
        with SessionLocal() as db:
            db.add(Person(id=person_id, name="Worker restart test recipient"))
            db.flush()
            db.add(Caregiver(
                id=caregiver_id,
                name="Worker restart test caregiver",
                relationship="Family",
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
            job = QwenBackgroundJob(
                person_id=person_id,
                caregiver_id=caregiver_id,
                task_text="Please summarize the supplied appointment note.",
                context_text="Appointment date: not supplied.",
                status="processing",
                attempt_count=1,
                locked_at=now - timedelta(minutes=20),
                available_at=now - timedelta(minutes=20),
            )
            db.add(job)
            db.commit()
            job_id = job.id

        async def classify(*args, **kwargs):
            return "appointment"

        async def complete_assist(payload, request, db):
            assert payload.workflow == "appointment"
            assert request.state.scoped_person_id == person_id
            return {
                "workflow": "appointment",
                "reply": "The appointment date was not supplied.",
                "ai_generated": True,
                "provider_status": "available",
                "grounding_status": "backend_validation_passed",
                "model": "qwen3.5:4b",
                "source_event_ids": [],
                "source_evidence_ids": [],
                "source_appointment_ids": ["appointment-record-restart-test"],
                "source_handoff_ids": [],
                "source_notification_ids": [],
                "source_freshness_assessment_ids": [],
                "source_freshness_status": "available",
                "claim_provenance": {
                    "version": "claim-provenance-v1",
                    "claims": [{
                        "claim_id": "statement-1",
                        "text": "The appointment date was not supplied.",
                        "support_status": "not_matched_to_saved_wording",
                        "source_references": [],
                    }],
                },
            }

        monkeypatch.setattr(qwen_background_worker, "_classify_task", classify)
        monkeypatch.setattr(collaboration, "qwen_support_assist", complete_assist)

        assert asyncio.run(qwen_background_worker.process_one_qwen_job()) is True

        with SessionLocal() as db:
            job = db.query(QwenBackgroundJob).filter_by(id=job_id).one()
            assert job.status == "completed"
            assert job.workflow == "appointment"
            assert job.attempt_count == 2
            assert job.result_text is None
            assert job.completed_at is not None
            assert job.locked_at is None

            output = db.query(QwenModelOutput).filter_by(job_id=job_id).one()
            assert output.output_text == "The appointment date was not supplied."
            assert output.review_status == "pending_review"
            assert output.review_required is True
            assert output.written_to_lcr is False
            assert output.output_metadata["live_inference_confirmed"] is True
            assert output.output_metadata["source_appointment_ids"] == ["appointment-record-restart-test"]

            safety = db.query(QwenSafetyEvaluation).filter_by(output_id=output.id).one()
            assert safety.decision == "review_required"
            assert safety.human_review_required is True
            assert db.query(QwenJobEvent).filter_by(
                job_id=job_id, event_type="job_claimed"
            ).count() == 1
            assert db.query(QwenJobEvent).filter_by(
                job_id=job_id, event_type="job_completed"
            ).count() == 1
    finally:
        if job_id:
            with SessionLocal() as db:
                db.query(QwenSafetyEvaluation).filter_by(job_id=job_id).delete(synchronize_session=False)
                db.query(QwenModelOutput).filter_by(job_id=job_id).delete(synchronize_session=False)
                db.query(QwenJobEvent).filter_by(job_id=job_id).delete(synchronize_session=False)
                db.query(QwenBackgroundJob).filter_by(id=job_id).delete(synchronize_session=False)
                db.query(CareStateRevision).filter_by(person_id=person_id).delete(synchronize_session=False)
                db.query(Caregiver).filter_by(id=caregiver_id).delete(synchronize_session=False)
                db.query(Person).filter_by(id=person_id).delete(synchronize_session=False)
                db.commit()
        engine.dispose()

def test_postgres_companion_history_retrieval_never_answers_from_corrected_or_pending_reports(monkeypatch):
    """Correction lineage is checked in PostgreSQL before direct Companion history recall."""
    engine = create_engine(_postgres_url(), pool_pre_ping=True)
    SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    suffix = uuid.uuid4().hex
    person_id = str(uuid.uuid4())
    caregiver_id = str(uuid.uuid4())
    corrected_event_id = str(uuid.uuid4())
    pending_event_id = str(uuid.uuid4())
    current_event_id = str(uuid.uuid4())
    applied_correction_id = str(uuid.uuid4())
    pending_correction_id = str(uuid.uuid4())
    aggregate_event_id = str(uuid.uuid4())
    aggregate_correction_id = str(uuid.uuid4())
    relationship_id = str(uuid.uuid4())
    aggregate_event_time = datetime.now(timezone.utc) - timedelta(hours=1)

    def override_get_db():
        db = SessionLocal()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = override_get_db
    try:
        with SessionLocal() as db:
            db.add(Person(id=person_id, name="PostgreSQL Companion lineage recipient"))
            db.flush()
            db.add(Caregiver(
                id=caregiver_id, name="Family caregiver",
                relationship="Family", person_id=person_id,
                timezone="America/New_York", timezone_configured=True,
            ))
            db.flush()
            db.add_all([
                CareEvent(
                    id=corrected_event_id, person_id=person_id,
                    event_type="observation", status="recorded",
                    occurred_at=datetime(2026, 2, 3, 9, 0, tzinfo=timezone.utc),
                    title="Corrected sleep report",
                    description="Caregiver reported that Mum slept poorly.",
                    evidence_ids=[], created_by_caregiver_id=caregiver_id,
                    time_provenance="caregiver_reported",
                ),
                CareEvent(
                    id=pending_event_id, person_id=person_id,
                    event_type="observation", status="recorded",
                    occurred_at=datetime(2026, 2, 4, 9, 0, tzinfo=timezone.utc),
                    title="Sleep report awaiting correction",
                    description="Caregiver reported that Mum slept through the night.",
                    evidence_ids=[], created_by_caregiver_id=caregiver_id,
                    time_provenance="caregiver_reported",
                ),
                CareEvent(
                    id=current_event_id, person_id=person_id,
                    event_type="observation", status="recorded",
                    occurred_at=datetime(2026, 2, 5, 9, 0, tzinfo=timezone.utc),
                    title="Current sleep report",
                    description="Caregiver reported that Mum slept well.",
                    evidence_ids=[], created_by_caregiver_id=caregiver_id,
                    time_provenance="caregiver_reported",
                ),
                CareEvent(
                    id=aggregate_event_id, person_id=person_id,
                    event_type="observation", status="recorded",
                    occurred_at=aggregate_event_time,
                    title="Unsteadiness observation",
                    description="Caregiver reported an unsteadiness episode.",
                    evidence_ids=[], created_by_caregiver_id=caregiver_id,
                    time_provenance="caregiver_reported",
                ),
            ])
            db.flush()
            db.add_all([
                Correction(
                    id=applied_correction_id, person_id=person_id,
                    target_type="care_event", target_id=corrected_event_id,
                    original_text="Mum slept poorly.",
                    corrected_text="Caregiver did not observe Mum sleeping poorly.",
                    reason="The original report overstated what was observed.",
                    caregiver_id=caregiver_id, processing_status="completed",
                    processing_attempts=1,
                ),
                Correction(
                    id=pending_correction_id, person_id=person_id,
                    target_type="care_event", target_id=pending_event_id,
                    original_text="Mum slept through the night.",
                    corrected_text="Caregiver is unsure whether Mum slept through the night.",
                    reason="The caregiver is checking the overnight notes.",
                    caregiver_id=caregiver_id, processing_status="pending",
                    processing_attempts=0,
                ),
                Correction(
                    id=aggregate_correction_id, person_id=person_id,
                    target_type="care_event", target_id=aggregate_event_id,
                    original_text="Caregiver reported an unsteadiness episode.",
                    corrected_text="Caregiver is unsure whether this was an unsteadiness episode.",
                    reason="The event details need confirmation.",
                    caregiver_id=caregiver_id, processing_status="pending",
                    processing_attempts=0,
                ),
            ])
            db.add(CareRecordRelationship(
                id=relationship_id, person_id=person_id,
                source_type="correction", source_id=applied_correction_id,
                relationship_type="corrects", target_type="care_event",
                target_id=corrected_event_id,
                provenance="Caregiver correction; original report retained.",
                created_by_caregiver_id=caregiver_id,
            ))
            db.commit()

            context = collaboration._care_history_recall_context_lines(
                db, person_id, "What has the caregiver recorded about sleep?"
            )
            records = {
                json.loads(line.partition(":")[2].strip())["event_id"]:
                json.loads(line.partition(":")[2].strip())["record"]
                for line in context["event_lines"]
            }
            assert context["correction_lineage_complete"] is True
            assert records[corrected_event_id]["information_status"] == "historical_event"
            assert records[corrected_event_id]["corrections"][0]["corrected_text"] == (
                "Caregiver did not observe Mum sleeping poorly."
            )
            assert records[pending_event_id]["information_status"] == "event_correction_pending"
            assert records[current_event_id]["information_status"] == "caregiver_reported"
            assert records[current_event_id]["occurred_at"] is not None
            assert records[current_event_id]["recorded_at"] is not None

            answer = collaboration._care_history_extractive_answer(
                "What has the caregiver recorded about sleep?", context["event_lines"]
            )
            assert answer is not None
            assert "slept well" in answer.casefold()
            assert "slept poorly" not in answer.casefold()
            assert "slept through the night" not in answer.casefold()

            aggregate = collaboration._requested_event_aggregates(
                db, person_id, caregiver_id,
                "How many unsteadiness incidents this month?",
            )[0]
            assert aggregate["status"] == "source_correction_requires_review"
            assert aggregate["count"] is None

            # Exercise the authenticated Companion response against the same
            # PostgreSQL rows. This question is intentionally handled by the
            # deterministic source-quote path: corrected and pending records
            # must be excluded before any model inference is considered.
            token = f"companion-lineage-token-{suffix}"
            db.add_all([
                CaregiverAccessGrant(
                    person_id=person_id, caregiver_id=caregiver_id,
                    role="primary", access_scope="full_record", status="active",
                    can_manage_members=True, granted_by_caregiver_id=caregiver_id,
                ),
                AnonymousSession(
                    person_id=person_id, caregiver_id=caregiver_id,
                    token_hash=hashlib.sha256(token.encode()).hexdigest(),
                    expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
                ),
            ])
            db.commit()

        captured_prompts = []

        def fake_companion_inference(request_id, model, messages, options, retrieval_duration_ms, audit_context=None):
            captured_prompts.append(messages)
            return "The saved sleep reports include a correction and an unresolved report."

        monkeypatch.setattr(
            collaboration, "_run_companion_inference_with_metrics",
            fake_companion_inference,
        )
        monkeypatch.setattr(
            collaboration, "_ollama_url",
            lambda: ("http://ollama.test", "qwen-test"),
        )
        with TestClient(app) as client:
            response = client.post(
                "/api/v1/conversation/message",
                headers={"Authorization": f"Bearer {token}"},
                json={
                    "person_id": person_id,
                    "text": "What has been recorded about sleep?",
                    "client_turn_id": str(uuid.uuid4()),
                },
            )
        assert response.status_code == 200, response.text
        body = response.json()
        assert corrected_event_id in body.get("source_event_ids", [])
        assert pending_event_id in body.get("source_event_ids", [])
        assert body["written_to_lcr"] is False
        assert body["ai_generated"] is False
        assert body["response_mode"] == "source_quoted_care_history"
        assert captured_prompts == [], "A source-answerable history question should not call Qwen."
        reply = body["reply"].casefold()
        assert "slept well" in reply
        assert "slept poorly" not in reply
        assert "slept through the night" not in reply
    finally:
        app.dependency_overrides.pop(get_db, None)
        with SessionLocal() as db:
            session_ids = [
                row[0] for row in db.query(ConversationSession.id).filter(
                    ConversationSession.person_id == person_id
                ).all()
            ]
            if session_ids:
                db.query(ConversationMessage).filter(
                    ConversationMessage.session_id.in_(session_ids)
                ).delete(synchronize_session=False)
                db.query(ConversationSession).filter(
                    ConversationSession.id.in_(session_ids)
                ).delete(synchronize_session=False)
            db.query(AnonymousSession).filter(
                AnonymousSession.person_id == person_id
            ).delete(synchronize_session=False)
            db.query(CaregiverAccessGrant).filter(
                CaregiverAccessGrant.person_id == person_id
            ).delete(synchronize_session=False)
            db.query(CareRecordRelationship).filter(
                CareRecordRelationship.person_id == person_id
            ).delete(synchronize_session=False)
            db.execute(text("SET LOCAL solenos.privacy_erasure = 'on'"))
            db.query(Correction).filter(
                Correction.person_id == person_id
            ).delete(synchronize_session=False)
            db.query(CareEvent).filter(
                CareEvent.person_id == person_id
            ).delete(synchronize_session=False)
            db.query(LearningEvent).filter(
                LearningEvent.person_id == person_id
            ).delete(synchronize_session=False)
            db.query(Caregiver).filter(
                Caregiver.person_id == person_id
            ).delete(synchronize_session=False)
            # Care-state revisions are retained by FK policy; remove this
            # isolated test fixture's revisions explicitly before its person.
            db.query(CareStateRevision).filter(
                CareStateRevision.person_id == person_id
            ).delete(synchronize_session=False)
            # The Daily Care delta engine may persist baseline lineage for
            # this isolated test person. Keep that parent row rather than
            # deleting it underneath durable baseline references; IDs are
            # unique per run and the PostgreSQL service is discarded after CI.
            db.commit()
        engine.dispose()




def test_postgres_assertion_creation_rejects_cross_person_companion_source_lineage(create_cuaf_authorized_assertion):
    engine = create_engine(_postgres_url(), pool_pre_ping=True)
    SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    suffix = uuid.uuid4().hex
    person_a = str(uuid.uuid4())
    person_b = str(uuid.uuid4())
    caregiver_a = str(uuid.uuid4())
    caregiver_b = str(uuid.uuid4())
    session_a = str(uuid.uuid4())
    session_b = str(uuid.uuid4())
    message_a = str(uuid.uuid4())
    message_b = str(uuid.uuid4())
    proposal_misbound = f"assertion-lineage-proposal-misbound-{suffix}"
    proposal_valid = f"assertion-lineage-proposal-valid-{suffix}"
    proposal_unfounded = f"assertion-lineage-proposal-unfounded-{suffix}"
    appointment_proposal = f"assertion-lineage-appointment-proposal-{suffix}"
    appointment_evidence = f"assertion-lineage-appointment-evidence-{suffix}"

    with SessionLocal() as db:
        try:
            db.add_all([
                Person(id=person_a, name="Assertion lineage person A"),
                Person(id=person_b, name="Assertion lineage person B"),
            ])
            db.flush()
            db.add_all([
                Caregiver(id=caregiver_a, name="Lineage caregiver A", relationship="Family", person_id=person_a),
                Caregiver(id=caregiver_b, name="Lineage caregiver B", relationship="Family", person_id=person_b),
            ])
            db.flush()
            db.add_all([
                ConversationSession(id=session_a, person_id=person_a, caregiver_id=caregiver_a, status="active"),
                ConversationSession(id=session_b, person_id=person_b, caregiver_id=caregiver_b, status="active"),
            ])
            db.flush()
            db.add_all([
                ConversationMessage(id=message_a, session_id=session_a, role="user", content="A's original care report."),
                ConversationMessage(id=message_b, session_id=session_b, role="user", content="B's private care report."),
            ])
            db.flush()
            deleted_evidence_id = str(uuid.uuid4())
            db.add(Evidence(
                id=deleted_evidence_id,
                person_id=person_a,
                type="note",
                evidence_kind="caregiver_report",
                epistemic_status="caregiver_reported",
                source_text="This evidence was deleted by the caregiver.",
                uploaded_by_caregiver_id=caregiver_a,
                evidence_status="deleted_by_caregiver",
            ))
            db.flush()
            linked_event_evidence_id = str(uuid.uuid4())
            unrelated_event_evidence_id = str(uuid.uuid4())
            source_event_id = str(uuid.uuid4())
            db.add_all([
                Evidence(
                    id=linked_event_evidence_id, person_id=person_a, type="note",
                    evidence_kind="caregiver_report", epistemic_status="caregiver_reported",
                    source_text="Evidence linked to the source event.",
                    uploaded_by_caregiver_id=caregiver_a,
                ),
                Evidence(
                    id=unrelated_event_evidence_id, person_id=person_a, type="note",
                    evidence_kind="caregiver_report", epistemic_status="caregiver_reported",
                    source_text="Unrelated evidence from the same care record.",
                    uploaded_by_caregiver_id=caregiver_a,
                ),
            ])
            db.flush()
            db.add(CareEvent(
                id=source_event_id, person_id=person_a, event_type="care_observation",
                title="Source event for assertion lineage",
                description="Caregiver-recorded event.",
                evidence_ids=[linked_event_evidence_id],
                created_by_caregiver_id=caregiver_a,
            ))
            db.flush()
            invalidated_event_id = str(uuid.uuid4())
            db.add(CareEvent(
                id=invalidated_event_id, person_id=person_a, event_type="care_observation",
                status="invalidated", title="Invalidated source event",
                description="This event was invalidated.",
                evidence_ids=[linked_event_evidence_id],
                created_by_caregiver_id=caregiver_a,
            ))
            db.flush()
            db.add_all([
                AIOutputLCRProposal(
                    id=proposal_misbound, person_id=person_a, caregiver_id=caregiver_a,
                    proposal_type="companion_care_observation",
                    proposed_change_json={"asserted_value": "B's private care report"},
                    source_event_ids_json=[], source_evidence_ids_json=[], uncertainty_json={},
                    source_conversation_id=session_b, source_message_id=message_b,
                    status="pending_authorization",
                ),
                AIOutputLCRProposal(
                    id=proposal_valid, person_id=person_a, caregiver_id=caregiver_a,
                    proposal_type="companion_care_observation",
                    proposed_change_json={"asserted_value": "A's original care report"},
                    source_event_ids_json=[], source_evidence_ids_json=[], uncertainty_json={},
                    source_conversation_id=session_a, source_message_id=message_a,
                    status="pending_authorization",
                ),
                AIOutputLCRProposal(
                    id=proposal_unfounded, person_id=person_a, caregiver_id=caregiver_a,
                    proposal_type="qwen_assistance_summary",
                    proposed_change_json={"asserted_value": "Unsupported generated summary"},
                    source_event_ids_json=[], source_evidence_ids_json=[], uncertainty_json={},
                    status="pending_authorization",
                ),
                AIOutputLCRProposal(
                    id=appointment_proposal, person_id=person_a, caregiver_id=caregiver_a,
                    proposal_type="appointment_workspace_outcome",
                    proposed_change_json={"asserted_value": "Caregiver-reported appointment outcome"},
                    source_event_ids_json=[], source_evidence_ids_json=[], uncertainty_json={},
                    status="pending_authorization",
                ),
            ])
            db.flush()
            db.add(Evidence(
                id=appointment_evidence,
                person_id=person_a,
                type="note",
                evidence_kind="caregiver_report",
                epistemic_status="caregiver_reported",
                source_text="Caregiver-reported appointment outcome.",
                uploaded_by_caregiver_id=caregiver_a,
                source_type="appointment_workspace_review",
                ingestion_key=f"appointment-outcome:{appointment_proposal}",
            ))
            db.flush()

            foreign_message = CareAssertionCreate(
                person_id=person_a, subject_type="person", subject_id=person_a,
                field="care_record_note", asserted_value="B's private care report",
                source_label="Companion message", source_text="B's private care report.",
                source_conversation_id=session_b, source_message_id=message_b,
            )
            with pytest.raises(HTTPException) as message_error:
                create_assertion(db, foreign_message, commit=False)
            assert message_error.value.status_code == 422

            misbound_proposal = CareAssertionCreate(
                person_id=person_a, subject_type="person", subject_id=person_a,
                field="care_record_note", asserted_value="B's private care report",
                source_label="Companion proposal", source_text="B's private care report.",
                source_proposal_id=proposal_misbound,
            )
            with pytest.raises(HTTPException) as proposal_error:
                create_assertion(db, misbound_proposal, commit=False)
            assert proposal_error.value.status_code == 422
            assert "original message" in proposal_error.value.detail

            unfounded_qwen_summary = CareAssertionCreate(
                person_id=person_a, subject_type="person", subject_id=person_a,
                field="care_record_summary", asserted_value="Unsupported generated summary",
                source_label="Caregiver-approved Qwen summary",
                source_text="Generated summary without persisted care sources.",
                source_proposal_id=proposal_unfounded,
            )
            with pytest.raises(HTTPException) as unfounded_error:
                create_assertion(db, unfounded_qwen_summary, commit=False)
            assert unfounded_error.value.status_code == 422
            assert "without persisted care sources" in unfounded_error.value.detail

            valid = CareAssertionCreate(
                person_id=person_a, subject_type="person", subject_id=person_a,
                field="care_record_note", asserted_value="A's original care report",
                source_label="Companion proposal", source_text="A's original care report.",
                source_conversation_id=session_a, source_message_id=message_a,
                source_proposal_id=proposal_valid,
            )
            assertion = create_cuaf_authorized_assertion(
                db,
                person_id=person_a,
                caregiver_id=caregiver_a,
                field="care_record_note",
                asserted_value="A's original care report",
                source_label="Companion proposal",
                source_text="A's original care report.",
                source_conversation_id=session_a,
                source_message_id=message_a,
                source_proposal_id=proposal_valid,
                prevalidated_scope=True,
            )
            assert assertion.person_id == person_a
            assert assertion.source_message_id == message_a
            assert assertion.source_conversation_id == session_a
            assert assertion.source_proposal_id == proposal_valid

            missing_event_evidence = CareAssertionCreate(
                person_id=person_a, subject_type="person", subject_id=person_a,
                field="care_record_note", asserted_value="Event evidence omitted",
                source_event_id=source_event_id, source_label="Daily Care event",
                source_text="Caregiver-recorded event.",
            )
            db.info.pop("cuaf_enforcement_enabled", None)
            with pytest.raises(HTTPException) as missing_event_source_error:
                create_assertion(db, missing_event_evidence, commit=False)
            assert missing_event_source_error.value.status_code == 422
            assert "preserve the evidence" in missing_event_source_error.value.detail

            unrelated_event_evidence = CareAssertionCreate(
                person_id=person_a, subject_type="person", subject_id=person_a,
                field="care_record_note", asserted_value="Unrelated evidence attached",
                source_event_id=source_event_id, source_label="Daily Care event",
                source_text="Caregiver-recorded event.",
                evidence_ids=[unrelated_event_evidence_id],
            )
            db.info.pop("cuaf_enforcement_enabled", None)
            with pytest.raises(HTTPException) as unrelated_event_source_error:
                create_assertion(db, unrelated_event_evidence, commit=False)
            assert unrelated_event_source_error.value.status_code == 422
            assert "preserve the evidence" in unrelated_event_source_error.value.detail

            linked_event_evidence = CareAssertionCreate(
                person_id=person_a, subject_type="person", subject_id=person_a,
                field="care_record_note", asserted_value="Linked evidence preserved",
                source_event_id=source_event_id, source_label="Daily Care event",
                source_text="Caregiver-recorded event.",
                evidence_ids=[linked_event_evidence_id],
            )
            linked_assertion = create_cuaf_authorized_assertion(
                db,
                person_id=person_a,
                caregiver_id=caregiver_a,
                field="care_record_note",
                asserted_value="Linked evidence preserved",
                source_label="Daily Care event",
                source_text="Caregiver-recorded event.",
                source_event_id=source_event_id,
                evidence_ids=[linked_event_evidence_id],
                prevalidated_scope=True,
            )
            assert linked_assertion.source_event_id == source_event_id
            assert linked_assertion.evidence_ids == [linked_event_evidence_id]

            invalidated_event_assertion = CareAssertionCreate(
                person_id=person_a, subject_type="person", subject_id=person_a,
                field="care_record_note", asserted_value="Invalidated event source",
                source_event_id=invalidated_event_id, source_label="Daily Care event",
                source_text="This event was invalidated.",
                evidence_ids=[linked_event_evidence_id],
            )
            db.info.pop("cuaf_enforcement_enabled", None)
            with pytest.raises(HTTPException) as invalidated_error:
                create_assertion(db, invalidated_event_assertion, commit=False)
            assert invalidated_error.value.status_code == 422
            assert "invalidated event" in invalidated_error.value.detail

            appointment_assertion_payload = CareAssertionCreate(
                person_id=person_a, subject_type="person", subject_id=person_a,
                field="appointment_observation",
                asserted_value="Caregiver-reported appointment outcome",
                source_label="Caregiver-reviewed appointment workspace",
                source_text="Caregiver-reported appointment outcome.",
                source_proposal_id=appointment_proposal,
                evidence_ids=[appointment_evidence],
            )
            appointment_assertion = create_cuaf_authorized_assertion(
                db,
                person_id=person_a,
                caregiver_id=caregiver_a,
                field="appointment_observation",
                asserted_value="Caregiver-reported appointment outcome",
                source_label="Caregiver-reviewed appointment workspace",
                source_text="Caregiver-reported appointment outcome.",
                source_proposal_id=appointment_proposal,
                evidence_ids=[appointment_evidence],
                prevalidated_scope=True,
            )
            assert appointment_assertion.source_proposal_id == appointment_proposal
            assert appointment_assertion.evidence_ids == [appointment_evidence]

            deleted_evidence_assertion = CareAssertionCreate(
                person_id=person_a, subject_type="person", subject_id=person_a,
                field="care_record_note", asserted_value="Deleted source should not be accepted",
                source_label="Deleted evidence", source_text="This evidence was deleted by the caregiver.",
                evidence_ids=[deleted_evidence_id],
            )
            db.info.pop("cuaf_enforcement_enabled", None)
            with pytest.raises(HTTPException) as deleted_error:
                create_assertion(db, deleted_evidence_assertion, commit=False)
            assert deleted_error.value.status_code == 422
            assert "active" in deleted_error.value.detail
        finally:
            db.rollback()


def test_postgres_historical_context_excludes_corrected_event_as_current_but_keeps_lineage():
    engine = create_engine(_postgres_url(), pool_pre_ping=True)
    SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    suffix = uuid.uuid4().hex
    # This fixture writes CareRecordRelationship, whose person, actor and
    # polymorphic source/target identifiers use the persisted VARCHAR(36) contract.
    person_id = str(uuid.uuid4())
    caregiver_id = str(uuid.uuid4())
    event_id = str(uuid.uuid4())
    correction_id = str(uuid.uuid4())
    try:
        with SessionLocal() as db:
            db.add(Person(id=person_id, name="Historical correction integration recipient"))
            db.flush()
            db.add(Caregiver(
                id=caregiver_id, name="Historical correction caregiver",
                relationship="Family", person_id=person_id,
            ))
            db.flush()
            db.add(CareEvent(
                id=event_id, person_id=person_id, event_type="observation",
                status="recorded",
                occurred_at=datetime(2026, 12, 1, 8, 0, tzinfo=timezone.utc),
                occurred_at_precision="exact",
                title="Reported poor sleep",
                description="Caregiver originally reported that sleep was poor.",
                evidence_ids=[],
                created_by_caregiver_id=caregiver_id,
                time_provenance="caregiver_reported_event_time",
            ))
            db.add(Correction(
                id=correction_id, person_id=person_id,
                target_type="care_event", target_id=event_id,
                original_text="Sleep was poor.",
                corrected_text="The caregiver did not observe poor sleep.",
                reason="The original wording overstated what was observed.",
                caregiver_id=caregiver_id,
                processing_status="completed",
                processing_attempts=1,
            ))
            db.add(CareRecordRelationship(
                person_id=person_id,
                source_type="correction",
                source_id=correction_id,
                relationship_type="corrects",
                target_type="care_event",
                target_id=event_id,
                provenance="PostgreSQL integration fixture: explicit correction lineage",
                created_by_caregiver_id=caregiver_id,
            ))
            db.commit()

        # A fresh session proves that correction lineage is reconstructed from
        # persisted PostgreSQL rows, not the SQLAlchemy identity map.
        with SessionLocal() as db:
            context = build_unified_lcr_context(
                db, person_id, caregiver_id,
                query="What was originally reported about sleep?",
                limit_per_source=50,
            )
        event = next(
            item for item in context["sources"]["events"]["items"]
            if item["id"] == event_id
        )
        assert event["information_status"] == "historical_event"
        assert correction_id in {
            item["id"] for item in context["sources"]["corrections"]["items"]
        }
        historical = context["historical_understanding"]
        assert event_id not in {
            item["record_id"] for item in historical["evidence"]
        }
        correction = next(
            item for item in historical["corrections"]
            if item["record_id"] == correction_id
        )
        assert correction["target_id"] == event_id
        assert correction["status"] == "completed"
        assert "not independent verification" in correction["interpretation_limit"]
    finally:
        with SessionLocal() as db:
            db.query(CareStateRevision).filter(
                CareStateRevision.person_id == person_id
            ).delete(synchronize_session=False)
            db.query(CareRecordRelationship).filter(
                CareRecordRelationship.person_id == person_id
            ).delete(synchronize_session=False)
            db.execute(text("SET LOCAL solenos.privacy_erasure = 'on'"))
            db.query(Correction).filter(Correction.id == correction_id).delete(synchronize_session=False)
            db.query(CareEvent).filter(CareEvent.id == event_id).delete(synchronize_session=False)
            db.query(Caregiver).filter(Caregiver.id == caregiver_id).delete(synchronize_session=False)
            db.query(Person).filter(Person.id == person_id).delete(synchronize_session=False)
            db.commit()
        engine.dispose()


def test_postgres_historical_event_order_uses_persisted_instants_and_person_scope():
    engine = create_engine(_postgres_url(), pool_pre_ping=True)
    SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    suffix = uuid.uuid4().hex
    person_id = str(uuid.uuid4())
    other_person_id = str(uuid.uuid4())
    caregiver_id = str(uuid.uuid4())
    other_caregiver_id = str(uuid.uuid4())
    earlier_id = str(uuid.uuid4())
    later_id = str(uuid.uuid4())
    other_event_id = str(uuid.uuid4())
    try:
        with SessionLocal() as db:
            db.add_all([
                Person(id=person_id, name="Historical ordering recipient"),
                Person(id=other_person_id, name="Separate recipient"),
            ])
            db.flush()
            db.add_all([
                Caregiver(
                    id=caregiver_id, name="Historical ordering caregiver",
                    relationship="Family", person_id=person_id,
                ),
                Caregiver(
                    id=other_caregiver_id, name="Separate caregiver",
                    relationship="Family", person_id=other_person_id,
                ),
            ])
            db.flush()
            db.add_all([
                CareEvent(
                    id=later_id, person_id=person_id, event_type="observation",
                    status="recorded",
                    occurred_at=datetime.fromisoformat("2026-12-01T09:00:00+00:00"),
                    occurred_at_precision="exact",
                    occurred_at_timezone="Africa/Lagos",
                    title="Later sleep observation",
                    description="The person woke repeatedly.",
                    evidence_ids=[],
                    created_by_caregiver_id=caregiver_id,
                    time_provenance="caregiver_reported_event_time",
                ),
                CareEvent(
                    id=earlier_id, person_id=person_id, event_type="observation",
                    status="recorded",
                    occurred_at=datetime.fromisoformat("2026-12-01T10:00:00+02:00"),
                    occurred_at_precision="exact",
                    occurred_at_timezone="Africa/Lagos",
                    title="Earlier sleep observation",
                    description="The person woke once.",
                    evidence_ids=[],
                    created_by_caregiver_id=caregiver_id,
                    time_provenance="caregiver_reported_event_time",
                ),
                CareEvent(
                    id=other_event_id, person_id=other_person_id,
                    event_type="observation", status="recorded",
                    occurred_at=datetime.fromisoformat("2026-12-01T07:00:00+00:00"),
                    occurred_at_precision="exact",
                    occurred_at_timezone="Africa/Lagos",
                    title="Other person's sleep observation",
                    description="Must never appear in the first person's history.",
                    evidence_ids=[],
                    created_by_caregiver_id=other_caregiver_id,
                    time_provenance="caregiver_reported_event_time",
                ),
            ])
            db.commit()

        with SessionLocal() as db:
            context = build_unified_lcr_context(
                db, person_id, caregiver_id,
                query="sleep observation", limit_per_source=50,
            )

        event_ids = {
            item["id"] for item in context["sources"]["events"]["items"]
        }
        assert earlier_id in event_ids
        assert later_id in event_ids
        assert other_event_id not in event_ids
        historical = context["historical_understanding"]
        ordered_ids = [
            item["record_id"] for item in historical["evidence"]
            if item["record_id"] in {earlier_id, later_id}
        ]
        assert ordered_ids == [earlier_id, later_id]
        assert other_event_id not in {
            item["record_id"] for item in historical["evidence"]
        }
    finally:
        with SessionLocal() as db:
            db.query(CareStateRevision).filter(
                CareStateRevision.person_id.in_([person_id, other_person_id])
            ).delete(synchronize_session=False)
            db.query(CareEvent).filter(
                CareEvent.id.in_([earlier_id, later_id, other_event_id])
            ).delete(synchronize_session=False)
            db.query(Caregiver).filter(
                Caregiver.id.in_([caregiver_id, other_caregiver_id])
            ).delete(synchronize_session=False)
            db.query(Person).filter(
                Person.id.in_([person_id, other_person_id])
            ).delete(synchronize_session=False)
            db.commit()
        engine.dispose()
