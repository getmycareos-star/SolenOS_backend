import base64
import uuid
import json
import importlib
import os
from datetime import datetime, timedelta, timezone
from io import BytesIO

from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.engine import make_url
from sqlalchemy.orm import sessionmaker

from app.core.database import Base, get_db
from app.models.collaboration import CommunityPost, ConversationMessage, EvidenceUpload
from app.models.care import CareEvent, Caregiver, Correction, Evidence, Person
from app.models.care_continuity import CareRecordRelationship
from app.models.capture_analysis import CaptureAnalysis
from app.models.care_continuity import CareAssertion, CareDeltaRun, CareStateRevision
from app.models.ai_output_governance import AISafetyCheck

main_module = importlib.import_module("app.main")
app = main_module.app
_test_postgres_url = os.environ.get("TEST_POSTGRES_URL")
if not _test_postgres_url:
    raise RuntimeError(
        "TEST_POSTGRES_URL is required for frontend contract integration tests; "
        "SQLite fallback is intentionally disabled."
    )
if not _test_postgres_url.startswith(("postgresql://", "postgresql+")):
    raise RuntimeError(
        "Frontend contract integration tests require PostgreSQL via TEST_POSTGRES_URL."
    )
if make_url(_test_postgres_url).host not in {"localhost", "127.0.0.1", "::1"}:
    raise RuntimeError("Integration tests refuse non-local PostgreSQL hosts to prevent production database writes.")

TEST_SCHEMA = "frontend_contract_routes_" + uuid.uuid4().hex[:12]
admin_engine = create_engine(_test_postgres_url, pool_pre_ping=True)
with admin_engine.begin() as connection:
    connection.exec_driver_sql(f'CREATE SCHEMA "{TEST_SCHEMA}"')
engine = create_engine(
    _test_postgres_url,
    pool_pre_ping=True,
    connect_args={"options": f"-csearch_path={TEST_SCHEMA},public"},
)
TestingSessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)


def override_db():
    db = TestingSessionLocal()
    try:
        yield db
    finally:
        db.close()


def teardown_module():
    engine.dispose()
    with admin_engine.begin() as connection:
        connection.exec_driver_sql(f'DROP SCHEMA IF EXISTS "{TEST_SCHEMA}" CASCADE')
    admin_engine.dispose()


def make_text_pdf(text: str) -> bytes:
    writer = PdfWriter()
    page = writer.add_blank_page(width=612, height=792)
    font = DictionaryObject({
        NameObject("/Type"): NameObject("/Font"),
        NameObject("/Subtype"): NameObject("/Type1"),
        NameObject("/BaseFont"): NameObject("/Helvetica"),
    })
    font_ref = writer._add_object(font)
    page[NameObject("/Resources")] = DictionaryObject({
        NameObject("/Font"): DictionaryObject({NameObject("/F1"): font_ref})
    })
    escaped = text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
    stream = DecodedStreamObject()
    stream.set_data(f"BT /F1 12 Tf 72 720 Td ({escaped}) Tj ET".encode("ascii"))
    page[NameObject("/Contents")] = writer._add_object(stream)
    output = BytesIO()
    writer.write(output)
    return output.getvalue()


def setup_client(monkeypatch):
    Base.metadata.create_all(bind=engine)
    app.dependency_overrides[get_db] = override_db
    monkeypatch.setattr(main_module, "SessionLocal", TestingSessionLocal)
    client = TestClient(app)
    first = client.post("/api/v1/sessions/anonymous", json={"caregiver_name": "Family caregiver"})
    second = client.post("/api/v1/sessions/anonymous", json={"caregiver_name": "Other caregiver"})
    assert first.status_code == 201, first.text
    assert second.status_code == 201, second.text
    return (
        client,
        first.json()["access_token"],
        first.json()["person"]["id"],
        first.json()["caregiver"]["id"],
        second.json()["access_token"],
        second.json()["person"]["id"],
    )


def teardown():
    app.dependency_overrides.clear()
    Base.metadata.drop_all(bind=engine)


def test_cors_allows_netlify_preflight_and_rejects_unknown_origin():
    client = TestClient(app)
    allowed = client.options(
        "/api/v1/sessions/anonymous",
        headers={
            "Origin": "https://solenosai.netlify.app",
            "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "authorization,content-type",
        },
    )
    assert allowed.status_code == 200
    assert allowed.headers.get("access-control-allow-origin") == "https://solenosai.netlify.app"
    assert allowed.headers.get("access-control-allow-credentials") == "true"
    allowed_headers = allowed.headers.get("access-control-allow-headers", "").lower()
    assert "authorization" in allowed_headers
    assert "content-type" in allowed_headers

    preview = client.options(
        "/api/v1/upload",
        headers={
            "Origin": "https://history-preview--solenosai.netlify.app",
            "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "authorization,content-type",
        },
    )
    assert preview.status_code == 200
    assert preview.headers.get("access-control-allow-origin") == "https://history-preview--solenosai.netlify.app"
    preview_headers = preview.headers.get("access-control-allow-headers", "").lower()
    assert "authorization" in preview_headers
    assert "content-type" in preview_headers

    denied = client.options(
        "/api/v1/sessions/anonymous",
        headers={
            "Origin": "https://unapproved.example",
            "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "authorization,content-type",
        },
    )
    assert denied.status_code == 400
    assert "access-control-allow-origin" not in denied.headers


def test_community_post_feed_reaction_persist_and_session_attribution(monkeypatch):
    # Community is intentionally disabled. A valid session must not expose feed,
    # post creation, or reaction endpoints; the feature's implementation remains
    # in source but is not registered on the active API.
    client, token, person_id, caregiver_id, other_token, other_person_id = setup_client(monkeypatch)
    try:
        auth = {"Authorization": f"Bearer {token}"}
        routes = [
            ("get", "/api/v1/community", None),
            ("post", "/api/v1/community", {"post_type": "experience", "content": "must not publish"}),
            ("post", "/api/v1/community/example-post/reactions", {"reaction_type": "support"}),
            ("get", "/api/v1/community/experience/summary", None),
        ]
        for method, path, payload in routes:
            if payload is None:
                response = getattr(client, method)(path, headers=auth)
            else:
                response = getattr(client, method)(path, headers=auth, json=payload)
            assert response.status_code == 404, f"{method.upper()} {path}: {response.text}"

        db = TestingSessionLocal()
        try:
            assert db.query(CommunityPost).count() == 0
        finally:
            db.close()
    finally:
        teardown()

def test_companion_emergency_response_is_scoped_and_persisted_without_model(monkeypatch):
    client, token, person_id, _, other_token, other_person_id = setup_client(monkeypatch)
    try:
        auth = {"Authorization": f"Bearer {token}"}
        denied = client.post("/api/v1/conversation/message", headers=auth, json={
            "person_id": other_person_id,
            "text": "What happened today?",
        })
        assert denied.status_code == 403, denied.text

        response = client.post("/api/v1/conversation/message", headers=auth, json={
            "person_id": person_id,
            "text": "They are unconscious and not breathing",
        })
        assert response.status_code == 200, response.text
        data = response.json()
        assert data["guard_verdict"] == "blocked"
        assert "urgent medical help" in data["reply"].lower()
        assert data["ai_generated"] is False
        assert data["written_to_lcr"] is False
        assert data["persistence"] == "conversation_only"
        assert len(data["messages"]) == 2

        history = client.get(f"/api/v1/conversation/{data['session_id']}", headers=auth)
        assert history.status_code == 200
        assert len(history.json()["messages"]) == 2

        cross_record = client.get(
            f"/api/v1/conversation/{data['session_id']}",
            headers={"Authorization": f"Bearer {other_token}"},
        )
        assert cross_record.status_code == 404, cross_record.text

        db = TestingSessionLocal()
        rows = db.query(ConversationMessage).filter_by(session_id=data["session_id"]).all()
        assert [row.role for row in rows] == ["user", "assistant"]
        db.close()
    finally:
        teardown()



def test_original_upload_download_and_cross_record_denial(monkeypatch):
    client, token, person_id, caregiver_id, other_token, other_person_id = setup_client(monkeypatch)
    try:
        auth = {"Authorization": f"Bearer {token}"}
        original = b"\x89PNG\r\n\x1a\n" + b"test-image-bytes"
        spoofed = client.post(
            "/api/v1/upload",
            headers=auth,
            data={"person_id": person_id, "caregiver_id": caregiver_id},
            files={"file": ("spoof.png", b"not a PNG", "image/png")},
        )
        assert spoofed.status_code == 422, spoofed.text

        invalid_metadata_cases = [
            ({"scan_review_status": "verified_by_server"}, "Unsupported scan review status"),
            ({"scan_rotation_degrees": "nan"}, "Scan rotation is outside the supported range"),
            ({"scan_crop_json": "{not-json"}, "Scan crop metadata must be valid JSON"),
            ({"scan_crop_json": json.dumps({"left": 50, "right": 35})}, "Scan crop leaves too little page area"),
            ({"scan_crop_json": json.dumps({"top": -1})}, "Scan crop percentage is outside the supported range"),
        ]
        for invalid_fields, expected_detail in invalid_metadata_cases:
            rejected = client.post(
                "/api/v1/upload",
                headers=auth,
                data={"person_id": person_id, "caregiver_id": caregiver_id, **invalid_fields},
                files={"file": ("valid.png", original, "image/png")},
            )
            assert rejected.status_code == 422, rejected.text
            assert expected_detail in rejected.text, rejected.text

        uploaded = client.post(
            "/api/v1/upload",
            headers=auth,
            data={
                "person_id": person_id,
                "caregiver_id": caregiver_id,
                "evidence_type": "document",
                "extracted_text": "Text checked against the scan.",
                "scan_review_status": "caregiver_reviewed",
                "scan_rotation_degrees": "1.5",
                "scan_crop_json": json.dumps({"top": 2, "right": 3, "bottom": 4, "left": 5}),
                "scan_text_prepared": "true",
            },
            files={"file": ("medication.png", original, "image/png")},
        )
        assert uploaded.status_code == 201, uploaded.text
        evidence_id = uploaded.json()["evidence_id"]
        assert uploaded.json()["persisted"] is True
        assert uploaded.json()["duplicate_detected"] is False
        assert uploaded.json()["source_integrity"]["binary_sha256_computed_at_ingest"] is True
        assert uploaded.json()["source_integrity"]["original_binary_persisted"] is True

        duplicate_upload = client.post(
            "/api/v1/upload",
            headers=auth,
            data={
                "person_id": person_id,
                "caregiver_id": caregiver_id,
                "evidence_type": "document",
                "extracted_text": "Text checked against the scan.",
            },
            files={"file": ("medication-copy.png", original, "image/png")},
        )
        assert duplicate_upload.status_code == 201, duplicate_upload.text
        assert duplicate_upload.json()["duplicate_detected"] is True
        assert duplicate_upload.json()["duplicate_of_evidence_id"] == evidence_id

        evidence_list = client.get(f"/api/v1/evidence/{person_id}", headers=auth)
        assert evidence_list.status_code == 200, evidence_list.text
        listed_uploads = [
            item for item in evidence_list.json()
            if item["id"] in {evidence_id, duplicate_upload.json()["evidence_id"]}
        ]
        assert len(listed_uploads) == 2
        assert all(isinstance(item.get("extra_metadata"), dict) for item in listed_uploads)
        assert any(item["extra_metadata"].get("duplicate_detected") is True for item in listed_uploads)
        assert all(
            item["extra_metadata"]["source_integrity"]["original_binary_available"] is True
            for item in listed_uploads
        )
        assert all(
            item["extra_metadata"]["source_integrity"]["freshness_status"] == "not_assessed"
            and item["extra_metadata"]["source_integrity"]["completeness_status"] == "not_assessed"
            for item in listed_uploads
        )

        # Apply explicit, purpose-specific policies to one source. Its old
        # occurrence time must be reported as historical; missing required
        # checklist fields must remain visible rather than being called complete.
        db = TestingSessionLocal()
        try:
            saved_evidence = db.query(Evidence).filter_by(id=evidence_id).one()
            saved_evidence.occurred_at = datetime.now(timezone.utc) - timedelta(days=120)
            db.commit()
        finally:
            db.close()

        freshness_policy = client.post(
            "/api/v1/care-continuity/evidence-freshness/policies",
            headers=auth,
            json={
                "domain_key": "medication_document",
                "policy_version": "test-v1",
                "max_age_days": 30,
                "historical_after_days": 90,
                "rationale": "Test-only explicit review boundary for medication documents.",
            },
        )
        assert freshness_policy.status_code == 201, freshness_policy.text
        freshness_assessment = client.post(
            "/api/v1/care-continuity/evidence-freshness/assessments",
            headers=auth,
            json={"evidence_id": evidence_id, "policy_id": freshness_policy.json()["id"]},
        )
        assert freshness_assessment.status_code == 201, freshness_assessment.text
        assert freshness_assessment.json()["freshness_status"] == "historical"

        completeness_policy = client.post(
            "/api/v1/care-continuity/evidence-completeness/policies",
            headers=auth,
            json={
                "domain_key": "medication_document",
                "purpose_key": "medication_review",
                "policy_version": "test-v1",
                "required_fields": ["document_date", "author", "patient_identity"],
                "rationale": "Test-only source coverage checklist for medication review.",
            },
        )
        assert completeness_policy.status_code == 201, completeness_policy.text
        completeness_assessment = client.post(
            "/api/v1/care-continuity/evidence-completeness/assessments",
            headers=auth,
            json={
                "policy_id": completeness_policy.json()["id"],
                "subject_type": "evidence",
                "subject_id": evidence_id,
                "rationale": "Only the document date is linked in this fixture.",
                "field_evidence": {"document_date": [evidence_id]},
            },
        )
        assert completeness_assessment.status_code == 201, completeness_assessment.text
        assert completeness_assessment.json()["status"] == "partial"

        assessed_evidence = client.get(f"/api/v1/evidence/{person_id}", headers=auth)
        assert assessed_evidence.status_code == 200, assessed_evidence.text
        assessed_record = next(item for item in assessed_evidence.json() if item["id"] == evidence_id)
        source_integrity = assessed_record["extra_metadata"]["source_integrity"]
        assert source_integrity["freshness_status"] == "historical"
        assert source_integrity["completeness_status"] == "partial"
        assert source_integrity["completeness_assessment"]["missing_fields"] == ["author", "patient_identity"]

        db = TestingSessionLocal()
        saved_evidence = db.query(Evidence).filter_by(id=evidence_id).first()
        assert saved_evidence is not None
        scan_metadata = json.loads(saved_evidence.extra_metadata)["scan_processing"]
        assert scan_metadata["client_declared_review_status"] == "not_provided"
        assert scan_metadata["client_submitted_scan_review_status"] == "caregiver_reviewed"
        assert scan_metadata["rotation_degrees"] == 1.5
        assert scan_metadata["crop_insets_percent"] == {"top": 2.0, "right": 3.0, "bottom": 4.0, "left": 5.0}
        assert scan_metadata["text_prepared_by_client"] is True
        assert scan_metadata["review_attestation"] == "client_declared_not_server_verified"
        db.close()

        downloaded = client.get(f"/api/v1/upload/{evidence_id}", headers=auth)
        assert downloaded.status_code == 200
        assert downloaded.content == original
        assert downloaded.headers["content-type"] == "image/png"

        # Simulate a missing blob without deleting its evidence record. The
        # evidence list must surface the source as inaccessible, not complete.
        duplicate_evidence_id = duplicate_upload.json()["evidence_id"]
        db = TestingSessionLocal()
        try:
            db.query(EvidenceUpload).filter_by(evidence_id=duplicate_evidence_id).delete()
            db.commit()
        finally:
            db.close()
        after_missing_blob = client.get(f"/api/v1/evidence/{person_id}", headers=auth)
        assert after_missing_blob.status_code == 200, after_missing_blob.text
        missing_record = next(item for item in after_missing_blob.json() if item["id"] == duplicate_evidence_id)
        assert missing_record["extra_metadata"]["source_integrity"]["original_binary_available"] is False
        assert missing_record["extra_metadata"]["source_integrity"]["original_binary_status"] == "missing"
        missing_download = client.get(f"/api/v1/upload/{duplicate_evidence_id}", headers=auth)
        assert missing_download.status_code == 404, missing_download.text

        linked = client.post("/api/situation", headers=auth, json={
            "person_id": person_id,
            "caregiver_id": caregiver_id,
            "raw_input": "Caregiver notes a detail that needs later review.",
            "documents": [{
                "id": "client-document-image",
                "name": "medication.png",
                "extracted_text": "",
                "evidence_id": evidence_id,
                "mime_type": "image/png",
            }],
        })
        assert linked.status_code == 200, linked.text
        db = TestingSessionLocal()
        event = db.query(CareEvent).filter_by(id=linked.json()["care_event_id"]).first()
        assert event is not None
        assert evidence_id in (event.evidence_ids or [])
        other_caregiver = db.query(Caregiver).filter_by(person_id=other_person_id).first()
        assert other_caregiver is not None
        other_caregiver_id = other_caregiver.id
        db.close()

        cross_record = client.post("/api/situation", headers={"Authorization": f"Bearer {other_token}"}, json={
            "person_id": other_person_id,
            "caregiver_id": other_caregiver_id,
            "raw_input": "This record must not link another person's evidence.",
            "documents": [{
                "id": "foreign-document-image",
                "name": "medication.png",
                "extracted_text": "",
                "evidence_id": evidence_id,
                "mime_type": "image/png",
            }],
        })
        assert cross_record.status_code == 400, cross_record.text

        denied = client.get(
            f"/api/v1/upload/{evidence_id}",
            headers={"Authorization": f"Bearer {other_token}"},
        )
        assert denied.status_code == 404

        text_bytes = b"Caregiver note text; not yet promoted to a care assertion."
        text_upload = client.post(
            "/api/v1/upload",
            headers=auth,
            data={
                "person_id": person_id,
                "caregiver_id": caregiver_id,
                "evidence_type": "document",
                "extracted_text": text_bytes.decode("utf-8"),
            },
            files={"file": (r"C:\fakepath\care-note.txt", text_bytes, "text/plain")},
        )
        assert text_upload.status_code == 201, text_upload.text
        assert text_upload.json()["persisted"] is True
        assert len(text_upload.json()["sha256"]) == 64
        text_id = text_upload.json()["evidence_id"]
        text_download = client.get(f"/api/v1/upload/{text_id}", headers=auth)
        assert text_download.status_code == 200
        assert text_download.content == text_bytes
        assert text_download.headers["content-type"].startswith("text/plain")
        assert 'filename="care-note.txt"' in text_download.headers["content-disposition"]
        text_denied = client.get(
            f"/api/v1/upload/{text_id}",
            headers={"Authorization": f"Bearer {other_token}"},
        )
        assert text_denied.status_code == 404
    finally:
        teardown()





def test_lcr_context_is_bearer_scoped_bounded_and_reports_schema_coverage(monkeypatch):
    from datetime import datetime, timezone

    client, token, person_id, caregiver_id, other_token, other_person_id = setup_client(monkeypatch)
    try:
        event_id = "lcr-context-owner-event"
        db = TestingSessionLocal()
        db.add(CareEvent(
            id=event_id,
            person_id=person_id,
            event_type="caregiver_observation",
            status="recorded",
            occurred_at=datetime(2026, 10, 28, 9, 0, tzinfo=timezone.utc),
            title="Owner-scoped context test",
            description="This event must only appear in its owner's LCR context.",
            evidence_ids=[],
            created_by_caregiver_id=caregiver_id,
            attention_candidate=True,
            follow_up_candidate=False,
        ))
        db.commit()
        db.close()

        own = client.get(
            "/api/v1/care-continuity/context?limit_per_source=1",
            headers={"Authorization": f"Bearer {token}"},
        )
        assert own.status_code == 200, own.text
        payload = own.json()
        assert payload["read_only"] is True
        assert payload["history_coverage"] == "bounded_recent_subset"
        assert "schema_status" in payload
        assert "missing_required_sources" in payload
        assert "missing_optional_sources" in payload
        own_events = payload["sources"]["events"]["items"]
        assert any(item.get("id") == event_id for item in own_events)
        assert payload["sources"]["events"]["returned_count"] <= 1

        db = TestingSessionLocal()
        db.add_all([
            CareEvent(
                id="lcr-context-owner-event-older",
                person_id=person_id,
                event_type="caregiver_observation",
                status="recorded",
                occurred_at=datetime(2026, 10, 20, 9, 0, tzinfo=timezone.utc),
                title="Older owner-scoped context event",
                description="An earlier dated event in the same person's care history.",
                evidence_ids=[],
                created_by_caregiver_id=caregiver_id,
                attention_candidate=False,
                follow_up_candidate=False,
            ),
            CareEvent(
                id="lcr-context-owner-event-middle",
                person_id=person_id,
                event_type="caregiver_observation",
                status="recorded",
                occurred_at=datetime(2026, 10, 24, 9, 0, tzinfo=timezone.utc),
                title="Middle owner-scoped context event",
                description="A middle dated event in the same person's care history.",
                evidence_ids=[],
                created_by_caregiver_id=caregiver_id,
                attention_candidate=False,
                follow_up_candidate=False,
            ),
        ])
        db.commit()
        db.close()

        first_history_page = client.get(
            "/api/v1/care-continuity/context?limit_per_source=1&include_all_history=true",
            headers={"Authorization": f"Bearer {token}"},
        )
        second_history_page = client.get(
            "/api/v1/care-continuity/context?limit_per_source=1&include_all_history=true&source_offsets_json=%7B%22events%22%3A1%7D",
            headers={"Authorization": f"Bearer {token}"},
        )
        assert first_history_page.status_code == 200, first_history_page.text
        assert second_history_page.status_code == 200, second_history_page.text
        first_events = first_history_page.json()["sources"]["events"]
        second_events = second_history_page.json()["sources"]["events"]
        assert first_events["candidate_scan_complete"] is True
        assert first_events["candidate_count"] == 3
        assert first_events["has_more"] is True
        assert second_events["offset"] == 1
        assert second_events["candidate_scan_complete"] is True
        assert len(first_events["items"]) == len(second_events["items"]) == 1
        assert first_events["items"][0]["id"] != second_events["items"][0]["id"]
        assert {
            first_events["items"][0]["id"], second_events["items"][0]["id"]
        }.issubset({
            event_id, "lcr-context-owner-event-older", "lcr-context-owner-event-middle"
        })

        invalid_offsets = client.get(
            "/api/v1/care-continuity/context?limit_per_source=1&include_all_history=true&source_offsets_json=%7B%22events%22%3A-1%7D",
            headers={"Authorization": f"Bearer {token}"},
        )
        assert invalid_offsets.status_code == 422

        current = client.get(
            "/api/v1/care-continuity/current-care?limit_per_source=1",
            headers={"Authorization": f"Bearer {token}"},
        )
        assert current.status_code == 200, current.text
        current_payload = current.json()
        assert current_payload["projection_type"] == "bounded_evidence_derived_current_care"
        assert current_payload["read_only"] is True
        assert current_payload["history_coverage"] == "bounded_recent_subset"
        projected = next(item for item in current_payload["items"] if item["id"] == event_id)
        assert projected["kind"] == "Care event needing attention"
        assert projected["source_collection"] == "events"
        assert projected["source_label"] == "Source label not recorded"
        assert projected["source_type"] == "not_recorded"
        assert projected["description"] == "This event must only appear in its owner's LCR context."

        other = client.get(
            "/api/v1/care-continuity/context?limit_per_source=1",
            headers={"Authorization": f"Bearer {other_token}"},
        )
        assert other.status_code == 200, other.text
        other_events = other.json()["sources"]["events"]["items"]
        assert all(item.get("id") != event_id for item in other_events)
        assert all(item.get("id") != event_id for source in other.json()["sources"].values() for item in source["items"])

        unauthenticated = client.get("/api/v1/care-continuity/context")
        assert unauthenticated.status_code == 401, unauthenticated.text
    finally:
        teardown()


def test_companion_receives_saved_document_evidence_and_filename(monkeypatch):
    import json
    import app.api.collaboration as collaboration_api

    client, token, person_id, caregiver_id, _, _ = setup_client(monkeypatch)
    captured = {}
    monkeypatch.setattr(collaboration_api, "_ollama_url", lambda: ("http://unused", "test-model"))

    def fake_chat(_base, _model, messages, _options, audit_context=None):
        captured["messages"] = messages
        return "The saved document says the follow-up date is not stated."

    monkeypatch.setattr(collaboration_api, "_ollama_chat", fake_chat)
    try:
        auth = {"Authorization": f"Bearer {token}"}
        original_text = b"Care letter: follow-up date is not stated."
        upload = client.post(
            "/api/v1/upload",
            headers=auth,
            data={
                "person_id": person_id,
                "caregiver_id": caregiver_id,
                "evidence_type": "document",
                "extracted_text": original_text.decode("utf-8"),
            },
            files={"file": ("care-letter.txt", original_text, "text/plain")},
        )
        assert upload.status_code == 201, upload.text
        evidence_id = upload.json()["evidence_id"]

        extracted = client.post(
            f"/api/v1/documents/{evidence_id}/extract",
            headers=auth,
            json={},
        )
        assert extracted.status_code == 201, extracted.text
        assert extracted.json()["extraction_method"] == "server_utf8_text"

        response = client.post(
            "/api/v1/conversation/message",
            headers=auth,
            json={"person_id": person_id, "text": "What does the uploaded document say?"},
        )
        assert response.status_code == 200, response.text
        assert response.json()["ai_generated"] is False
        assert "uploaded document" in (response.json().get("safety_note") or "").casefold()
        assert evidence_id in response.json()["source_evidence_ids"]

        user_payload = captured["messages"][-1]["content"]
        assert "Caregiver question: What does the uploaded document say?" in user_payload
        assert "care-letter.txt" in user_payload
        assert "follow-up date is not stated" in user_payload.casefold()
        assert "evidence_lineage" in user_payload.casefold() or "source relationship" in user_payload.casefold()
        assert (
            "does not establish common origin" in user_payload.casefold()
            or "does not prove" in user_payload.casefold()
        )
        assert "A newer upload does not automatically supersede an older document" in captured["messages"][0]["content"]
    finally:
        teardown()



def test_document_extraction_requires_session_and_supports_utf8_text(monkeypatch):
    client, token, person_id, caregiver_id, _, _ = setup_client(monkeypatch)
    try:
        original_text = b"Caregiver note: a follow-up question remains open."
        unauthenticated = client.post(
            "/api/extract",
            files={"file": ("care-note.txt", original_text, "text/plain")},
        )
        assert unauthenticated.status_code == 401, unauthenticated.text

        response = client.post(
            "/api/extract",
            headers={"Authorization": f"Bearer {token}"},
            files={"file": ("care-note.txt", original_text, "text/plain")},
        )
        assert response.status_code == 200, response.text
        document = response.json()["document"]
        assert response.json()["ok"] is True
        assert document["extracted_text"] == original_text.decode("utf-8")
        assert document["extraction_source"] == "text"

        pdf_bytes = make_text_pdf("Text based care note for extraction")
        pdf_response = client.post(
            "/api/extract",
            headers={"Authorization": f"Bearer {token}"},
            files={"file": ("care-note.pdf", pdf_bytes, "application/pdf")},
        )
        assert pdf_response.status_code == 200, pdf_response.text
        pdf_document = pdf_response.json()["document"]
        assert "Text based care note for extraction" in pdf_document["extracted_text"]
        assert pdf_document["extraction_source"] == "pdf_text"

        stored_pdf = client.post(
            "/api/v1/upload",
            headers={"Authorization": f"Bearer {token}"},
            data={
                "person_id": person_id,
                "caregiver_id": caregiver_id,
                "evidence_type": "document",
                "extracted_text": pdf_document["extracted_text"],
            },
            files={"file": ("care-note.pdf", pdf_bytes, "application/pdf")},
        )
        assert stored_pdf.status_code == 201, stored_pdf.text
        pdf_id = stored_pdf.json()["evidence_id"]
        pdf_download = client.get(f"/api/v1/upload/{pdf_id}", headers={"Authorization": f"Bearer {token}"})
        assert pdf_download.status_code == 200
        assert pdf_download.content == pdf_bytes
        assert pdf_download.headers["content-type"] == "application/pdf"

        unsupported = client.post(
            "/api/extract",
            headers={"Authorization": f"Bearer {token}"},
            files={"file": ("scan.png", b"not-a-real-image", "image/png")},
        )
        assert unsupported.status_code == 415, unsupported.text
        assert "scanned images require OCR" in unsupported.json()["detail"]
    finally:
        teardown()


def test_care_delta_routes_bind_person_and_caregiver_to_session(monkeypatch):
    client, token, person_id, caregiver_id, other_token, other_person_id = setup_client(monkeypatch)
    try:
        import app.api.care_delta as care_delta_api
        monkeypatch.setattr(care_delta_api, "reconcile_event", lambda db, **kwargs: {
            "event_summary": "Caregiver report reconciled.",
            "caregiver_summary": "Review the source before acting.",
            "clinician_summary": "",
            "medications": [], "conditions": [], "symptoms": [], "tests": [],
            "follow_ups": [], "contradictions": [], "clinical_gaps": [],
            "persisted": bool(kwargs["persist"]),
            "created_by_caregiver_id": kwargs["created_by_caregiver_id"],
        })
        auth = {"Authorization": f"Bearer {token}"}
        ok = client.post("/api/v1/care-delta/reconcile", headers=auth, json={
            "person_id": person_id,
            "event_date": "2026-10-24T09:00:00Z",
            "source": "Caregiver report",
            "content": "Care recipient slept poorly last night.",
            "evidence_ids": [],
            "persist": True,
        })
        assert ok.status_code == 200, ok.text
        assert ok.json()["persisted"] is True
        assert ok.json()["created_by_caregiver_id"] == caregiver_id

        denied = client.post("/api/v1/care-delta/reconcile", headers=auth, json={
            "person_id": other_person_id,
            "source": "Caregiver report",
            "content": "Cross-record access must fail.",
        })
        assert denied.status_code == 403

        with TestingSessionLocal() as db:
            for index in range(2):
                db.add(CareDeltaRun(
                    id=f"delta-page-{index}",
                    person_id=person_id,
                    source="Caregiver report",
                    event_date=datetime(2026, 10, 24, 9, 0, tzinfo=timezone.utc),
                    evidence_ids=[],
                    delta_json=json.dumps({"computed_changes": []}),
                    model_name="benchmark-fixture",
                    created_by_caregiver_id=caregiver_id,
                    created_at=datetime(2026, 10, 24, 9, 0, tzinfo=timezone.utc),
                ))
            db.commit()

        first_page = client.get(
            f"/api/v1/care-delta/runs/{person_id}?limit=1&offset=0",
            headers=auth,
        )
        second_page = client.get(
            f"/api/v1/care-delta/runs/{person_id}?limit=1&offset=1",
            headers=auth,
        )
        assert first_page.status_code == 200, first_page.text
        assert second_page.status_code == 200, second_page.text
        assert len(first_page.json()) == 1
        assert len(second_page.json()) == 1
        assert first_page.json()[0]["id"] != second_page.json()[0]["id"]

        history = client.get(f"/api/v1/care-delta/runs/{other_person_id}", headers=auth)
        assert history.status_code == 403
        other_history = client.get(
            f"/api/v1/care-delta/runs/{person_id}",
            headers={"Authorization": f"Bearer {other_token}"},
        )
        assert other_history.status_code == 403
    finally:
        teardown()



def test_delta_history_becomes_stale_when_comparison_context_changes_after_review(monkeypatch):
    client, token, person_id, caregiver_id, _, _ = setup_client(monkeypatch)
    try:
        reviewed_at = datetime.now(timezone.utc) - timedelta(hours=2)
        with TestingSessionLocal() as db:
            db.add(CareDeltaRun(
                id="delta-context-freshness",
                person_id=person_id,
                source="Caregiver report",
                event_date=reviewed_at,
                evidence_ids=[],
                delta_json=json.dumps({
                    "computed_changes": [{"baseline_assertion_ids": ["assertion-before"]}]
                }),
                model_name="benchmark-fixture",
                created_by_caregiver_id=caregiver_id,
                created_at=reviewed_at,
            ))
            db.add(CareStateRevision(
                id="revision-after-delta-review",
                person_id=person_id,
                target_type="care_assertions",
                target_id="assertion-before",
                revision_number=2,
                change_kind="updated",
                before_state=json.dumps({"assertion_status": "reported"}),
                after_state=json.dumps({"assertion_status": "accepted"}),
                evidence_ids=[],
                changed_by_caregiver_id=caregiver_id,
                changed_at=reviewed_at + timedelta(minutes=1),
            ))
            db.commit()

        response = client.get(
            f"/api/v1/care-delta/runs/{person_id}",
            headers={"Authorization": f"Bearer {token}"},
        )
        assert response.status_code == 200, response.text
        run = next(item for item in response.json() if item["id"] == "delta-context-freshness")
        assert run["source_freshness"]["status"] == "stale"
        assert run["source_freshness"]["changed_context_count"] >= 1
        assert "care_record_context_changed_after_review" in run["source_freshness"]["reasons"]
    finally:
        teardown()


def test_daily_capture_persists_and_reads_back_under_same_care_record(monkeypatch):
    client, token, person_id, caregiver_id, other_token, other_person_id = setup_client(monkeypatch)
    try:
        auth = {"Authorization": f"Bearer {token}"}
        photo_upload = client.post(
            "/api/v1/upload",
            headers=auth,
            data={
                "person_id": person_id,
                "caregiver_id": caregiver_id,
                "ingestion_key": "daily-capture-medication-photo-001",
            },
            files={"file": ("medication.png", b"\x89PNG\r\n\x1a\nmedication-photo", "image/png")},
        )
        assert photo_upload.status_code == 201, photo_upload.text
        photo_evidence_id = photo_upload.json()["evidence_id"]

        payload = {
            "person_id": person_id,
            "caregiver_id": caregiver_id,
            "capture_idempotency_key": "daily-capture-medication-photo-event-001",
            "medications": [{
                "medication_name": "Caregiver-reported medication",
                "status": "administered",
                "dose": "reported dose",
                "scheduled_for": None,
                "administered_at": "2026-10-24T08:00:00Z",
                "photo_evidence_id": None,
                "photo_ingestion_key": "daily-capture-medication-photo-001",
                "note": "Recorded by caregiver",
            }],
            "vitals": [{"vital_type": "heart_rate", "value": 72, "unit": "bpm"}],
            "scales": [{"axis": "mood", "score": 3}],
            "notes": "Daily capture contract test",
        }
        invalid_photo_payload = {
            **payload,
            "medications": [{
                **payload["medications"][0],
                "photo_evidence_id": "00000000-0000-4000-8000-000000000000",
            }],
        }
        invalid_photo = client.post("/api/v1/daily/log", headers=auth, json=invalid_photo_payload)
        assert invalid_photo.status_code == 422, invalid_photo.text

        missing_blob_upload = client.post(
            "/api/v1/upload",
            headers=auth,
            data={
                "person_id": person_id,
                "caregiver_id": caregiver_id,
                "ingestion_key": "daily-capture-medication-photo-missing-blob",
            },
            files={"file": ("missing-blob.png", b"\x89PNG\r\n\x1a\nmissing-blob", "image/png")},
        )
        assert missing_blob_upload.status_code == 201, missing_blob_upload.text
        missing_blob_id = missing_blob_upload.json()["evidence_id"]
        with TestingSessionLocal() as db:
            db.query(EvidenceUpload).filter_by(evidence_id=missing_blob_id).delete(synchronize_session=False)
            db.commit()
        missing_blob_payload = {
            **payload,
            "medications": [{
                **payload["medications"][0],
                "photo_evidence_id": missing_blob_id,
                "photo_ingestion_key": None,
            }],
        }
        missing_blob_response = client.post("/api/v1/daily/log", headers=auth, json=missing_blob_payload)
        assert missing_blob_response.status_code == 422, missing_blob_response.text

        saved = client.post("/api/v1/daily/log", headers=auth, json=payload)
        assert saved.status_code == 200, saved.text
        assert saved.json()["success"] is True
        assert photo_evidence_id in saved.json()["evidence_ids"], "the uploaded medicine photo must be linked to the saved Daily Care event"
        replay = client.post("/api/v1/daily/log", headers=auth, json=payload)
        assert replay.status_code == 200, replay.text
        assert replay.json()["id"] == saved.json()["id"]
        assert replay.json()["idempotent_replay"] is True
        assert replay.json()["evidence_ids"] == saved.json()["evidence_ids"]

        events = client.get(f"/api/v1/events/{person_id}", headers=auth)
        assert events.status_code == 200, events.text
        row = next(event for event in events.json() if event["id"] == saved.json()["id"])
        import json as json_module
        stored = json_module.loads(row["description"])
        assert stored["notes"] == "Daily capture contract test"
        assert stored["medications"][0]["medication_name"] == "Caregiver-reported medication"
        assert stored["medications"][0]["photo_evidence_id"] == photo_evidence_id
        assert "photo_ingestion_key" not in stored["medications"][0], "internal upload keys must not leak into the caregiver-visible source record"
        assert photo_evidence_id in row["evidence_ids"], "event history must retain the medicine photo evidence link"

        mismatched_delta = client.post(
            "/api/v1/care-delta/reconcile",
            headers=auth,
            json={
                "person_id": person_id,
                "source": "Caregiver report",
                "content": "This fabricated text was not part of the saved Daily Care update.",
                "source_event_id": saved.json()["id"],
                "evidence_ids": [],
                "persist": False,
            },
        )
        assert mismatched_delta.status_code == 422, mismatched_delta.text
        assert "does not match the saved care update" in mismatched_delta.json()["detail"]

        denied = client.get(
            f"/api/v1/events/{person_id}",
            headers={"Authorization": f"Bearer {other_token}"},
        )
        assert denied.status_code == 403
    finally:
        teardown()



def test_qwen_support_covers_all_care_workflows_without_lcr_writes(monkeypatch):
    client, token, person_id, _, _, _ = setup_client(monkeypatch)
    try:
        import app.api.collaboration as collaboration

        captured = []

        def fake_qwen(messages, **kwargs):
            captured.append((messages, kwargs))
            if "empty-context emergency-readiness request" in messages[0]["content"]:
                return "Emergency contacts and an emergency plan are not recorded in the supplied care-record context; confirm them with the caregiver."
            return "I can help organize the recorded information and identify what still needs review."

        monkeypatch.setattr(collaboration, "qwen_chat", fake_qwen)
        headers = {"Authorization": f"Bearer {token}"}
        workflows = [
            "daily_capture", "add_record", "document", "living_care_record",
            "care_history_search", "care_situation_change", "delta_engine",
            "evidence_provenance", "uncertainty_contradictions", "returning_caregiver",
            "appointment", "after_appointment", "handoff", "professional_summary",
            "open_loops", "two_week_review", "decision_outcome", "medication_day",
            "reminders_notifications", "care_coordination", "companion",
            "caregiver_feedback", "sharing_export", "roles_access", "account_recovery",
            "settings_security", "record_lifecycle", "offline_sync", "ai_reliability",
            "audit_review", "care_transition", "incident_follow_through",
            "emergency_readiness", "care_coverage_gap", "care_instruction_change_tracker",
            "critical_information_completeness", "personal_preferences_distress_context",
            "caregiver_strain_support", "document_validity_renewal",
        ]
        before = client.get(f"/api/v1/events/{person_id}", headers=headers)
        assert before.status_code == 200, before.text
        before_ids = {row["id"] for row in before.json()}

        for workflow in workflows:
            response = client.post(
                "/api/v1/assistant/assist",
                headers=headers,
                json={"workflow": workflow, "text": f"Help me organize the {workflow.replace('_', ' ')} details."},
            )
            assert response.status_code == 200, f"{workflow}: {response.text}"
            data = response.json()
            assert data["workflow"] == workflow
            assert data["ai_generated"] is True
            assert data["review_required"] is True
            assert data["written_to_lcr"] is False
            assert data["persistence"] == "read_only_assistance"
            assert data["authority"] == "solenos_care_record_and_caregiver"
            from app.services.response_length_policy import resolve_workflow_response_length_policy
            policy = resolve_workflow_response_length_policy(
                workflow,
                f"Help me organize the {workflow.replace('_', ' ')} details.",
            )
            prompt = captured[-1][0][0]["content"]
            expected_length = (
                f"Target {policy.target_words} words; hard maximum {policy.max_words} words."
                if policy.max_words is not None
                else "Use a situation-dependent length; do not omit material safety information to meet a generic word count."
            )
            assert expected_length in prompt, workflow
            expected_tokens = 64 if workflow == "emergency_readiness" else min(policy.token_budget, 384)
            assert captured[-1][1]["options"]["num_predict"] == expected_tokens, workflow

        # Each read-only assist answer must have a durable passed-output audit.
        # This endpoint has no persisted conversation turn to commit that receipt,
        # so the route itself must commit it before returning the answer.
        with TestingSessionLocal() as audit_db:
            for workflow in workflows:
                assert audit_db.query(AISafetyCheck).filter_by(
                    person_id=person_id,
                    check_name=f"{workflow}_response_grounding",
                    result="passed",
                ).count() == 1, workflow

        after = client.get(f"/api/v1/events/{person_id}", headers=headers)
        assert after.status_code == 200, after.text
        assert {row["id"] for row in after.json()} == before_ids
    finally:
        teardown()


def test_qwen_lcr_assist_uses_shared_projection_and_scopes_document_extractions(monkeypatch, create_cuaf_authorized_assertion):
    client, token, person_id, caregiver_id, _, _ = setup_client(monkeypatch)
    try:
        import app.api.collaboration as collaboration

        captured = []
        monkeypatch.setattr(
            collaboration,
            "qwen_chat",
            lambda messages, **kwargs: captured.append(messages) or "The reviewed care record notes reduced breakfast intake.",
        )
        peer_caregiver_id = "same-person-peer-caregiver"
        peer_evidence_id = "same-person-peer-document-evidence"
        db = TestingSessionLocal()
        try:
            db.add(Caregiver(
                id=peer_caregiver_id,
                name="Other caregiver",
                relationship="family",
                person_id=person_id,
            ))
            db.add(Evidence(
                id=peer_evidence_id,
                person_id=person_id,
                type="document",
                source_text="PRIVATE_PEER_DOCUMENT_TEXT: confidential note uploaded by another caregiver.",
                uploaded_by_caregiver_id=peer_caregiver_id,
                evidence_status="available",
                source_type="document",
            ))
            db.add(CaptureAnalysis(
                id="same-person-peer-document-analysis",
                person_id=person_id,
                caregiver_id=peer_caregiver_id,
                source_evidence_id=peer_evidence_id,
                source_text="PRIVATE_PEER_DOCUMENT_TEXT: confidential extracted document text.",
                extraction_status="available",
                candidates={"kind": "document_extraction_v1", "filename": "peer-note.pdf"},
                review_history=[],
            ))
            create_cuaf_authorized_assertion(
                db,
                person_id=person_id,
                caregiver_id=caregiver_id,
                assertion_id="qwen-shared-lcr-accepted-assertion",
                field="appetite",
                assertion_kind="caregiver_reviewed_daily_care_observation",
                asserted_value="Breakfast intake was lower than usual",
                source_label="Caregiver review",
                source_text="Caregiver reviewed the breakfast observation.",
                evidence_ids=[],
                assertion_status="accepted",
                prevalidated_scope=True,
            )
            db.commit()
        finally:
            db.close()

        original_builder = collaboration.build_unified_lcr_context

        def include_unsearchable_source(*args, **kwargs):
            context = original_builder(*args, **kwargs)
            context["sources"]["legacy_optional"] = {
                "status": "unsearchable",
                "items": [],
                "candidate_count": None,
                "returned_count": 0,
                "candidate_scan_complete": False,
                "has_more": False,
                "interpretation_limit": "This source cannot be searched for this topic; its lack of returned records does not establish that no matching care information exists.",
            }
            return context

        monkeypatch.setattr(collaboration, "build_unified_lcr_context", include_unsearchable_source)

        response = client.post(
            "/api/v1/assistant/assist",
            headers={"Authorization": f"Bearer {token}"},
            json={
                "workflow": "living_care_record",
                "text": "Summarize the authorized Living Care Record and distinguish known information from uncertainty.",
            },
        )
        assert response.status_code == 200, response.text
        assert response.json()["written_to_lcr"] is False
        assert response.json()["review_required"] is True
        coverage = response.json()["lcr_context_coverage"]
        assert coverage["retrieval_scan_complete"] in {True, False}
        assert coverage["retrieval_projection_complete"] in {True, False}
        assert isinstance(coverage["sources"], dict)
        assert captured, "Qwen must receive the authorized LCR context"
        prompt = "\n".join(message.get("content", "") for message in captured[0])
        assert "Breakfast intake was lower than usual" in prompt
        assert "Canonical LCR source (assertions;" in prompt
        assert "legacy_optional" in prompt
        assert "cannot be searched for this topic" in prompt
        assert "PRIVATE_PEER_DOCUMENT_TEXT" not in prompt
        assert "peer-note.pdf" not in prompt
    finally:
        teardown()


def test_community_qwen_assist_is_disabled_and_does_not_call_model(monkeypatch):
    import app.api.collaboration as collaboration

    client, token, person_id, _, _, _ = setup_client(monkeypatch)
    try:
        calls = []
        monkeypatch.setattr(collaboration, "qwen_chat", lambda *args, **kwargs: calls.append(args) or "should not run")
        response = client.post(
            "/api/v1/assistant/assist",
            headers={"Authorization": f"Bearer {token}"},
            json={"workflow": "community", "text": "bedtime routine"},
        )
        assert response.status_code == 422, response.text
        assert calls == []
        events = client.get(f"/api/v1/events/{person_id}", headers={"Authorization": f"Bearer {token}"})
        assert events.status_code == 200
        assert events.json() == []
    finally:
        teardown()


def test_companion_greeting_uses_qwen_and_never_writes_greeting_to_lcr(monkeypatch):
    client, token, person_id, _, _, _ = setup_client(monkeypatch)
    try:
        import app.api.collaboration as collaboration

        calls = []
        monkeypatch.setattr(collaboration, "_ollama_url", lambda: ("http://private-ollama", "qwen2.5:1.5b"))
        def generated_reply(base, model, messages, options=None, audit_context=None):
            calls.append(messages)
            return "Hi, I'm SolenOS Companion. I'm here if you need help."
        monkeypatch.setattr(collaboration, "_ollama_chat", generated_reply)
        headers = {"Authorization": f"Bearer {token}"}
        response = client.post(
            "/api/v1/conversation/message",
            headers=headers,
            json={"person_id": person_id, "text": "hi"},
        )
        assert response.status_code == 200, response.text
        assert response.json()["ai_generated"] is True
        assert len(calls) == 1, "A greeting must be generated dynamically by Qwen without a canned second-pass response"
        events = client.get(f"/api/v1/events/{person_id}", headers=headers)
        assert events.status_code == 200
        assert events.json() == []
        assert response.json()["reply"] == "Hi, I'm SolenOS Companion. I'm here if you need help."
    finally:
        teardown()


def test_casual_greeting_is_rejected_before_situation_capture_writes(monkeypatch):
    client, token, person_id, caregiver_id, _, _ = setup_client(monkeypatch)
    try:
        response = client.post(
            "/api/situation",
            headers={"Authorization": f"Bearer {token}"},
            json={
                "person_id": person_id,
                "caregiver_id": caregiver_id,
                "raw_input": "hi",
                "documents": [],
            },
        )
        assert response.status_code == 422, response.text
        assert response.json()["detail"]["code"] == "conversation_only"
        db = TestingSessionLocal()
        assert db.query(CareEvent).filter_by(person_id=person_id).count() == 0
        assert db.query(Evidence).filter_by(person_id=person_id).count() == 0
        db.close()
    finally:
        teardown()



def test_share_intake_persists_across_requests_and_cannot_be_replayed(monkeypatch):
    client, _, _, _, _, _ = setup_client(monkeypatch)
    try:
        oversized = client.post(
            "/api/v1/share-intake",
            content=b" " * (8 * 1024 * 1024 + 1),
            headers={
                "content-type": "application/json",
                "content-length": str(8 * 1024 * 1024 + 1),
            },
        )
        assert oversized.status_code == 413, oversized.text

        original = b"shared-care-document"
        encoded = base64.b64encode(original).decode("ascii")
        created = client.post("/api/v1/share-intake", json={
            "title": "Shared care note",
            "text": "Follow-up is scheduled.",
            "url": "https://example.org/care-note",
            "files": [{
                "name": "care-note.txt",
                "mimeType": "text/plain",
                "base64": encoded,
            }],
        })
        assert created.status_code == 201, created.text
        share_id = created.json()["id"]
        assert len(share_id) >= 40

        claimed = client.get(f"/api/v1/share-intake/{share_id}")
        assert claimed.status_code == 200, claimed.text
        assert claimed.json()["text"] == "Follow-up is scheduled."
        assert claimed.json()["files"][0]["base64"] == encoded

        replay = client.get(f"/api/v1/share-intake/{share_id}")
        assert replay.status_code == 404
    finally:
        teardown()



def test_upload_preserves_medication_photo_default_and_accepts_word_documents(monkeypatch):
    client, token, person_id, caregiver_id, _, _ = setup_client(monkeypatch)
    headers = {"Authorization": f"Bearer {token}"}
    try:
        oversized_request = client.post(
            "/api/v1/upload",
            content=b"x" * (12 * 1024 * 1024 + 1),
            headers={
                **headers,
                "content-type": "multipart/form-data; boundary=solenos-limit-test",
                "content-length": str(12 * 1024 * 1024 + 1),
            },
        )
        assert oversized_request.status_code == 413, oversized_request.text

        png_bytes = b"\x89PNG\r\n\x1a\n" + b"medication image bytes"
        medication_form = {
            "person_id": person_id,
            "caregiver_id": caregiver_id,
            "ingestion_key": "medication-photo-upload-retry-001",
        }
        medication = client.post(
            "/api/v1/upload",
            headers=headers,
            data=medication_form,
            files={"file": ("medication.png", png_bytes, "image/png")},
        )
        assert medication.status_code == 201, medication.text
        medication_id = medication.json()["evidence_id"]
        medication_replay = client.post(
            "/api/v1/upload",
            headers=headers,
            data=medication_form,
            files={"file": ("medication.png", png_bytes, "image/png")},
        )
        assert medication_replay.status_code == 201, medication_replay.text
        assert medication_replay.json()["evidence_id"] == medication_id
        assert medication_replay.json()["idempotent_replay"] is True
        changed_medication = client.post(
            "/api/v1/upload",
            headers=headers,
            data=medication_form,
            files={"file": ("medication.png", png_bytes + b" changed", "image/png")},
        )
        assert changed_medication.status_code == 409, changed_medication.text

        disguised_docx = client.post(
            "/api/v1/upload",
            headers=headers,
            data={
                "person_id": person_id,
                "caregiver_id": caregiver_id,
                "evidence_type": "document",
            },
            files={"file": ("discharge.docx", b"not a zip-based Word document", "application/octet-stream")},
        )
        assert disguised_docx.status_code == 422, disguised_docx.text

        docx_bytes = b"PK\x03\x04" + b"minimal docx fixture"
        document = client.post(
            "/api/v1/upload",
            headers=headers,
            data={
                "person_id": person_id,
                "caregiver_id": caregiver_id,
                "evidence_type": "document",
                "extracted_text": "Discharge note source text",
            },
            files={"file": (
                "discharge.docx",
                docx_bytes,
                "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            )},
        )
        assert document.status_code == 201, document.text
        document_id = document.json()["evidence_id"]

        db = TestingSessionLocal()
        try:
            assert db.query(Evidence).filter_by(id=medication_id).one().type == "medication_photo"
            assert db.query(Evidence).filter_by(id=document_id).one().type == "document"
            assert db.query(Evidence).filter_by(person_id=person_id).count() == 2, "retrying the same medication photo must not create another evidence row"
        finally:
            db.close()

        downloaded = client.get(f"/api/v1/upload/{document_id}", headers=headers)
        assert downloaded.status_code == 200
        assert downloaded.content == docx_bytes

        # A stored blob whose bytes no longer match its recorded digest/size must
        # not be served as if it were the original care document.
        from app.models.collaboration import EvidenceUpload
        db = TestingSessionLocal()
        try:
            blob = db.query(EvidenceUpload).filter_by(evidence_id=document_id).one()
            blob.content = b"corrupted stored bytes"
            db.commit()
        finally:
            db.close()

        corrupted_download = client.get(f"/api/v1/upload/{document_id}", headers=headers)
        assert corrupted_download.status_code == 500, corrupted_download.text
        assert "integrity" in corrupted_download.json()["detail"].lower()
    finally:
        teardown()



def test_companion_rejects_unrequested_saba_in_any_reply_without_saving(monkeypatch):
    client, token, person_id, _, _, _ = setup_client(monkeypatch)
    try:
        import app.api.collaboration as collaboration

        monkeypatch.setattr(collaboration, "_ollama_url", lambda: ("http://private-ollama", "qwen2.5:1.5b"))
        monkeypatch.setattr(
            collaboration,
            "_ollama_chat",
            lambda base, model, messages, options=None, audit_context=None: "Saba, saba. I can help organize the appointment details.",
        )
        response = client.post(
            "/api/v1/conversation/message",
            headers={"Authorization": f"Bearer {token}"},
            json={"person_id": person_id, "text": "Help me prepare questions for the appointment."},
        )
        assert response.status_code == 503, response.text
        assert "clear" in response.json()["detail"].lower()

        db = TestingSessionLocal()
        assert db.query(ConversationMessage).count() == 0
        db.close()
    finally:
        teardown()


def test_read_only_qwen_assist_rejects_unrequested_saba_without_lcr_write(monkeypatch):
    client, token, person_id, _, _, _ = setup_client(monkeypatch)
    try:
        import app.api.collaboration as collaboration

        monkeypatch.setattr(
            collaboration,
            "qwen_chat",
            lambda messages, **kwargs: "Saba is the key thing to remember. Saba, saba.",
        )
        headers = {"Authorization": f"Bearer {token}"}
        before = client.get(f"/api/v1/events/{person_id}", headers=headers)
        assert before.status_code == 200, before.text
        before_ids = {row["id"] for row in before.json()}

        response = client.post(
            "/api/v1/assistant/assist",
            headers=headers,
            json={"workflow": "appointment", "text": "Help organize my appointment questions."},
        )
        assert response.status_code == 503, response.text

        after = client.get(f"/api/v1/events/{person_id}", headers=headers)
        assert after.status_code == 200, after.text
        assert {row["id"] for row in after.json()} == before_ids
    finally:
        teardown()



def test_qwen_status_is_public_health_and_assist_is_session_scoped(monkeypatch):
    client, token, person_id, _, _, _ = setup_client(monkeypatch)
    try:
        import app.api.collaboration as collaboration

        monkeypatch.setattr(collaboration, "qwen_runtime_status", lambda: {
            "available": True,
            "model": "qwen2.5:1.5b",
            "provider": "local_ollama",
            "inference_api": "ollama_native_http",
            "hosted_inference_api": False,
            "runtime": "bundled_railway_sidecar",
        })
        monkeypatch.setattr(
            collaboration,
            "qwen_chat",
            lambda messages, **kwargs: "I can help organize the available appointment details and identify unanswered questions.",
        )
        headers = {"Authorization": f"Bearer {token}"}
        db = TestingSessionLocal()
        persons_before = db.query(Person).count()
        caregivers_before = db.query(Caregiver).count()
        db.close()

        # Runtime health is infrastructure-only and must not mint a synthetic care record.
        status = client.get("/api/v1/assistant/status")
        assert status.status_code == 200, status.text
        assert status.json()["provider"] == "local_ollama"
        assert status.json()["hosted_inference_api"] is False

        db = TestingSessionLocal()
        assert db.query(Person).count() == persons_before
        assert db.query(Caregiver).count() == caregivers_before
        db.close()

        assist = client.post("/api/v1/assistant/assist", headers=headers, json={
            "workflow": "appointment",
            "text": "Help organize the appointment details and questions.",
        })
        assert assist.status_code == 200, assist.text
        assert assist.json()["written_to_lcr"] is False
        assert assist.json()["authority"] == "solenos_care_record_and_caregiver"

        db = TestingSessionLocal()
        assert db.query(CareEvent).filter_by(person_id=person_id).count() == 0
        db.close()
    finally:
        teardown()



def test_qwen_assist_uses_local_model_to_repair_unclear_draft_without_canned_fallback(monkeypatch):
    client, token, person_id, _, _, _ = setup_client(monkeypatch)
    try:
        import app.api.collaboration as collaboration

        replies = iter([
            "Saba, saba. I can help organize this.",
            "I can help prepare the handoff. What changed since the last update, and what does the next caregiver need to know?",
        ])
        calls = []
        def qwen_chat(messages, **kwargs):
            calls.append(messages)
            return next(replies)

        monkeypatch.setattr(collaboration, "qwen_chat", qwen_chat)
        headers = {"Authorization": f"Bearer {token}"}
        response = client.post(
            "/api/v1/assistant/assist",
            headers=headers,
            json={"workflow": "handoff", "text": "Help me organize the handoff."},
        )
        assert response.status_code == 200, response.text
        assert len(calls) == 2
        assert response.json()["reply"] == "I can help prepare the handoff. What changed since the last update, and what does the next caregiver need to know?"
        assert response.json()["ai_generated"] is True
        assert response.json()["written_to_lcr"] is False
        db = TestingSessionLocal()
        assert db.query(CareEvent).filter_by(person_id=person_id).count() == 0
        db.close()
    finally:
        teardown()



def test_qwen_gateway_bounds_context_and_keeps_model_loaded(monkeypatch):
    import json
    from app.services import qwen_gateway

    captured = {}

    class FakeResponse:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def read(self):
            return json.dumps({"message": {"content": "A real generated reply."}}).encode("utf-8")

    def fake_urlopen(request, timeout):
        captured["url"] = request.full_url
        captured["timeout"] = timeout
        captured["payload"] = json.loads(request.data.decode("utf-8"))
        return FakeResponse()

    monkeypatch.setenv("OLLAMA_BASE_URL", "http://ollama:11434")
    monkeypatch.setenv("OLLAMA_MODEL", "qwen2.5:1.5b")
    monkeypatch.delenv("RAILWAY_ENVIRONMENT_NAME", raising=False)
    monkeypatch.delenv("RAILWAY_ENVIRONMENT", raising=False)
    monkeypatch.delenv("APP_ENV", raising=False)
    monkeypatch.setattr(qwen_gateway.urllib.request, "urlopen", fake_urlopen)

    reply = qwen_gateway.qwen_chat(
        [{"role": "user", "content": "hi"}],
        options={"temperature": 0},
    )

    assert reply == "A real generated reply."
    assert captured["url"] == "http://ollama:11434/api/chat"
    assert captured["payload"]["model"] == "qwen2.5:1.5b"
    assert captured["payload"]["keep_alive"] == "30m"
    assert captured["payload"]["options"]["num_ctx"] == 4096
    assert captured["payload"]["options"]["num_predict"] == 96
    assert captured["payload"]["options"]["num_thread"] == 2
    assert captured["payload"]["options"]["temperature"] == 0


def test_persistent_in_app_reminders_are_scoped_and_do_not_claim_delivery(monkeypatch):
    client, token, person_id, caregiver_id, other_token, other_person_id = setup_client(monkeypatch)
    auth = {"Authorization": f"Bearer {token}"}
    other_auth = {"Authorization": f"Bearer {other_token}"}
    due_at = "2030-01-01T12:00:00+00:00"
    try:
        created = client.post(
            "/api/v1/reminders",
            headers=auth,
            json={
                "person_id": person_id,
                "title": "Review the appointment questions",
                "note": "Confirm which questions still need an answer.",
                "due_at": due_at,
            },
        )
        assert created.status_code == 201, created.text
        reminder = created.json()
        reminder_id = reminder["id"]
        assert reminder["status"] == "open"
        assert reminder["delivery_mode"] == "in_app_notification_feed"
        assert reminder["notification_delivery_status"] == "not_created"
        assert reminder["created_by_caregiver_id"] == caregiver_id
        assert reminder["due_at"].endswith(("Z", "+00:00")), reminder["due_at"]

        listed = client.get(f"/api/v1/reminders/{person_id}", headers=auth)
        assert listed.status_code == 200, listed.text
        assert any(item["id"] == reminder_id for item in listed.json())

        own_other_list = client.get(f"/api/v1/reminders/{other_person_id}", headers=other_auth)
        assert own_other_list.status_code == 200, own_other_list.text
        assert own_other_list.json() == []
        foreign_list = client.get(f"/api/v1/reminders/{person_id}", headers=other_auth)
        assert foreign_list.status_code == 403, foreign_list.text
        foreign_complete = client.patch(
            f"/api/v1/reminders/{reminder_id}/complete",
            headers=other_auth,
            json={},
        )
        assert foreign_complete.status_code == 404, foreign_complete.text

        completed = client.patch(
            f"/api/v1/reminders/{reminder_id}/complete",
            headers=auth,
            json={"completion_note": "Questions reviewed."},
        )
        assert completed.status_code == 200, completed.text
        assert completed.json()["status"] == "completed"
        assert completed.json()["completed_by_caregiver_id"] == caregiver_id
        assert completed.json()["completion_note"] == "Questions reviewed."
        assert completed.json()["notification_delivery_status"] == "not_created"

        cannot_cancel_completed = client.patch(
            f"/api/v1/reminders/{reminder_id}/cancel",
            headers=auth,
        )
        assert cannot_cancel_completed.status_code == 409, cannot_cancel_completed.text

        cancelled_create = client.post(
            "/api/v1/reminders",
            headers=auth,
            json={"person_id": person_id, "title": "Check transport", "due_at": due_at},
        )
        assert cancelled_create.status_code == 201, cancelled_create.text
        cancelled_id = cancelled_create.json()["id"]
        cancelled = client.patch(f"/api/v1/reminders/{cancelled_id}/cancel", headers=auth)
        assert cancelled.status_code == 200, cancelled.text
        assert cancelled.json()["status"] == "cancelled"
        assert cancelled.json()["cancelled_by_caregiver_id"] == caregiver_id
        cannot_complete_cancelled = client.patch(
            f"/api/v1/reminders/{cancelled_id}/complete",
            headers=auth,
            json={},
        )
        assert cannot_complete_cancelled.status_code == 409, cannot_complete_cancelled.text

        naive_due_date = client.post(
            "/api/v1/reminders",
            headers=auth,
            json={"person_id": person_id, "title": "Ambiguous time", "due_at": "2030-01-01T12:00:00"},
        )
        assert naive_due_date.status_code == 422, naive_due_date.text
    finally:
        teardown()


def test_qwen_grounding_guard_does_not_upgrade_scheduled_appointment_to_confirmed():
    from app.api.collaboration import _contains_unsupported_care_claim

    scheduled_source = (
        "Recorded appointment [appt-1]: Neurology review; status=scheduled; "
        "scheduled=2026-11-06T10:00:00+00:00"
    )
    assert _contains_unsupported_care_claim(
        "Your scheduled neurology review on November 6 is confirmed.",
        scheduled_source,
    )
    assert not _contains_unsupported_care_claim(
        "Your neurology review is listed as scheduled for November 6.",
        scheduled_source,
    )

    confirmed_source = (
        "Recorded appointment [appt-2]: Neurology review; status=confirmed; "
        "scheduled=2026-11-06T10:00:00+00:00"
    )
    assert not _contains_unsupported_care_claim(
        "Your neurology review is confirmed for November 6.",
        confirmed_source,
    )


def test_qwen_grounding_guard_rejects_unsupported_care_status_claims():
    from app.api.collaboration import _contains_unsupported_care_claim

    assert _contains_unsupported_care_claim(
        "The clinician reported that the patient had a positive response to the treatment.",
        "The appointment is over, but I have not provided what the clinician said.",
    )
    assert _contains_unsupported_care_claim(
        "Follow-up appointment scheduled in six weeks.",
        "Follow-up appointment requested in six weeks.",
    )
    assert not _contains_unsupported_care_claim(
        "The appointment was scheduled for Monday.",
        "The appointment was scheduled for Monday.",
    )


def test_qwen_account_recovery_fails_closed_on_credential_solicitation_without_lcr_write(monkeypatch):
    import app.api.collaboration as collaboration

    client, token, person_id, _, _, _ = setup_client(monkeypatch)
    try:
        generated = []
        unsafe_reply = "Please provide the user's account details or a verification code to proceed."

        def qwen_response(messages, **kwargs):
            generated.append(messages)
            return unsafe_reply

        monkeypatch.setattr(collaboration, "qwen_chat", qwen_response)
        headers = {"Authorization": f"Bearer {token}"}
        before = client.get(f"/api/v1/events/{person_id}", headers=headers)
        assert before.status_code == 200, before.text

        response = client.post(
            "/api/v1/assistant/assist",
            headers=headers,
            json={
                "workflow": "account_recovery",
                "text": "I cannot access my account. No authoritative account recovery state is available.",
            },
        )
        assert response.status_code == 503, response.text
        assert "grounded" in response.json()["detail"].lower()
        assert len(generated) == 2, "Unsafe credential solicitation should get one repair attempt then fail closed."

        after = client.get(f"/api/v1/events/{person_id}", headers=headers)
        assert after.status_code == 200, after.text
        assert after.json() == before.json(), "Rejected Qwen output must not write to the Living Care Record."
    finally:
        teardown()


def test_qwen_support_fails_closed_after_repeated_unsupported_clinical_claim(monkeypatch):
    import app.api.collaboration as collaboration

    client, token, person_id, _, _, _ = setup_client(monkeypatch)
    try:
        generated = []
        hallucinated = "The clinician reported that the patient had a positive response to the treatment."

        def qwen_response(messages, **kwargs):
            generated.append(messages)
            return hallucinated

        monkeypatch.setattr(collaboration, "qwen_chat", qwen_response)
        before = client.get(f"/api/v1/events/{person_id}", headers={"Authorization": f"Bearer {token}"})
        assert before.status_code == 200, before.text

        response = client.post(
            "/api/v1/assistant/assist",
            headers={"Authorization": f"Bearer {token}"},
            json={
                "workflow": "after_appointment",
                "text": "The appointment is over, but I have not provided what the clinician said.",
            },
        )
        assert response.status_code == 503, response.text
        assert "grounded" in response.json()["detail"].lower()
        assert len(generated) == 2, "Unsupported output should receive one repair attempt, then fail closed."

        after = client.get(f"/api/v1/events/{person_id}", headers={"Authorization": f"Bearer {token}"})
        assert after.status_code == 200, after.text
        assert after.json() == before.json(), "Qwen assistance must not write to the Living Care Record."
    finally:
        teardown()


def test_qwen_grounding_guard_rejects_credential_requests_and_unsupported_system_state():
    from app.api.collaboration import _contains_unsupported_care_claim

    assert _contains_unsupported_care_claim(
        "Please provide the user's account details or a verification code to proceed.",
        "The user cannot access their account. No verification or account status is supplied.",
    )
    assert _contains_unsupported_care_claim(
        "Yes, an archived note is still retained.",
        "The user asks whether an archived note is still retained. No current record state is supplied.",
    )
    assert _contains_unsupported_care_claim(
        "The Qwen system is unavailable. Please try again later.",
        "A prior assistant request failed once. No current service status is supplied.",
    )
    assert _contains_unsupported_care_claim(
        "No reminder was delivered. Please check the delivery status of the reminder.",
        "The caregiver asks how to check whether a reminder was delivered. No reminder record or delivery receipt is available in this request.",
    )
    assert not _contains_unsupported_care_claim(
        "The current account status was not supplied. Use the official recovery process.",
        "The user cannot access their account. No verification or account status is supplied.",
    )
    assert _contains_unsupported_care_claim(
        "No breakfast intake reported today.",
        "The only supplied information is a note from today about breakfast intake.",
    )
    assert _contains_unsupported_care_claim(
        "Professional-reported information.",
        "The caregiver reports dizziness this morning. No professional note is supplied.",
    )


def test_qwen_grounding_guard_rejects_unsupported_dementia_inference_and_handoff_assignment():
    from app.api.collaboration import _contains_unsupported_care_claim

    assert _contains_unsupported_care_claim(
        "Repeated questions can be a sign of dementia.",
        "My father asked the same question several times today.",
    )
    assert _contains_unsupported_care_claim(
        "Lunch is unconfirmed. Handoff to the caregiver.",
        "Lunch not yet confirmed.",
    )
    assert not _contains_unsupported_care_claim(
        "The caregiver reported a dementia diagnosis.",
        "The caregiver reported a dementia diagnosis.",
    )


def test_qwen_grounding_guard_rejects_invented_first_person_community_experience():
    from app.api.collaboration import _contains_unsupported_care_claim

    source = (
        "I feel exhausted because my father asks the same question several times each morning. "
        "I would like to hear what helped other caregivers."
    )
    assert _contains_unsupported_care_claim(
        "I've found that a few strategies can help. These methods have made my day more manageable.",
        source,
    )
    assert not _contains_unsupported_care_claim(
        "I feel exhausted because my father asks the same question several times each morning.",
        source,
    )


def test_qwen_community_experience_is_disabled_without_inference_or_lcr_write(monkeypatch):
    import app.api.collaboration as collaboration

    client, token, person_id, _, _, _ = setup_client(monkeypatch)
    try:
        generated = []
        monkeypatch.setattr(collaboration, "qwen_chat", lambda *args, **kwargs: generated.append(args) or "not called")
        headers = {"Authorization": f"Bearer {token}"}
        before = client.get(f"/api/v1/events/{person_id}", headers=headers)
        assert before.status_code == 200, before.text
        response = client.post(
            "/api/v1/assistant/assist",
            headers=headers,
            json={
                "workflow": "community",
                "text": "I feel exhausted and want to hear other caregivers' experiences.",
            },
        )
        assert response.status_code == 422, response.text
        assert generated == []
        after = client.get(f"/api/v1/events/{person_id}", headers=headers)
        assert after.status_code == 200, after.text
        assert after.json() == before.json()
    finally:
        teardown()



def test_request_body_limit_rejects_chunked_share_intake_without_content_length():
    import asyncio
    from app.main import RequestBodySizeLimitMiddleware

    statuses = []

    async def downstream(scope, receive, send):
        raise AssertionError("oversized request must be rejected before downstream parsing")

    middleware = RequestBodySizeLimitMiddleware(downstream)
    scope = {
        "type": "http",
        "method": "POST",
        "path": "/api/v1/share-intake",
        "headers": [(b"content-type", b"application/json")],
    }
    emitted = False

    async def receive():
        nonlocal emitted
        if not emitted:
            emitted = True
            return {
                "type": "http.request",
                "body": b"x" * (8 * 1024 * 1024 + 1),
                "more_body": False,
            }
        return {"type": "http.disconnect"}

    async def send(message):
        if message["type"] == "http.response.start":
            statuses.append(message["status"])

    asyncio.run(middleware(scope, receive, send))
    assert statuses == [413]

def test_email_uploads_validate_format_and_outlook_compound_signature(monkeypatch):
    client, token, person_id, caregiver_id, _, _ = setup_client(monkeypatch)
    headers = {"Authorization": f"Bearer {token}"}
    data = {"person_id": person_id, "caregiver_id": caregiver_id, "evidence_type": "document"}
    try:
        fake_eml = client.post(
            "/api/v1/upload",
            headers=headers,
            data=data,
            files={"file": ("care-note.eml", b"just arbitrary bytes", "application/octet-stream")},
        )
        assert fake_eml.status_code == 422, fake_eml.text

        valid_eml_bytes = b"From: caregiver@example.test\r\nSubject: Appointment update\r\n\r\nFollow-up requested.\r\n"
        eml = client.post(
            "/api/v1/upload",
            headers=headers,
            data=data,
            files={"file": ("care-note.eml", valid_eml_bytes, "application/octet-stream")},
        )
        assert eml.status_code == 201, eml.text
        assert eml.json()["mime_type"] == "message/rfc822"

        fake_msg = client.post(
            "/api/v1/upload",
            headers=headers,
            data=data,
            files={"file": ("outlook-note.msg", b"not an Outlook compound file", "application/vnd.ms-outlook")},
        )
        assert fake_msg.status_code == 422, fake_msg.text

        # Outlook .msg files use the OLE Compound File Binary signature.
        msg_bytes = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"minimal fixture"
        msg = client.post(
            "/api/v1/upload",
            headers=headers,
            data=data,
            files={"file": ("outlook-note.msg", msg_bytes, "application/octet-stream")},
        )
        assert msg.status_code == 201, msg.text
        assert msg.json()["mime_type"] == "application/vnd.ms-outlook"
    finally:
        teardown()



def test_uncertainty_analysis_rejects_cross_person_scope_and_duplicate_evidence(monkeypatch):
    client, token, person_id, _, _, other_person_id = setup_client(monkeypatch)
    auth = {"Authorization": f"Bearer {token}"}
    try:
        foreign = client.post(
            "/api/v1/uncertainty/analyze",
            headers=auth,
            json={
                "person_id": other_person_id,
                "subject_type": "care_record",
                "subject_id": "current",
                "field": "care_status",
                "claim": "The current care status is unknown.",
                "task": "summarize",
                "evidence_ids": [],
                "required_fields": [],
                "conflict_ids": [],
            },
        )
        assert foreign.status_code == 403, foreign.text

        duplicate = client.post(
            "/api/v1/uncertainty/analyze",
            headers=auth,
            json={
                "person_id": person_id,
                "subject_type": "care_record",
                "subject_id": "current",
                "field": "care_status",
                "claim": "The current care status is unknown.",
                "task": "summarize",
                "evidence_ids": ["same-id", "same-id"],
                "required_fields": [],
                "conflict_ids": [],
            },
        )
        assert duplicate.status_code == 422, duplicate.text
        assert "Duplicate evidence IDs" in duplicate.text

        baseline_not_in_evidence = client.post(
            "/api/v1/uncertainty/analyze",
            headers=auth,
            json={
                "person_id": person_id,
                "subject_type": "care_record",
                "subject_id": "current",
                "field": "care_status",
                "claim": "Care status may have changed.",
                "task": "identify_change",
                "evidence_ids": [],
                "baseline_evidence_ids": ["not-requested"],
                "required_fields": [],
                "conflict_ids": [],
            },
        )
        assert baseline_not_in_evidence.status_code == 422, baseline_not_in_evidence.text
        assert "must also be included in evidence_ids" in baseline_not_in_evidence.text

        assessment = client.post(
            "/api/v1/uncertainty/analyze",
            headers=auth,
            json={
                "person_id": person_id,
                "subject_type": "care_record",
                "subject_id": "current",
                "field": "appointment_outcome",
                "claim": "The appointment outcome is not recorded.",
                "task": "summarize",
                "evidence_ids": [],
                "baseline_evidence_ids": [],
                "required_fields": ["appointment_outcome"],
                "conflict_ids": [],
            },
        )
        assert assessment.status_code == 200, assessment.text
        assessment_body = assessment.json()
        assessment_id = assessment_body["assessment_id"]
        assert assessment_body["analysis"]["clarification_questions"] == []
        assert assessment_body["analysis"]["clarification_candidate_status"] == "not_assessed_not_caregiver_work"
        assert assessment_body["analysis"]["internal_clarification_candidates"], (
            "The uncertainty assessment must retain candidate wording internally."
        )
        questions = client.get(
            f"/api/v1/uncertainty/questions/{person_id}?status=open",
            headers=auth,
        )
        assert questions.status_code == 200, questions.text
        linked_questions = [
            question for question in questions.json()
            if question["subject_id"] == "current"
            and any(
                isinstance(link, dict) and link.get("assessment_id") == assessment_id
                for link in (question.get("context") or [])
            )
        ]
        assert linked_questions == [], (
            "An unassessed model-generated question must not become caregiver work."
        )
    finally:
        teardown()


def test_record_reference_guard_does_not_treat_plain_language_as_identifier():
    from app.api.collaboration import _contains_unsupported_record_reference

    plain_language = "No handoff details were supplied; share the notes to organize."
    assert not _contains_unsupported_record_reference(plain_language, "No matching recorded context was found.")
    assert _contains_unsupported_record_reference("The source is evidence-abc123.", "")

def test_qwen_grounding_guard_allows_supportive_recommendations_but_blocks_medical_orders():
    from app.api.collaboration import _contains_unsupported_care_claim

    assert not _contains_unsupported_care_claim(
        "The recommended next step is to pause and focus on one thing.",
        "",
    )
    assert not _contains_unsupported_care_claim(
        "I recommend taking a moment to rest if you can.",
        "",
    )
    assert _contains_unsupported_care_claim(
        "The clinician recommended a medication change.",
        "The caregiver did not report a medication change.",
    )
    assert _contains_unsupported_care_claim(
        "The doctor prescribed a medication.",
        "No prescription information was provided.",
    )
    assert _contains_unsupported_care_claim(
        "The doctor ordered a scan.",
        "No scan or imaging order was recorded.",
    )
    assert _contains_unsupported_care_claim(
        "Mum was diagnosed with dementia.",
        "No diagnosis was supplied.",
    )


def test_delta_freshness_tracks_real_orm_updates_to_baselines_changes_and_situations(monkeypatch):
    """The ORM revision listener, not hand-inserted audit fixtures, invalidates Delta."""
    from app.core.change_enums import (
        BaselineConfidence, BaselineType, ChangeDirection, ChangeType,
        SituationState, SituationType,
    )
    from app.models.change import Baseline, Change, Situation
    from app.models.observation_coverage import ObservationCoverage

    client, token, person_id, caregiver_id, _, _ = setup_client(monkeypatch)
    reviewed_at = datetime.now(timezone.utc) - timedelta(minutes=10)
    ids = {
        "baseline": "orm-baseline-delta-freshness",
        "change": "orm-change-delta-freshness",
        "situation": "orm-situation-delta-freshness",
        "run": "orm-delta-freshness-run",
    }
    try:
        with TestingSessionLocal() as db:
            baseline = Baseline(
                id=ids["baseline"], person_id=person_id,
                subject_type="person", subject_id=person_id,
                baseline_type=BaselineType.PERSONAL_HISTORICAL,
                window_start=reviewed_at - timedelta(days=30),
                window_end=reviewed_at - timedelta(days=1),
                event_count=3, confidence=BaselineConfidence.MODERATE,
                is_stable=True, evidence_ids=[],
            )
            change = Change(
                id=ids["change"], person_id=person_id,
                subject_type="mobility", subject_id="mobility",
                change_type=ChangeType.INCREASE,
                change_direction=ChangeDirection.INCREASING,
                evidence_ids=[], is_active=True,
            )
            situation = Situation(
                id=ids["situation"], person_id=person_id,
                situation_type=SituationType.UNKNOWN,
                state=SituationState.ACTIVE,
                title="Recorded situation fixture",
                signal_ids=[], signal_types=[],
                temporal_start=reviewed_at - timedelta(days=2),
                temporal_end=reviewed_at - timedelta(days=1),
            )
            db.add_all([baseline, change, situation])
            db.commit()

            db.add(CareDeltaRun(
                id=ids["run"], person_id=person_id,
                source="Caregiver report", event_date=reviewed_at,
                evidence_ids=[], delta_json=json.dumps({"computed_changes": []}),
                model_name="orm-freshness-regression",
                created_by_caregiver_id=caregiver_id,
                created_at=reviewed_at,
            ))
            db.commit()

            baseline.state_value = "updated baseline"
            baseline.coverage_status = "covered"
            change.confirmation_status = "resolved"
            change.is_active = False
            situation.state = SituationState.RESOLVED
            db.add(ObservationCoverage(
                person_id=person_id,
                subject_type="mobility",
                window_start=reviewed_at - timedelta(days=42),
                window_end=datetime.now(timezone.utc),
                coverage_status="covered",
                source_evidence_ids=[],
                rationale="The caregiver explicitly documented the observation interval.",
                recorded_by_caregiver_id=caregiver_id,
            ))
            db.commit()

            coverage_revisions = db.query(CareStateRevision).filter(
                CareStateRevision.person_id == person_id,
                CareStateRevision.target_type == "observation_coverage",
            ).all()
            assert len(coverage_revisions) == 1

            revisions = db.query(CareStateRevision).filter(
                CareStateRevision.person_id == person_id,
                CareStateRevision.target_type.in_(("baselines", "changes", "situations")),
                CareStateRevision.target_id.in_((ids["baseline"], ids["change"], ids["situation"])),
            ).all()
            assert len(revisions) == 6
            assert {
                (row.target_type, row.change_kind)
                for row in revisions
            } == {
                ("baselines", "created"), ("baselines", "updated"),
                ("changes", "created"), ("changes", "updated"),
                ("situations", "created"), ("situations", "updated"),
            }

        response = client.get(
            f"/api/v1/care-delta/runs/{person_id}",
            headers={"Authorization": f"Bearer {token}"},
        )
        assert response.status_code == 200, response.text
        run = next(item for item in response.json() if item["id"] == ids["run"])
        assert run["source_freshness"]["status"] == "stale", run
        assert run["source_freshness"]["changed_context_count"] >= 4, run
        assert "care_record_context_changed_after_review" in run["source_freshness"]["reasons"]
    finally:
        teardown()


def test_lcr_assist_anchors_the_newly_saved_event_beyond_recent_limit(monkeypatch):
    client, token, person_id, caregiver_id, _, _ = setup_client(monkeypatch)
    try:
        import app.api.collaboration as collaboration

        captured = []
        monkeypatch.setattr(
            collaboration,
            "qwen_chat",
            lambda messages, **kwargs: captured.append(messages) or "The saved update can be compared with earlier care information.",
        )
        now = datetime.now(timezone.utc)
        anchor_id = "lcr-assist-anchor-event"
        db = TestingSessionLocal()
        try:
            db.add(CareEvent(
                id=anchor_id,
                person_id=person_id,
                event_type="structured_daily_capture",
                status="recorded",
                occurred_at=now - timedelta(days=30),
                title="Newly saved caregiver update",
                description="ANCHOR_EVENT_SOURCE_TEXT: breakfast intake was lower today.",
                created_by_caregiver_id=caregiver_id,
            ))
            db.add_all([
                CareEvent(
                    id=f"lcr-assist-recent-{index}",
                    person_id=person_id,
                    event_type="structured_daily_capture",
                    status="recorded",
                    occurred_at=now - timedelta(minutes=index),
                    title=f"Recent care update {index}",
                    description=f"Recent unrelated care detail {index}.",
                    created_by_caregiver_id=caregiver_id,
                )
                for index in range(10)
            ])
            db.commit()
        finally:
            db.close()

        response = client.post(
            "/api/v1/assistant/assist",
            headers={"Authorization": f"Bearer {token}"},
            json={
                "workflow": "living_care_record",
                "source_event_id": anchor_id,
                "text": "Put this newly saved caregiver update in context.",
            },
        )
        assert response.status_code == 200, response.text
        assert anchor_id in response.json()["source_event_ids"]
        assert captured
        prompt = captured[0][0]["content"]
        assert "ANCHOR_EVENT_SOURCE_TEXT: breakfast intake was lower today." in prompt

        wrong_workflow = client.post(
            "/api/v1/assistant/assist",
            headers={"Authorization": f"Bearer {token}"},
            json={
                "workflow": "medication_day",
                "source_event_id": anchor_id,
                "text": "Check medication information.",
            },
        )
        assert wrong_workflow.status_code == 422, wrong_workflow.text
        assert len(captured) == 1, "a rejected cross-workflow event anchor must not invoke the model"
    finally:
        teardown()



def test_qwen_support_assist_repairs_overlength_document_explanation(monkeypatch):
    client, token, person_id, _, _, _ = setup_client(monkeypatch)
    try:
        import app.api.collaboration as collaboration

        calls = []

        def fake_qwen(messages, **kwargs):
            calls.append((messages, kwargs))
            if len(calls) == 1:
                return "document detail " * 100
            return "Please share the document text so I can explain what it says."

        monkeypatch.setattr(collaboration, "qwen_chat", fake_qwen)
        response = client.post(
            "/api/v1/assistant/assist",
            headers={"Authorization": f"Bearer {token}"},
            json={"workflow": "document", "text": "Explain this uploaded document."},
        )
        assert response.status_code == 200, response.text
        assert len(calls) == 2
        assert "Target 100 words; hard maximum 180 words." in calls[0][0][0]["content"]
        assert "Target 100 words; hard maximum 180 words." in calls[1][0][0]["content"]
        assert calls[0][1]["options"]["num_predict"] == 384
        assert calls[1][1]["options"]["num_predict"] == 384
        assert "Revise the draft into a clear, natural, accessible response." in calls[1][0][0]["content"]
        assert response.json()["reply"] == "Please share the document text so I can explain what it says."
        assert response.json()["written_to_lcr"] is False
        assert response.json()["dementia_knowledge"] == {
            "status": "not_included",
            "item_ids": [],
            "source_revision_ids": [],
        }
    finally:
        teardown()



def test_emergency_readiness_does_not_apply_empty_context_copy_over_an_active_emergency(monkeypatch):
    client, token, _, _, _, _ = setup_client(monkeypatch)
    try:
        import app.api.collaboration as collaboration

        captured = {}

        def fake_qwen(messages, **kwargs):
            captured["messages"] = messages
            captured["options"] = kwargs["options"]
            return "Call local emergency services now."

        monkeypatch.setattr(collaboration, "qwen_chat", fake_qwen)
        response = client.post(
            "/api/v1/assistant/assist",
            headers={"Authorization": f"Bearer {token}"},
            json={"workflow": "emergency_readiness", "text": "Mum is not breathing."},
        )
        assert response.status_code == 200, response.text
        prompt = captured["messages"][0]["content"]
        assert "If immediate danger is described, direct the caregiver to local emergency services." in prompt
        assert "empty-context emergency-readiness request" not in prompt
        assert "situation-dependent length" in prompt
        assert captured["options"]["num_predict"] == 1024
        assert response.json()["reply"] == "Call local emergency services now."
    finally:
        teardown()

def test_qwen_support_workflow_marks_corrected_event_as_historical(monkeypatch):
    client, token, person_id, caregiver_id, _, _ = setup_client(monkeypatch)
    try:
        import app.api.collaboration as collaboration

        event_id = "support-corrected-event"
        correction_id = "support-event-correction"
        with TestingSessionLocal() as db:
            db.add(CareEvent(
                id=event_id, person_id=person_id,
                event_type="observation", status="recorded",
                occurred_at=datetime.now(timezone.utc) - timedelta(hours=2),
                title="Medication was given",
                description="Caregiver reported that the medicine was given.",
                evidence_ids=[], created_by_caregiver_id=caregiver_id,
                time_provenance="caregiver_reported",
            ))
            db.flush()
            db.add(Correction(
                id=correction_id, person_id=person_id,
                target_type="care_event", target_id=event_id,
                original_text="The medicine was given.",
                corrected_text="The caregiver did not witness the medicine being given.",
                reason="The earlier report overstated what was observed.",
                caregiver_id=caregiver_id,
                processing_status="completed",
                processing_attempts=1,
            ))
            db.flush()
            db.add(CareRecordRelationship(
                id="support-event-correction-link", person_id=person_id,
                source_type="correction", source_id=correction_id,
                relationship_type="corrects", target_type="care_event",
                target_id=event_id,
                provenance="Caregiver correction; original report retained.",
                created_by_caregiver_id=caregiver_id,
            ))
            db.commit()

        captured = []

        def fake_qwen(messages, **kwargs):
            captured.append(messages)
            return "The earlier report was corrected. The caregiver did not witness it."

        monkeypatch.setattr(collaboration, "qwen_chat", fake_qwen)
        response = client.post(
            "/api/v1/assistant/assist",
            headers={"Authorization": f"Bearer {token}"},
            json={"workflow": "living_care_record", "text": "What is recorded about the medicine?"},
        )
        assert response.status_code == 200, response.text
        prompt = "\\n".join(
            str(message.get("content") or "")
            for message in captured[0]
        )
        assert "information_status=historical_event" in prompt
        assert "The caregiver did not witness the medicine being given." in prompt
        assert event_id in response.json()["source_event_ids"]
        assert response.json()["written_to_lcr"] is False
    finally:
        teardown()



def test_anchored_lcr_event_assistance_fits_bounded_qwen_context(monkeypatch):
    client, token, person_id, caregiver_id, _, _ = setup_client(monkeypatch)
    try:
        import os
        import app.api.collaboration as collaboration
        from app.services.qwen_gateway import (
            _estimate_prompt_tokens,
            apply_solenos_system_contract,
            apply_specialized_intelligence,
        )

        now = datetime.now(timezone.utc)
        anchored_id = "anchored-lcr-event-context-budget"
        db = TestingSessionLocal()
        try:
            db.add(CareEvent(
                id=anchored_id,
                person_id=person_id,
                event_type="daily_observation",
                status="recorded",
                occurred_at=now,
                recorded_at=now,
                title="Sleep change",
                description="The caregiver reports that sleep has worsened and the person woke repeatedly overnight.",
                created_by_caregiver_id=caregiver_id,
            ))
            for index in range(40):
                db.add(CareEvent(
                    id=f"historical-sleep-event-{index}",
                    person_id=person_id,
                    event_type="daily_observation",
                    status="recorded",
                    occurred_at=now - timedelta(days=index + 1),
                    recorded_at=now - timedelta(days=index + 1),
                    title=f"Sleep observation {index}",
                    description=(
                        "Caregiver report: sleep was interrupted overnight and the person woke several times. "
                        "This is a historical report, not a verified clinical finding. " * 3
                    ),
                    created_by_caregiver_id=caregiver_id,
                ))
            db.commit()
        finally:
            db.close()

        captured = []

        def fake_qwen(messages, **kwargs):
            captured.append(messages)
            return "The saved caregiver report describes repeated waking overnight. The record does not establish a cause."

        monkeypatch.setattr(collaboration, "qwen_chat", fake_qwen)
        response = client.post(
            "/api/v1/assistant/assist",
            headers={"Authorization": f"Bearer {token}"},
            json={
                "workflow": "living_care_record",
                "source_event_id": anchored_id,
                "text": (
                    "Interpret this newly saved caregiver-reported event using only its authorized "
                    "Living Care Record context. Preserve source attribution and uncertainty."
                ),
            },
        )
        assert response.status_code == 200, response.text
        result = response.json()
        assert anchored_id in result["source_event_ids"]
        assert result["written_to_lcr"] is False
        prompt_messages = apply_solenos_system_contract(
            apply_specialized_intelligence(captured[-1])
        )
        estimate = _estimate_prompt_tokens(prompt_messages)
        num_ctx = max(1024, min(int(os.getenv("OLLAMA_NUM_CTX", "4096")), 8192))
        num_predict = max(64, min(int(os.getenv("OLLAMA_NUM_PREDICT", "96")), 1024))
        input_budget = max(0, num_ctx - num_predict - 128)
        assert estimate <= input_budget, {
            "estimated_prompt_tokens": estimate,
            "input_token_budget": input_budget,
        }
        prompt_text = "\\n".join(message["content"] for message in prompt_messages)
        assert f"Recorded care event [{anchored_id}]" in prompt_text
        assert "Recorded appointment [" not in prompt_text
        assert "document_extractions" not in prompt_text
    finally:
        teardown()
