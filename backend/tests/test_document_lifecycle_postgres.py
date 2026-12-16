"""Authenticated PostgreSQL document upload, extraction, retry and isolation benchmark.

All fixture records are created only in the disposable PostgreSQL CI database.
"""
import hashlib
import json
import math
import os
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from io import BytesIO

import pytest
from pypdf import PdfWriter
from fastapi import HTTPException
from fastapi.testclient import TestClient

from app.main import app

DATABASE_URL = os.environ.get("DATABASE_URL", "")
pytestmark = pytest.mark.skipif(
    not DATABASE_URL.startswith(("postgresql://", "postgresql+psycopg2://", "postgresql+psycopg://")),
    reason="requires real PostgreSQL DATABASE_URL",
)


def _percentiles(values: list[float]) -> dict[str, float]:
    ordered = sorted(values)

    def percentile(p: float) -> float:
        position = (len(ordered) - 1) * p
        lower = int(position)
        upper = min(lower + 1, len(ordered) - 1)
        fraction = position - lower
        return round(ordered[lower] + (ordered[upper] - ordered[lower]) * fraction, 3)

    return {"p50": percentile(0.50), "p95": percentile(0.95), "p99": percentile(0.99)}


def test_postgres_document_upload_extraction_retry_persistence_and_person_isolation():
    """Exercise authenticated HTTP endpoints and measure real PostgreSQL request time."""
    suffix = uuid.uuid4().hex
    sample_count = 20
    evidence_ids: list[str] = []
    analysis_ids: list[str] = []
    originals: list[bytes] = []
    upload_ms: list[float] = []
    extraction_ms: list[float] = []
    analysis_read_ms: list[float] = []
    original_download_ms: list[float] = []

    with TestClient(app) as client:
        owner = client.post("/api/v1/sessions/anonymous", json={"caregiver_name": "PostgreSQL document fixture A"})
        other = client.post("/api/v1/sessions/anonymous", json={"caregiver_name": "PostgreSQL document fixture B"})
        assert owner.status_code == 201, owner.text
        assert other.status_code == 201, other.text
        headers = {"Authorization": "Bearer " + owner.json()["access_token"]}
        other_headers = {"Authorization": "Bearer " + other.json()["access_token"]}
        person_id = owner.json()["person"]["id"]
        caregiver_id = owner.json()["caregiver"]["id"]

        # These are test-only fixture documents in the disposable CI database.
        # Each iteration exercises the actual authenticated multipart upload and
        # persisted extraction HTTP routes; no Qwen inference or LCR assertion occurs.
        for index in range(sample_count):
            original = f"Care note {index}: breakfast was mostly uneaten. Follow-up was requested. Run {suffix}.".encode("utf-8")
            originals.append(original)
            digest = hashlib.sha256(original).hexdigest()

            upload_started = time.perf_counter()
            uploaded = client.post(
                "/api/v1/upload",
                headers=headers,
                data={
                    "person_id": person_id,
                    "caregiver_id": caregiver_id,
                    "evidence_type": "document",
                },
                files={"file": (f"care-note-{index}.txt", original, "text/plain")},
            )
            upload_ms.append((time.perf_counter() - upload_started) * 1000)
            assert uploaded.status_code == 201, uploaded.text
            upload_receipt = uploaded.json()
            assert upload_receipt["persisted"] is True
            assert upload_receipt["size_bytes"] == len(original)
            assert upload_receipt["sha256"] == digest
            evidence_ids.append(upload_receipt["evidence_id"])

            extraction_started = time.perf_counter()
            extracted = client.post(
                f"/api/v1/documents/{evidence_ids[-1]}/extract",
                headers=headers,
                json={},
            )
            extraction_ms.append((time.perf_counter() - extraction_started) * 1000)
            assert extracted.status_code == 201, extracted.text
            extraction_receipt = extracted.json()
            assert extraction_receipt["source_evidence_id"] == evidence_ids[-1]
            assert extraction_receipt["extraction_method"] == "server_utf8_text"
            assert extraction_receipt["written_to_lcr"] is False
            analysis_ids.append(extraction_receipt["analysis_id"])

        # Retry through HTTP in a fresh request; it must return the same saved analysis.
        retry_started = time.perf_counter()
        retry = client.post(
            f"/api/v1/documents/{evidence_ids[0]}/extract",
            headers=headers,
            json={},
        )
        retry_ms = round((time.perf_counter() - retry_started) * 1000, 3)
        assert retry.status_code == 201, retry.text
        assert retry.json()["analysis_id"] == analysis_ids[0]

        # Read the persisted extraction and original bytes through their authenticated APIs.
        for _ in range(sample_count):
            read_started = time.perf_counter()
            saved = client.get(f"/api/v1/documents/analyses/{analysis_ids[0]}", headers=headers)
            analysis_read_ms.append((time.perf_counter() - read_started) * 1000)
            assert saved.status_code == 200, saved.text
            assert saved.json()["extracted_text"] == originals[0].decode("utf-8")

            download_started = time.perf_counter()
            original_file = client.get(f"/api/v1/upload/{evidence_ids[0]}", headers=headers)
            original_download_ms.append((time.perf_counter() - download_started) * 1000)
            assert original_file.status_code == 200, original_file.text
            assert hashlib.sha256(original_file.content).hexdigest() == hashlib.sha256(originals[0]).hexdigest()

        # A different server-issued session cannot extract or read the owner's document.
        denied_extract = client.post(
            f"/api/v1/documents/{evidence_ids[0]}/extract",
            headers=other_headers,
            json={},
        )
        assert denied_extract.status_code == 404, denied_extract.text
        denied_read = client.get(
            f"/api/v1/documents/analyses/{analysis_ids[0]}",
            headers=other_headers,
        )
        assert denied_read.status_code == 404, denied_read.text
        denied_original = client.get(f"/api/v1/upload/{evidence_ids[0]}", headers=other_headers)
        assert denied_original.status_code == 404, denied_original.text

    print(json.dumps({
        "event": "postgres_document_http_benchmark",
        "sample_count": sample_count,
        "upload_http_duration_ms": _percentiles(upload_ms),
        "extraction_http_duration_ms_text_only": _percentiles(extraction_ms),
        "analysis_read_http_duration_ms": _percentiles(analysis_read_ms),
        "original_download_http_duration_ms": _percentiles(original_download_ms),
        "idempotent_extraction_retry_ms": retry_ms,
        "scope": "disposable_postgresql_ci_only",
    }, separators=(",", ":")))


# Preserve the original direct-route PostgreSQL lifecycle assertions as well.
"""Focused real-PostgreSQL document extraction lifecycle integration test.

Requires the migrated disposable PostgreSQL database supplied by CI. This is
intentionally separate from the 10,000-journey longitudinal benchmark.
"""
import asyncio
import base64
import hashlib
import io
import os
import uuid

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker
from starlette.datastructures import Headers, UploadFile
from starlette.requests import Request

from app.models.care import Caregiver, Evidence, Person
from app.models.caregiver_access import CaregiverAccessGrant
from app.models.care_continuity import CareAssertion
from app.models.collaboration import ConversationMessage, ConversationSession, EvidenceUpload
from app.models.qwen_background_job import QwenBackgroundJob, QwenJobEvent, QwenModelOutput
from app.models.open_loop import OpenLoopRecord, OpenLoopEvent, OpenLoopOccurrence
from app.models.uncertainty import OpenQuestion
import app.api.collaboration as collaboration_module
from app.api.collaboration import (
    upload_evidence,
    delete_uploaded_document,
    list_document_processing_status,
    link_corrected_document_version,
    compare_document_version,
    DocumentVersionLinkRequest,
)
from app.models.capture_analysis import CaptureAnalysis, DocumentReviewEvent
import app.api.document_lifecycle as lifecycle_module
from app.api.document_lifecycle import extract_saved_document, get_document_extraction
from app.api.document_intelligence import _existing_assertion_for_exact_document_duplicate
from app.api.document_intelligence import _persist_document_follow_up
from app.api.document_intelligence import _persist_medication_document_conflict_question

DATABASE_URL = os.environ.get("DATABASE_URL", "")
if DATABASE_URL.startswith("postgresql+psycopg://"):
    DATABASE_URL = DATABASE_URL.replace("postgresql+psycopg://", "postgresql+psycopg2://", 1)
pytestmark = pytest.mark.skipif(
    not DATABASE_URL.startswith(("postgresql://", "postgresql+psycopg2://")),
    reason="requires real PostgreSQL DATABASE_URL",
)


def _request(person_id: str, caregiver_id: str) -> Request:
    request = Request({"type": "http", "method": "POST", "path": "/", "headers": []})
    request.state.scoped_person_id = person_id
    request.state.scoped_caregiver_id = caregiver_id
    return request


def test_postgres_document_upload_extraction_retry_persistence_and_person_isolation_direct_route_contract():
    """Persist an uploaded binary, extract it, retry, reload, and deny another person."""
    engine = create_engine(DATABASE_URL, pool_pre_ping=True)
    Session = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    suffix = uuid.uuid4().hex
    person_a = f"doc-pg-person-a-{suffix}"
    person_b = f"doc-pg-person-b-{suffix}"
    caregiver_a = f"doc-pg-caregiver-a-{suffix}"
    caregiver_b = f"doc-pg-caregiver-b-{suffix}"
    evidence_id = f"doc-pg-evidence-{suffix}"
    original = b"Care note: breakfast was mostly uneaten. Follow-up was requested."
    digest = hashlib.sha256(original).hexdigest()

    try:
        with Session() as db:
            db.add_all([
                Person(id=person_a, name="PostgreSQL document fixture A"),
                Person(id=person_b, name="PostgreSQL document fixture B"),
            ])
            db.flush()
            db.add_all([
                Caregiver(id=caregiver_a, name="Document caregiver A", relationship="family", person_id=person_a),
                Caregiver(id=caregiver_b, name="Document caregiver B", relationship="family", person_id=person_b),
            ])
            db.flush()
            db.commit()

        # Exercise the actual multipart upload route against PostgreSQL. The
        # endpoint creates Evidence and persists the original EvidenceUpload bytes.
        with Session() as db:
            _ensure_test_caregiver_access(db, person_a, caregiver_a)
            upload_request = _request(person_a, caregiver_a)
            uploaded = asyncio.run(upload_evidence(
                upload_request,
                UploadFile(
                    filename="care-note.txt",
                    file=io.BytesIO(original),
                    headers=Headers({"content-type": "text/plain"}),
                ),
                person_a,
                caregiver_a,
                "document",
                "",
                "not_provided",
                "0",
                "{}",
                "false",
                db,
            ))
            assert uploaded["persisted"] is True
            assert uploaded["size_bytes"] == len(original)
            assert uploaded["sha256"] == digest
            evidence_id = uploaded["evidence_id"]

        # Execute the production extraction route function against PostgreSQL.
        with Session() as db:
            first = extract_saved_document(
                evidence_id, _request(person_a, caregiver_a), db
            )
            assert first["source_evidence_id"] == evidence_id
            assert first["extraction_method"] == "server_utf8_text"
            assert first["written_to_lcr"] is False
            first_analysis_id = first["analysis_id"]

        # Retry in a distinct DB session: it must return the same persisted analysis.
        with Session() as db:
            retry = extract_saved_document(
                evidence_id, _request(person_a, caregiver_a), db
            )
            assert retry["analysis_id"] == first_analysis_id
            assert db.query(CaptureAnalysis).filter(
                CaptureAnalysis.person_id == person_a,
                CaptureAnalysis.caregiver_id == caregiver_a,
                CaptureAnalysis.source_evidence_id == evidence_id,
            ).count() == 1

        # Reload the extracted text through the read route in another DB session.
        with Session() as db:
            saved = get_document_extraction(
                first_analysis_id, _request(person_a, caregiver_a), db
            )
            assert saved["extracted_text"] == original.decode("utf-8")
            assert saved["document"]["binary_sha256"] == digest

        # Give the second fixture a valid independent membership so this
        # assertion proves person-boundary isolation, not merely missing access.
        with Session() as db:
            _ensure_test_caregiver_access(db, person_b, caregiver_b)
            db.commit()
            with pytest.raises(HTTPException) as denied:
                extract_saved_document(
                    evidence_id, _request(person_b, caregiver_b), db
                )
            assert denied.value.status_code == 404
            with pytest.raises(HTTPException) as read_denied:
                get_document_extraction(
                    first_analysis_id, _request(person_b, caregiver_b), db
                )
            assert read_denied.value.status_code == 404
    finally:
        # CI database is disposable. Leave fixture rows intact if append-only
        # audit dependencies exist; unique IDs prevent collisions between runs.
        engine.dispose()



def test_postgres_interrupted_pdf_tail_is_persisted_as_unprocessed(monkeypatch):
    """Page completeness is checked against the original PDF, not extracted markers."""
    from pypdf import PdfWriter

    engine = create_engine(DATABASE_URL, pool_pre_ping=True)
    Session = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    suffix = uuid.uuid4().hex
    person_id = f"doc-pg-tail-person-{suffix}"
    caregiver_id = f"doc-pg-tail-caregiver-{suffix}"
    writer = PdfWriter()
    for _ in range(4):
        writer.add_blank_page(width=612, height=792)
    output = io.BytesIO()
    writer.write(output)
    original = output.getvalue()

    monkeypatch.setattr(
        lifecycle_module,
        "_extract",
        lambda upload, content, evidence: (
            "[Page 1]\nReadable page one.\n\n[Page 2]\nReadable page two.",
            "test_interrupted_extraction",
        ),
    )
    try:
        with Session() as db:
            db.add(Person(id=person_id, name="PostgreSQL interrupted PDF fixture"))
            db.flush()
            db.add(Caregiver(
                id=caregiver_id, name="Document caregiver",
                relationship="family", person_id=person_id,
            ))
            db.flush()
            _ensure_test_caregiver_access(db, person_id, caregiver_id)
            uploaded = asyncio.run(upload_evidence(
                _request(person_id, caregiver_id),
                UploadFile(
                    filename="interrupted-four-page.pdf",
                    file=io.BytesIO(original),
                    headers=Headers({"content-type": "application/pdf"}),
                ),
                person_id, caregiver_id, "document", "", "not_provided", "0", "{}", "false", db,
            ))
            evidence_id = uploaded["evidence_id"]
            db.commit()

        with Session() as db:
            result = extract_saved_document(
                evidence_id, _request(person_id, caregiver_id), db
            )
            assert result["page_count"] == 4
            assert result["processed_page_numbers"] == [1, 2]
            assert result["unprocessed_page_numbers"] == [3, 4]
            assert result["page_states"] == [
                {"source_page_number": 1, "status": "processed", "attempt_count": 1},
                {"source_page_number": 2, "status": "processed", "attempt_count": 1},
                {"source_page_number": 3, "status": "unprocessed", "attempt_count": 1},
                {"source_page_number": 4, "status": "unprocessed", "attempt_count": 1},
            ]
            assert result["extraction_status"] == "partial"
            assert result["interpretation_blocked"] is True
    finally:
        engine.dispose()



def test_postgres_interrupted_pdf_retry_resumes_only_missing_pages(monkeypatch):
    """The PostgreSQL lifecycle resumes omitted pages without reprocessing saved pages."""
    from pypdf import PdfWriter

    engine = create_engine(DATABASE_URL, pool_pre_ping=True)
    Session = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    suffix = uuid.uuid4().hex
    person_id = f"doc-pg-resume-person-{suffix}"
    caregiver_id = f"doc-pg-resume-caregiver-{suffix}"
    writer = PdfWriter()
    for _ in range(4):
        writer.add_blank_page(width=612, height=792)
    output = io.BytesIO()
    writer.write(output)
    original = output.getvalue()
    calls = []

    def controlled_extract(upload, content, evidence, *, retry_only_pages=None, previous_source_text=None):
        calls.append((set(retry_only_pages) if retry_only_pages is not None else None, previous_source_text))
        if retry_only_pages is None:
            return "[Page 1]\nFirst page.\n[Page 2]\nSecond page.", "test_pdf_text"
        assert retry_only_pages == {3, 4}
        return (
            "[Page 1]\nFirst page.\n[Page 2]\nSecond page.\n"
            "[Page 3]\nThird page.\n[Page 4]\nFourth page.",
            "test_pdf_text",
        )

    monkeypatch.setattr(lifecycle_module, "_extract", controlled_extract)
    try:
        with Session() as db:
            db.add(Person(id=person_id, name="PostgreSQL interrupted PDF resume fixture"))
            db.flush()
            db.add(Caregiver(
                id=caregiver_id, name="Document caregiver",
                relationship="family", person_id=person_id,
            ))
            db.flush()
            _ensure_test_caregiver_access(db, person_id, caregiver_id)
            uploaded = asyncio.run(upload_evidence(
                _request(person_id, caregiver_id),
                UploadFile(
                    filename="resume-four-page.pdf",
                    file=io.BytesIO(original),
                    headers=Headers({"content-type": "application/pdf"}),
                ),
                person_id, caregiver_id, "document", "", "not_provided", "0", "{}", "false", db,
            ))
            evidence_id = uploaded["evidence_id"]
            db.commit()

        with Session() as db:
            first = extract_saved_document(evidence_id, _request(person_id, caregiver_id), db)
            assert first["unprocessed_page_numbers"] == [3, 4]

        with Session() as db:
            resumed = extract_saved_document(evidence_id, _request(person_id, caregiver_id), db)
            assert calls[1][0] == {3, 4}
            assert resumed["extraction_status"] == "available"
            assert resumed["processed_page_numbers"] == [1, 2, 3, 4]
            assert resumed["unprocessed_page_numbers"] == []
            assert resumed["page_states"] == [
                {"source_page_number": 1, "status": "processed", "attempt_count": 1},
                {"source_page_number": 2, "status": "processed", "attempt_count": 1},
                {"source_page_number": 3, "status": "processed", "attempt_count": 2},
                {"source_page_number": 4, "status": "processed", "attempt_count": 2},
            ]
    finally:
        engine.dispose()


def _ensure_test_caregiver_access(db, person_id: str, caregiver_id: str) -> None:
    """Give direct-route PostgreSQL fixtures the same explicit grant as a real session."""
    grant = db.query(CaregiverAccessGrant).filter_by(
        person_id=person_id,
        caregiver_id=caregiver_id,
    ).first()
    if grant is None:
        db.add(CaregiverAccessGrant(
            id=str(uuid.uuid4()),
            person_id=person_id,
            caregiver_id=caregiver_id,
            role="primary",
            access_scope="full_record",
            status="active",
            can_manage_members=True,
            permissions=[
                "view_lcr", "add_evidence", "correct_records", "manage_responsibilities",
                "manage_reminders", "complete_assigned_reminders", "manage_handoffs",
                "share_summaries", "share_observations", "view_documents", "view_communications",
            ],
            granted_by_caregiver_id=caregiver_id,
        ))
        db.flush()


def _upload_document_for_lifecycle(db, person_id: str, caregiver_id: str, filename: str, content: bytes):
    _ensure_test_caregiver_access(db, person_id, caregiver_id)
    normalized_filename = filename.casefold()
    # Keep fixtures consistent with the upload endpoint's real signature check.
    # The test body remains embedded after a minimal PDF header for lifecycle
    # tests that do not exercise PDF parsing or OCR.
    if normalized_filename.endswith(".pdf") and not content.startswith(b"%PDF-"):
        content = b"%PDF-1.4\n" + content
    mime_type = (
        "application/pdf" if normalized_filename.endswith(".pdf")
        else "image/png" if normalized_filename.endswith(".png")
        else "image/jpeg" if normalized_filename.endswith((".jpg", ".jpeg"))
        else "text/plain"
    )
    return asyncio.run(upload_evidence(
        _request(person_id, caregiver_id),
        UploadFile(
            filename=filename,
            file=io.BytesIO(content),
            headers=Headers({"content-type": mime_type}),
        ),
        person_id,
        caregiver_id,
        "document",
        "",
        "not_provided",
        "0",
        "{}",
        "false",
        db,
    ))


def test_postgres_care_photo_upload_retry_preserves_original_and_capture_provenance():
    """Camera-origin photo evidence is durable, person-scoped and idempotent in PostgreSQL."""
    engine = create_engine(DATABASE_URL, pool_pre_ping=True)
    Session = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    suffix = uuid.uuid4().hex
    retry_key = f"care-photo-retry-{suffix}"
    original = base64.b64decode(
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+/p0cAAAAASUVORK5CYII="
    )
    try:
        with TestClient(app) as client:
            owner = client.post(
                "/api/v1/sessions/anonymous",
                json={"caregiver_name": "PostgreSQL photo owner"},
            )
            other = client.post(
                "/api/v1/sessions/anonymous",
                json={"caregiver_name": "PostgreSQL photo other caregiver"},
            )
            assert owner.status_code == 201, owner.text
            assert other.status_code == 201, other.text
            owner_headers = {"Authorization": f"Bearer {owner.json()['access_token']}"}
            other_headers = {"Authorization": f"Bearer {other.json()['access_token']}"}
            person_id = owner.json()["person"]["id"]
            caregiver_id = owner.json()["caregiver"]["id"]
            form = {
                "person_id": person_id,
                "caregiver_id": caregiver_id,
                "evidence_type": "care_photo",
                "capture_method": "snap",
                "photo_rotation_degrees": "90",
                "ingestion_key": retry_key,
            }

            first = client.post(
                "/api/v1/upload",
                headers=owner_headers,
                data=form,
                files={"file": ("care-photo.png", original, "image/png")},
            )
            assert first.status_code == 201, first.text
            first_receipt = first.json()
            assert first_receipt["persisted"] is True
            assert first_receipt["processing_status"] == "not_applicable"
            evidence_id = first_receipt["evidence_id"]

            invalid_rotation = {**form, "ingestion_key": f"{retry_key}-invalid", "photo_rotation_degrees": "45"}
            invalid = client.post(
                "/api/v1/upload",
                headers=owner_headers,
                data=invalid_rotation,
                files={"file": ("care-photo.png", original, "image/png")},
            )
            assert invalid.status_code == 422
            assert "0, 90, 180 or 270" in invalid.text

            replay = client.post(
                "/api/v1/upload",
                headers=owner_headers,
                data=form,
                files={"file": ("care-photo.png", original, "image/png")},
            )
            assert replay.status_code == 201, replay.text
            assert replay.json()["evidence_id"] == evidence_id
            assert replay.json()["idempotent_replay"] is True

            changed_rotation = {**form, "photo_rotation_degrees": "180"}
            changed = client.post(
                "/api/v1/upload",
                headers=owner_headers,
                data=changed_rotation,
                files={"file": ("care-photo.png", original, "image/png")},
            )
            assert changed.status_code == 409, changed.text

            retrieved = client.get(f"/api/v1/upload/{evidence_id}", headers=owner_headers)
            assert retrieved.status_code == 200, retrieved.text
            assert retrieved.content == original

            denied = client.get(f"/api/v1/upload/{evidence_id}", headers=other_headers)
            assert denied.status_code == 404, denied.text

        with Session() as db:
            evidence = db.query(Evidence).filter_by(id=evidence_id, person_id=person_id).one()
            metadata = json.loads(evidence.extra_metadata or "{}")
            assert evidence.type == "care_photo"
            assert metadata["capture"]["method"] == "snap"
            assert metadata["capture"]["photo_rotation_degrees"] == 90
            assert evidence.ingestion_key == retry_key
            upload = db.query(EvidenceUpload).filter_by(evidence_id=evidence_id).one()
            assert upload.sha256 == hashlib.sha256(original).hexdigest()
            assert upload.size_bytes == len(original)
    finally:
        engine.dispose()



def test_postgres_clearer_page_copy_retains_source_document_and_page_number_and_rejects_cross_person_source():
    """A clearer re-scan retains the original document and page provenance in PostgreSQL."""
    engine = create_engine(DATABASE_URL, pool_pre_ping=True)
    Session = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    original_image = base64.b64decode(
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+/p0cAAAAASUVORK5CYII="
    )
    try:
        with TestClient(app) as client:
            owner = client.post("/api/v1/sessions/anonymous", json={"caregiver_name": "Page recovery owner"})
            other = client.post("/api/v1/sessions/anonymous", json={"caregiver_name": "Page recovery other"})
            assert owner.status_code == 201, owner.text
            assert other.status_code == 201, other.text
            owner_headers = {"Authorization": f"Bearer {owner.json()['access_token']}"}
            other_headers = {"Authorization": f"Bearer {other.json()['access_token']}"}
            person_id = owner.json()["person"]["id"]
            caregiver_id = owner.json()["caregiver"]["id"]

            source = client.post(
                "/api/v1/upload",
                headers=owner_headers,
                data={"person_id": person_id, "caregiver_id": caregiver_id, "evidence_type": "document"},
                files={"file": ("original-discharge.txt", b"Original discharge document.", "text/plain")},
            )
            assert source.status_code == 201, source.text
            source_id = source.json()["evidence_id"]

            clearer = client.post(
                "/api/v1/upload",
                headers=owner_headers,
                data={
                    "person_id": person_id,
                    "caregiver_id": caregiver_id,
                    "evidence_type": "document",
                    "capture_method": "scan",
                    "capture_page_number": "3",
                    "capture_source_evidence_id": source_id,
                },
                files={"file": ("clearer-page-3.png", original_image, "image/png")},
            )
            assert clearer.status_code == 201, clearer.text
            clearer_id = clearer.json()["evidence_id"]

            denied = client.post(
                "/api/v1/upload",
                headers=other_headers,
                data={
                    "person_id": other.json()["person"]["id"],
                    "caregiver_id": other.json()["caregiver"]["id"],
                    "evidence_type": "document",
                    "capture_method": "scan",
                    "capture_page_number": "3",
                    "capture_source_evidence_id": source_id,
                },
                files={"file": ("clearer-page-3.png", original_image, "image/png")},
            )
            assert denied.status_code == 404, denied.text

        with Session() as db:
            source_row = db.query(Evidence).filter_by(id=source_id, person_id=person_id).one()
            clearer_row = db.query(Evidence).filter_by(id=clearer_id, person_id=person_id).one()
            metadata = json.loads(clearer_row.extra_metadata or "{}")
            assert source_row.type == "document"
            assert clearer_row.type == "document"
            assert metadata["capture"]["source_evidence_id"] == source_id
            assert metadata["capture"]["source_page_number"] == 3
            assert metadata["capture"]["page_number"] == 3
    finally:
        engine.dispose()



def test_postgres_document_upload_commits_evidence_and_intake_job_atomically(monkeypatch):
    """The initial document job and immutable upload share one database commit."""
    engine = create_engine(DATABASE_URL, pool_pre_ping=True)
    Session = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    suffix = uuid.uuid4().hex
    originating_request_id = f"document-upload-request-{suffix}"
    monkeypatch.setattr(collaboration_module, "current_request_id", lambda: originating_request_id)
    person_id = f"doc-atomic-person-{suffix}"
    caregiver_id = f"doc-atomic-caregiver-{suffix}"
    try:
        with Session() as db:
            db.add(Person(id=person_id, name="Atomic document fixture"))
            db.flush()
            db.add(Caregiver(
                id=caregiver_id,
                name="Atomic document caregiver",
                relationship="family",
                person_id=person_id,
            ))
            db.commit()

        with Session() as db:
            original_commit = db.commit
            commit_count = 0

            def counted_commit():
                nonlocal commit_count
                commit_count += 1
                return original_commit()

            db.commit = counted_commit
            uploaded = _upload_document_for_lifecycle(
                db,
                person_id,
                caregiver_id,
                "atomic-discharge-note.txt",
                b"Persist original evidence and its durable processing job together.",
            )

            assert uploaded["persisted"] is True
            assert uploaded["processing_status"] == "queued"
            assert uploaded["document_processing_job_id"]
            assert commit_count == 1
            evidence = db.query(Evidence).filter_by(id=uploaded["evidence_id"]).one()
            binary = db.query(EvidenceUpload).filter_by(evidence_id=evidence.id).one()
            job = db.query(QwenBackgroundJob).filter_by(
                person_id=person_id,
                caregiver_id=caregiver_id,
                workflow="document_intake",
                evidence_ids_json=json.dumps([evidence.id]),
            ).one()
            assert binary.sha256 == uploaded["sha256"]
            assert job.id == uploaded["document_processing_job_id"]
            assert job.status == "queued"
            assert json.loads(job.context_text)["originating_request_id"] == originating_request_id
            queued_event = db.query(QwenJobEvent).filter_by(
                job_id=job.id, event_type="document_intake_queued"
            ).one()
            assert queued_event.metadata_json["originating_request_id"] == originating_request_id
            # Simulate a queued job created before request correlation was deployed.
            job.context_text = ""
            db.flush()
            reused_job = collaboration_module._ensure_document_intake_job(
                db, person_id, caregiver_id, evidence.id
            )
            assert reused_job.id == job.id
            assert json.loads(reused_job.context_text)["originating_request_id"] == originating_request_id
    finally:
        engine.dispose()


def test_postgres_document_deletion_erases_original_and_uncommitted_extraction():
    """A caregiver deletion removes the binary and derived text, and stops retries."""
    engine = create_engine(DATABASE_URL, pool_pre_ping=True)
    Session = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    suffix = uuid.uuid4().hex
    person_id = f"doc-delete-person-{suffix}"
    caregiver_id = f"doc-delete-caregiver-{suffix}"
    try:
        with Session() as db:
            db.add(Person(id=person_id, name="Document deletion fixture"))
            db.flush()
            db.add(Caregiver(id=caregiver_id, name="Document deletion caregiver", relationship="family", person_id=person_id))
            db.commit()

        with Session() as db:
            original = b"Private unrelated document content. " + suffix.encode("ascii")
            uploaded = _upload_document_for_lifecycle(db, person_id, caregiver_id, "unrelated-private.txt", original)
            evidence_id = uploaded["evidence_id"]
            assert db.query(EvidenceUpload).filter_by(evidence_id=evidence_id).count() == 1
            db.add(QwenBackgroundJob(
                person_id=person_id,
                caregiver_id=caregiver_id,
                task_text="Read the uploaded document for a caregiver question.",
                context_text="",
                evidence_ids_json=json.dumps([evidence_id]),
                workflow="living_care_record",
                status="queued",
            ))
            db.commit()

        with Session() as db:
            extraction = extract_saved_document(evidence_id, _request(person_id, caregiver_id), db)
            assert extraction["source_evidence_id"] == evidence_id
            assert db.query(CaptureAnalysis).filter_by(source_evidence_id=evidence_id).count() == 1

        with Session() as db:
            result = delete_uploaded_document(evidence_id, _request(person_id, caregiver_id), db)
            assert result["deleted"] is True
            assert result["original_file_removed"] is True
            assert result["derived_extraction_removed"] is True

        with Session() as db:
            evidence = db.query(Evidence).filter_by(id=evidence_id, person_id=person_id).one()
            assert evidence.evidence_status == "deleted_by_caregiver"
            assert "filename" not in json.loads(evidence.extra_metadata or "{}")
            assert db.query(EvidenceUpload).filter_by(evidence_id=evidence_id).count() == 0
            assert db.query(CaptureAnalysis).filter_by(source_evidence_id=evidence_id).count() == 0
            cancelled_jobs = db.query(QwenBackgroundJob).filter(
                QwenBackgroundJob.person_id == person_id,
                QwenBackgroundJob.evidence_ids_json == json.dumps([evidence_id]),
            ).all()
            assert {job.workflow for job in cancelled_jobs} == {"document_intake", "document_lifecycle", "living_care_record"}
            processing_jobs = [job for job in cancelled_jobs if job.workflow != "document_lifecycle"]
            lifecycle_jobs = [job for job in cancelled_jobs if job.workflow == "document_lifecycle"]
            assert processing_jobs
            assert all(job.status == "cancelled" for job in processing_jobs)
            # The document_lifecycle row is an audit-event container, not a
            # processing job. It remains completed so the deletion receipt is
            # retained after the source bytes and derived extraction are erased.
            assert all(job.status == "completed" for job in lifecycle_jobs)
            from app.models.qwen_background_job import QwenJobEvent
            assert db.query(QwenJobEvent).filter(
                QwenJobEvent.job_id.in_([job.id for job in lifecycle_jobs]),
                QwenJobEvent.event_type == "document_deleted",
            ).count() == 1
            with pytest.raises(HTTPException) as denied:
                extract_saved_document(evidence_id, _request(person_id, caregiver_id), db)
            assert denied.value.status_code == 404
    finally:
        engine.dispose()





def test_postgres_review_history_survives_document_analysis_retry_chain():
    from datetime import datetime, timedelta, timezone
    from app.api.document_intelligence import list_document_review_history

    engine = create_engine(DATABASE_URL, pool_pre_ping=True)
    Session = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    suffix = uuid.uuid4().hex
    person_id = f"doc-review-chain-person-{suffix}"
    caregiver_id = f"doc-review-chain-caregiver-{suffix}"
    try:
        with Session() as db:
            db.add(Person(id=person_id, name="Review history chain fixture"))
            db.flush()
            db.add(Caregiver(id=caregiver_id, name="Review history caregiver", relationship="family", person_id=person_id))
            db.flush()
            _ensure_test_caregiver_access(db, person_id, caregiver_id)
            uploaded = _upload_document_for_lifecycle(
                db, person_id, caregiver_id, "review-chain.txt", b"original document evidence"
            )
            evidence_id = uploaded["evidence_id"]
            old_analysis_id = f"old-analysis-{suffix}"
            current_analysis_id = f"current-analysis-{suffix}"
            now = datetime.now(timezone.utc)
            db.add_all([
                CaptureAnalysis(
                    id=old_analysis_id,
                    person_id=person_id,
                    caregiver_id=caregiver_id,
                    source_event_id=None,
                    source_evidence_id=evidence_id,
                    source_text="Original extracted text",
                    extraction_status="available",
                    candidates={"kind": "document_extraction_v1", "superseded_by_analysis_id": current_analysis_id},
                    review_history=[],
                    created_at=now - timedelta(minutes=2),
                ),
                CaptureAnalysis(
                    id=current_analysis_id,
                    person_id=person_id,
                    caregiver_id=caregiver_id,
                    source_event_id=None,
                    source_evidence_id=evidence_id,
                    source_text="Re-extracted text",
                    extraction_status="available",
                    candidates={"kind": "document_extraction_v1", "retry_of_analysis_id": old_analysis_id},
                    review_history=[],
                    created_at=now,
                ),
            ])
            db.flush()
            db.add(DocumentReviewEvent(
                analysis_id=old_analysis_id,
                person_id=person_id,
                caregiver_id=caregiver_id,
                source_evidence_id=evidence_id,
                candidate_index=0,
                decision_version=1,
                decision="accept",
                rationale="Caregiver confirmed the source passage.",
                before_state={"observation": "Original wording", "page_number": 1},
                after_state={"observation": "Original wording", "page_number": 1, "review_status": "accepted_by_caregiver"},
            ))
            db.commit()

        with Session() as db:
            history = list_document_review_history(current_analysis_id, _request(person_id, caregiver_id), db)
            assert history["count"] == 1
            assert history["items"][0]["source_analysis_id"] == old_analysis_id
            assert history["items"][0]["after"]["review_status"] == "accepted_by_caregiver"
            assert old_analysis_id in history["source_analysis_ids"]
            assert current_analysis_id in history["source_analysis_ids"]
    finally:
        engine.dispose()


def test_postgres_matching_extracted_text_suggests_but_does_not_link_different_files():
    """Re-scanned copies are surfaced as suggestions; neither original is discarded or linked."""
    from datetime import datetime, timedelta, timezone
    from app.api.document_intelligence import list_document_intelligence

    engine = create_engine(DATABASE_URL, pool_pre_ping=True)
    Session = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    suffix = uuid.uuid4().hex
    person_id = f"doc-text-match-person-{suffix}"
    caregiver_id = f"doc-text-match-caregiver-{suffix}"
    source_text = (
        "[Page 1 OCR]\nHospital discharge summary. Follow-up appointment in two weeks. "
        "Caregiver should confirm the current medication instructions with the pharmacist."
    )
    try:
        with Session() as db:
            db.add(Person(id=person_id, name="Matching text fixture"))
            db.flush()
            db.add(Caregiver(id=caregiver_id, name="Matching text caregiver", relationship="family", person_id=person_id))
            db.flush()
            _ensure_test_caregiver_access(db, person_id, caregiver_id)
            first = _upload_document_for_lifecycle(
                db, person_id, caregiver_id, "discharge-scan-one.txt", ("first scan " + suffix).encode()
            )
            second = _upload_document_for_lifecycle(
                db, person_id, caregiver_id, "discharge-scan-two.txt", ("second scan " + suffix).encode()
            )
            first_upload = db.query(EvidenceUpload).filter_by(evidence_id=first["evidence_id"]).one()
            second_upload = db.query(EvidenceUpload).filter_by(evidence_id=second["evidence_id"]).one()
            base_metadata = {
                "kind": "document_extraction_v1",
                "mime_type": "text/plain",
                "source_text_sha256": hashlib.sha256(source_text.strip().encode("utf-8")).hexdigest(),
                "document_intelligence": {"status": "available", "observations": []},
            }
            older = datetime.now(timezone.utc) - timedelta(days=1)
            newer = datetime.now(timezone.utc)
            db.add_all([
                CaptureAnalysis(
                    person_id=person_id,
                    caregiver_id=caregiver_id,
                    source_event_id=None,
                    source_evidence_id=first["evidence_id"],
                    source_text=source_text,
                    extraction_status="available",
                    candidates={
                        **base_metadata,
                        "filename": "discharge-scan-one.txt",
                        "binary_sha256": first_upload.sha256,
                    },
                    review_history=[],
                    created_at=older,
                ),
                CaptureAnalysis(
                    person_id=person_id,
                    caregiver_id=caregiver_id,
                    source_event_id=None,
                    source_evidence_id=second["evidence_id"],
                    source_text=source_text,
                    extraction_status="available",
                    candidates={
                        **base_metadata,
                        "filename": "discharge-scan-two.txt",
                        "binary_sha256": second_upload.sha256,
                    },
                    review_history=[],
                    created_at=newer,
                ),
            ])
            db.commit()

        with Session() as db:
            result = list_document_intelligence(_request(person_id, caregiver_id), 50, db)
            matches = {
                item["source_evidence_id"]: item.get("possible_text_duplicate_of_evidence_id")
                for item in result["items"]
            }
            assert matches[second["evidence_id"]] == first["evidence_id"]
            assert matches.get(first["evidence_id"]) is None
            assert db.query(EvidenceUpload).filter(
                EvidenceUpload.evidence_id.in_([first["evidence_id"], second["evidence_id"]])
            ).count() == 2
            assert db.query(Evidence).filter(
                Evidence.id.in_([first["evidence_id"], second["evidence_id"]]),
                Evidence.parent_evidence_id.is_not(None),
            ).count() == 0
    finally:
        engine.dispose()


def test_postgres_document_deletion_refuses_to_orphan_another_caregivers_saved_output():
    """A shared-person assistant response keeps its document source dependency alive."""
    engine = create_engine(DATABASE_URL, pool_pre_ping=True)
    Session = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    suffix = uuid.uuid4().hex
    person_id = f"doc-shared-output-person-{suffix}"
    uploader_id = f"doc-shared-output-uploader-{suffix}"
    other_caregiver_id = f"doc-shared-output-other-{suffix}"
    try:
        with Session() as db:
            db.add(Person(id=person_id, name="Shared output deletion fixture"))
            db.flush()
            db.add_all([
                Caregiver(id=uploader_id, name="Document uploader", relationship="family", person_id=person_id),
                Caregiver(id=other_caregiver_id, name="Other family caregiver", relationship="family", person_id=person_id),
            ])
            db.commit()

        with Session() as db:
            uploaded = _upload_document_for_lifecycle(
                db, person_id, uploader_id, "shared-source.txt", ("private source " + suffix).encode()
            )
            evidence_id = uploaded["evidence_id"]
            job = QwenBackgroundJob(
                person_id=person_id,
                caregiver_id=other_caregiver_id,
                task_text="Summarize the shared document.",
                context_text="",
                evidence_ids_json=json.dumps([evidence_id]),
                workflow="companion",
                status="completed",
            )
            db.add(job)
            db.flush()
            db.add(QwenModelOutput(
                job_id=job.id,
                person_id=person_id,
                caregiver_id=other_caregiver_id,
                workflow="companion",
                model_name="test-model",
                model_version="test-version",
                output_text="A saved response derived from the shared document.",
                output_metadata={},
                source_event_ids_json="[]",
                source_evidence_ids_json=json.dumps([evidence_id]),
                review_status="pending_review",
                review_required=True,
                written_to_lcr=False,
            ))
            db.commit()

        with Session() as db:
            with pytest.raises(HTTPException) as blocked:
                delete_uploaded_document(evidence_id, _request(person_id, uploader_id), db)
            assert blocked.value.status_code == 409
            assert "saved assistant response" in blocked.value.detail
            assert db.query(EvidenceUpload).filter_by(evidence_id=evidence_id).count() == 1
    finally:
        engine.dispose()



def test_postgres_document_deletion_refuses_to_orphan_companion_conversation_sources():
    """Conversation history from another caregiver must retain its source link."""
    engine = create_engine(DATABASE_URL, pool_pre_ping=True)
    Session = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    suffix = uuid.uuid4().hex
    person_id = f"doc-conversation-source-person-{suffix}"
    uploader_id = f"doc-conversation-source-uploader-{suffix}"
    other_caregiver_id = f"doc-conversation-source-other-{suffix}"
    try:
        with Session() as db:
            db.add(Person(id=person_id, name="Conversation source deletion fixture"))
            db.flush()
            db.add_all([
                Caregiver(id=uploader_id, name="Document uploader", relationship="family", person_id=person_id),
                Caregiver(id=other_caregiver_id, name="Other caregiver", relationship="family", person_id=person_id),
            ])
            db.commit()

        with Session() as db:
            uploaded = _upload_document_for_lifecycle(
                db, person_id, uploader_id, "conversation-source.txt",
                ("source retained in Companion " + suffix).encode(),
            )
            evidence_id = uploaded["evidence_id"]
            session = ConversationSession(
                person_id=person_id,
                caregiver_id=other_caregiver_id,
                title="Document discussion",
                status="active",
            )
            db.add(session)
            db.flush()
            db.add(ConversationMessage(
                session_id=session.id,
                role="assistant",
                content="This response refers to the uploaded document.",
                evidence_ids_json="[]",
                source_record_refs_json=json.dumps([{"record_type": "evidence", "record_id": evidence_id}]),
                response_metadata_json="{}",
            ))
            db.commit()

        with Session() as db:
            with pytest.raises(HTTPException) as blocked:
                delete_uploaded_document(evidence_id, _request(person_id, uploader_id), db)
            assert blocked.value.status_code == 409
            assert "Companion conversation" in blocked.value.detail
            assert db.query(EvidenceUpload).filter_by(evidence_id=evidence_id).count() == 1
    finally:
        engine.dispose()


def test_postgres_document_deletion_refuses_to_orphan_lcr_assertions():
    """A source document cannot be erased while a live LCR assertion depends on it."""
    engine = create_engine(DATABASE_URL, pool_pre_ping=True)
    Session = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    suffix = uuid.uuid4().hex
    person_id = f"doc-dependent-person-{suffix}"
    caregiver_id = f"doc-dependent-caregiver-{suffix}"
    try:
        with Session() as db:
            db.add(Person(id=person_id, name="Document dependency fixture"))
            db.flush()
            db.add(Caregiver(id=caregiver_id, name="Document dependency caregiver", relationship="family", person_id=person_id))
            db.commit()

        with Session() as db:
            uploaded = _upload_document_for_lifecycle(
                db, person_id, caregiver_id, "source-document.txt",
                b"Source document supports a care assertion.",
            )
            evidence_id = uploaded["evidence_id"]
            db.add(CareAssertion(
                person_id=person_id,
                subject_type="person",
                subject_id=person_id,
                field="observation",
                assertion_kind="document_reviewed_observation",
                asserted_value="A source-grounded assertion.",
                source_label="Caregiver-reviewed document",
                source_text="Source document supports a care assertion.",
                evidence_ids=[evidence_id],
                assertion_status="accepted",
                created_by_caregiver_id=caregiver_id,
                updated_by_caregiver_id=caregiver_id,
            ))
            db.commit()

        with Session() as db:
            with pytest.raises(HTTPException) as blocked:
                delete_uploaded_document(evidence_id, _request(person_id, caregiver_id), db)
            assert blocked.value.status_code == 409
            assert db.query(EvidenceUpload).filter_by(evidence_id=evidence_id).count() == 1
    finally:
        engine.dispose()


def test_postgres_corrected_document_version_link_is_explicit_and_non_destructive():
    """A corrected upload links to its predecessor without replacing either original."""
    engine = create_engine(DATABASE_URL, pool_pre_ping=True)
    Session = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    suffix = uuid.uuid4().hex
    person_id = f"doc-version-person-{suffix}"
    caregiver_id = f"doc-version-caregiver-{suffix}"
    try:
        with Session() as db:
            db.add(Person(id=person_id, name="Document version fixture"))
            db.flush()
            db.add(Caregiver(id=caregiver_id, name="Document version caregiver", relationship="family", person_id=person_id))
            db.commit()

        with Session() as db:
            previous = _upload_document_for_lifecycle(
                db, person_id, caregiver_id, "discharge-summary.txt",
                b"Original discharge date: Monday.",
            )
            replacement = _upload_document_for_lifecycle(
                db, person_id, caregiver_id, "discharge-summary-corrected.txt",
                b"Corrected discharge date: Tuesday.",
            )

        with Session() as db:
            linked = link_corrected_document_version(
                previous["evidence_id"],
                DocumentVersionLinkRequest(replacement_evidence_id=replacement["evidence_id"]),
                _request(person_id, caregiver_id),
                db,
            )
            assert linked["relationship"] == "corrected_version_of"
            assert linked["automatic_lcr_replacement"] is False

        with Session() as db:
            current = db.query(Evidence).filter_by(id=replacement["evidence_id"], person_id=person_id).one()
            predecessor = db.query(Evidence).filter_by(id=previous["evidence_id"], person_id=person_id).one()
            assert current.parent_evidence_id == predecessor.id
            assert db.query(EvidenceUpload).filter_by(evidence_id=current.id).count() == 1
            assert db.query(EvidenceUpload).filter_by(evidence_id=predecessor.id).count() == 1
            comparison = compare_document_version(current.id, _request(person_id, caregiver_id), db)
            assert comparison["comparison_status"] == "pending"
            assert comparison["lcr_changed"] is False
    finally:
        engine.dispose()



def test_postgres_exact_duplicate_detection_ignores_deleted_and_other_type_sources():
    """Exact-byte relationships must not cross evidence types or resurrect deleted sources."""
    engine = create_engine(DATABASE_URL, pool_pre_ping=True)
    Session = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    suffix = uuid.uuid4().hex
    person_id = f"doc-duplicate-scope-person-{suffix}"
    caregiver_id = f"doc-duplicate-scope-caregiver-{suffix}"
    raw = ("same bytes, distinct evidence lifecycle " + suffix).encode("utf-8")
    try:
        with Session() as db:
            db.add(Person(id=person_id, name="Duplicate scope fixture"))
            db.flush()
            db.add(Caregiver(id=caregiver_id, name="Duplicate scope caregiver", relationship="family", person_id=person_id))
            db.commit()

        with Session() as db:
            original = _upload_document_for_lifecycle(db, person_id, caregiver_id, "source.txt", raw)
            _ensure_test_caregiver_access(db, person_id, caregiver_id)
            photo = asyncio.run(upload_evidence(
                _request(person_id, caregiver_id),
                UploadFile(
                    filename="same-bytes.txt",
                    file=io.BytesIO(raw),
                    headers=Headers({"content-type": "text/plain"}),
                ),
                person_id,
                caregiver_id,
                "care_photo",
                "",
                "not_provided",
                "0",
                "{}",
                "false",
                db,
            ))
            assert photo["duplicate_detected"] is False
            assert photo["duplicate_of_evidence_id"] is None

            source = db.query(Evidence).filter_by(id=original["evidence_id"], person_id=person_id).one()
            source.evidence_status = "deleted_by_caregiver"
            db.commit()

        with Session() as db:
            replacement = _upload_document_for_lifecycle(db, person_id, caregiver_id, "source-again.txt", raw)
            assert replacement["duplicate_detected"] is False
            assert replacement["duplicate_of_evidence_id"] is None
    finally:
        engine.dispose()


def test_postgres_exact_duplicate_documents_reuse_one_lcr_assertion():
    """Exact duplicate uploads cannot create a second assertion for the same source passage."""
    engine = create_engine(DATABASE_URL, pool_pre_ping=True)
    Session = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    suffix = uuid.uuid4().hex
    person_id = f"doc-duplicate-person-{suffix}"
    caregiver_id = f"doc-duplicate-caregiver-{suffix}"
    other_caregiver_id = f"doc-duplicate-other-caregiver-{suffix}"
    source_quote = "The follow-up clinic review is recommended."
    original_bytes = (source_quote + " " + suffix).encode("utf-8")
    try:
        with Session() as db:
            db.add(Person(id=person_id, name="Document duplicate fixture"))
            db.flush()
            db.add_all([
                Caregiver(id=caregiver_id, name="Document duplicate caregiver", relationship="family", person_id=person_id),
                Caregiver(id=other_caregiver_id, name="Second document duplicate caregiver", relationship="family", person_id=person_id),
            ])
            db.commit()

        with Session() as db:
            first = _upload_document_for_lifecycle(
                db, person_id, caregiver_id, "discharge-summary.txt", original_bytes
            )
            second = _upload_document_for_lifecycle(
                db, person_id, caregiver_id, "discharge-summary-copy.txt", original_bytes
            )
            assert first["sha256"] == second["sha256"]
            assert second["duplicate_detected"] is True
            assert second["duplicate_of_evidence_id"] == first["evidence_id"]
            db.add(CareAssertion(
                person_id=person_id,
                subject_type="person",
                subject_id=person_id,
                field="appointment",
                assertion_kind="document_reviewed_observation",
                asserted_value="Subject: Follow-up clinic review\nStatement: " + source_quote + "\nEvent date: Not stated or unresolved\nSource-recorded date: Not stated in document",
                source_label="Caregiver-reviewed document",
                source_text=source_quote,
                evidence_ids=[first["evidence_id"]],
                assertion_status="accepted",
                created_by_caregiver_id=caregiver_id,
                updated_by_caregiver_id=caregiver_id,
            ))
            db.commit()

        with Session() as db:
            second_evidence = db.query(Evidence).filter_by(id=second["evidence_id"], person_id=person_id).one()
            second_upload = db.query(EvidenceUpload).filter_by(evidence_id=second["evidence_id"]).one()
            reused = _existing_assertion_for_exact_document_duplicate(
                db,
                person_id=person_id,
                caregiver_id=other_caregiver_id,
                evidence_id=second["evidence_id"],
                upload=second_upload,
                field="appointment",
                source_quote=source_quote,
                asserted_value=db.query(CareAssertion).filter_by(person_id=person_id).one().asserted_value,
            )
            assert reused is not None
            assert first["evidence_id"] in (reused.evidence_ids or [])
            assert second_evidence.id not in (reused.evidence_ids or [])
            with pytest.raises(HTTPException) as conflict:
                _existing_assertion_for_exact_document_duplicate(
                    db,
                    person_id=person_id,
                    caregiver_id=other_caregiver_id,
                    evidence_id=second["evidence_id"],
                    upload=second_upload,
                    field="appointment",
                    source_quote=source_quote,
                    asserted_value="A different interpretation of the same exact source.",
                )
            assert conflict.value.status_code == 409
    finally:
        engine.dispose()


def test_postgres_accepted_document_follow_up_is_persisted_once_and_not_booked():
    """A clear accepted recommendation becomes one existing Open Loop with source evidence."""
    engine = create_engine(DATABASE_URL, pool_pre_ping=True)
    Session = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    suffix = uuid.uuid4().hex
    person_id = f"doc-followup-person-{suffix}"
    caregiver_id = f"doc-followup-caregiver-{suffix}"
    quote = "The patient should have a follow-up clinic review within two weeks."
    raw = (quote + " " + suffix).encode("utf-8")
    try:
        with Session() as db:
            db.add(Person(id=person_id, name="Document follow-up fixture"))
            db.flush()
            db.add(Caregiver(id=caregiver_id, name="Document follow-up caregiver", relationship="family", person_id=person_id))
            db.commit()

        with Session() as db:
            first = _upload_document_for_lifecycle(db, person_id, caregiver_id, "discharge.pdf.txt", raw)
            duplicate = _upload_document_for_lifecycle(db, person_id, caregiver_id, "discharge-copy.pdf.txt", raw)
            first_upload = db.query(EvidenceUpload).filter_by(evidence_id=first["evidence_id"]).one()
            duplicate_upload = db.query(EvidenceUpload).filter_by(evidence_id=duplicate["evidence_id"]).one()
            assert first_upload.sha256 == duplicate_upload.sha256
            candidate = {
                "field_type": "appointment",
                "page_number": 6,
            }
            first_loop_id = _persist_document_follow_up(
                db,
                person_id=person_id,
                caregiver_id=caregiver_id,
                evidence_id=first["evidence_id"],
                analysis_id="analysis-" + suffix,
                upload=first_upload,
                candidate=candidate,
                subject="Clinic review",
                observation=quote,
                quote=quote,
            )
            duplicate_loop_id = _persist_document_follow_up(
                db,
                person_id=person_id,
                caregiver_id=caregiver_id,
                evidence_id=duplicate["evidence_id"],
                analysis_id="analysis-duplicate-" + suffix,
                upload=duplicate_upload,
                candidate=candidate,
                subject="Clinic review",
                observation=quote,
                quote=quote,
            )
            assert first_loop_id == duplicate_loop_id
            db.commit()

        with Session() as db:
            loop = db.query(OpenLoopRecord).filter_by(id=first_loop_id, person_id=person_id).one()
            assert loop.loop_type == "follow_up"
            assert loop.status == "open"
            assert loop.deadline_at is None
            assert "within two weeks" in loop.description
            assert "does not mean an appointment has been booked" in loop.description
            assert loop.evidence[0]["evidence_id"] == first["evidence_id"]
            assert db.query(OpenLoopOccurrence).filter_by(person_id=person_id, source_id=loop.source_id).count() == 1
            assert db.query(OpenLoopEvent).filter_by(person_id=person_id, loop_id=loop.id).count() == 1
            with pytest.raises(HTTPException) as blocked:
                delete_uploaded_document(first["evidence_id"], _request(person_id, caregiver_id), db)
            assert blocked.value.status_code == 409
    finally:
        engine.dispose()


def test_postgres_document_status_reports_queued_upload_without_claiming_processing_success():
    """A persisted upload with queued work is not represented as processed."""
    engine = create_engine(DATABASE_URL, pool_pre_ping=True)
    Session = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    suffix = uuid.uuid4().hex
    person_id = f"doc-status-person-{suffix}"
    caregiver_id = f"doc-status-caregiver-{suffix}"
    try:
        with Session() as db:
            db.add(Person(id=person_id, name="Document status fixture"))
            db.flush()
            db.add(Caregiver(id=caregiver_id, name="Document status caregiver", relationship="family", person_id=person_id))
            db.commit()

        with Session() as db:
            uploaded = _upload_document_for_lifecycle(
                db, person_id, caregiver_id, "hospital-discharge.txt",
                b"Discharge instructions are preserved in the original file.",
            )
            assert uploaded["persisted"] is True

        with Session() as db:
            status = list_document_processing_status(_request(person_id, caregiver_id), 10, db)
            assert status["count"] == 1
            item = status["items"][0]
            assert item["evidence_id"] == uploaded["evidence_id"]
            assert item["processing_status"] == "queued"
            assert item["written_to_lcr"] is False
            assert item["review_required"] is False
            assert item["document_name"] == "hospital-discharge.txt"
    finally:
        engine.dispose()


def test_postgres_document_medication_conflict_creates_professional_question_without_changing_medication():
    """A source-grounded discontinuation candidate creates a question, not a medication change."""
    # This is a deterministic PostgreSQL persistence/reconciliation test.
    # It calls the source-grounded conflict persistence boundary directly;
    # live Qwen inference is covered by its separate acceptance workflow.
    engine = create_engine(DATABASE_URL, pool_pre_ping=True)
    Session = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    suffix = uuid.uuid4().hex
    person_id = f"doc-med-conflict-person-{suffix}"
    caregiver_id = f"doc-med-conflict-caregiver-{suffix}"
    medication_id = f"medication-{suffix}"
    quote = "Aspirin was discontinued at hospital discharge."
    raw = (quote + " " + suffix).encode("utf-8")
    try:
        with Session() as db:
            db.add(Person(id=person_id, name="Medication conflict fixture"))
            db.flush()
            db.add(Caregiver(id=caregiver_id, name="Medication conflict caregiver", relationship="family", person_id=person_id))
            db.add(CareAssertion(
                person_id=person_id,
                subject_type="medication",
                subject_id=medication_id,
                field="name",
                assertion_kind="current_state",
                asserted_value="Aspirin",
                source_label="Previously reviewed medication record",
                source_text="Caregiver-reviewed medication name.",
                evidence_ids=[],
                assertion_status="accepted",
                epistemic_state="reported",
                review_after_days=30,
                created_by_caregiver_id=caregiver_id,
            ))
            paused_status = CareAssertion(
                person_id=person_id,
                subject_type="medication",
                subject_id=medication_id,
                field="medication_status",
                assertion_kind="current_state",
                asserted_value="paused",
                source_label="Previously reviewed medication record",
                source_text="Caregiver-reviewed paused medication status.",
                evidence_ids=[],
                assertion_status="accepted",
                epistemic_state="reported",
                review_after_days=30,
                created_by_caregiver_id=caregiver_id,
            )
            db.add(paused_status)
            db.commit()
            paused_status_id = paused_status.id

        from app.api.care_continuity import current_medication_records
        with Session() as db:
            projection = current_medication_records(_request(person_id, caregiver_id), db, include_inactive=True)
            assert any(item.get("medication_id") == medication_id for item in projection.get("medications", []))

        with Session() as db:
            uploaded = _upload_document_for_lifecycle(db, person_id, caregiver_id, "discharge-summary.txt", raw)
            duplicate = _upload_document_for_lifecycle(db, person_id, caregiver_id, "discharge-summary-copy.txt", raw)
            first_upload = db.query(EvidenceUpload).filter_by(evidence_id=uploaded["evidence_id"]).one()
            duplicate_upload = db.query(EvidenceUpload).filter_by(evidence_id=duplicate["evidence_id"]).one()
            candidate = {
                "field_type": "medication",
                "subject": "Aspirin",
                "observation": quote,
                "source_quote": quote,
                "page_number": 4,
            }
            medication_record = {
                "medication_id": medication_id,
                "reported_status": "paused",
                "name": "Aspirin",
                "dose": "81 mg",
                "evidence_ids": [],
                "review_after_days": 30,
            }
            first_question_id = _persist_medication_document_conflict_question(
                db,
                person_id=person_id,
                caregiver_id=caregiver_id,
                evidence_id=uploaded["evidence_id"],
                analysis_id="analysis-" + suffix,
                upload=first_upload,
                candidate=candidate,
                medication_record=medication_record,
            )
            duplicate_question_id = _persist_medication_document_conflict_question(
                db,
                person_id=person_id,
                caregiver_id=caregiver_id,
                evidence_id=duplicate["evidence_id"],
                analysis_id="analysis-copy-" + suffix,
                upload=duplicate_upload,
                candidate=candidate,
                medication_record=medication_record,
            )
            assert first_question_id == duplicate_question_id
            db.commit()

        with Session() as db:
            question = db.query(OpenQuestion).filter_by(id=first_question_id, person_id=person_id).one()
            assert question.subject_type == "medication"
            assert question.subject_id == medication_id
            assert question.claim_id == paused_status_id
            assert question.intended_answerer_role == "professional"
            assert question.necessity == "necessary"
            assert question.status == "open"
            assert question.priority.value == "high"
            from app.services.care_continuity import has_valid_caregiver_necessity
            assert has_valid_caregiver_necessity(question, db, person_id) is True
            assert uploaded["evidence_id"] in question.evidence_ids
            status = list_document_processing_status(_request(person_id, caregiver_id), 10, db)
            assert status["items"][0]["medication_conflict"] is True
            assert status["items"][0]["medication_report_saved"] is False
            assert question.context[0]["source_sha256"] == first_upload.sha256
            assert question.context[0]["existing_medication_review_after_days"] == 30
            assert "prescribing clinician or pharmacist" in question.question
            assert "has not advised stopping" in question.question
            assert db.query(CareAssertion).filter_by(
                person_id=person_id,
                subject_id=medication_id,
                field="medication_status",
            ).count() == 1
    finally:
        engine.dispose()


def test_postgres_corrected_filename_suggests_predecessor_without_auto_linking():
    """A normalized filename match is a suggestion only; the original relationship remains unchanged."""
    engine = create_engine(DATABASE_URL, pool_pre_ping=True)
    Session = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    suffix = uuid.uuid4().hex
    person_id = f"doc-version-suggestion-person-{suffix}"
    caregiver_id = f"doc-version-suggestion-caregiver-{suffix}"
    try:
        with Session() as db:
            db.add(Person(id=person_id, name="Document version suggestion fixture"))
            db.flush()
            db.add(Caregiver(id=caregiver_id, name="Document version suggestion caregiver", relationship="family", person_id=person_id))
            db.commit()

        with Session() as db:
            original = _upload_document_for_lifecycle(
                db, person_id, caregiver_id, "Hospital discharge package.pdf",
                b"Original discharge date: Monday. Medication status: active.",
            )
            duplicate_copy = _upload_document_for_lifecycle(
                db, person_id, caregiver_id, "Hospital discharge package copy.pdf",
                b"Original discharge date: Monday. Medication status: active.",
            )
            assert duplicate_copy["duplicate_detected"] is True
            assert duplicate_copy["duplicate_of_evidence_id"] == original["evidence_id"]
            corrected = _upload_document_for_lifecycle(
                db, person_id, caregiver_id, "Hospital discharge package corrected.pdf",
                b"Corrected discharge date: Tuesday. Medication status: discontinued.",
            )
            assert corrected["duplicate_detected"] is False
            assert corrected["possible_version_of_evidence_id"] == original["evidence_id"], (
                "a retained duplicate copy must not displace the canonical original as the version predecessor"
            )

        with Session() as db:
            original_row = db.query(Evidence).filter_by(id=original["evidence_id"], person_id=person_id).one()
            corrected_row = db.query(Evidence).filter_by(id=corrected["evidence_id"], person_id=person_id).one()
            assert corrected_row.parent_evidence_id is None
            metadata = json.loads(corrected_row.extra_metadata or "{}")
            assert metadata["possible_version_of_evidence_id"] == original_row.id
            assert metadata["possible_version_suggestion_reason"] == "normalized_filename_match"
    finally:
        engine.dispose()


def test_postgres_transient_page_failure_is_counted_and_eventually_stops_retrying(monkeypatch):
    """Repeated identical OCR timeouts remain partial and exhaust a bounded page retry budget."""
    from app.api import document_lifecycle

    engine = create_engine(DATABASE_URL, pool_pre_ping=True)
    Session = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    suffix = uuid.uuid4().hex
    person_id = f"doc-page-retry-person-{suffix}"
    caregiver_id = f"doc-page-retry-caregiver-{suffix}"
    calls = {"count": 0}
    timeout_marker = "[Page 1 OCR]\n[Page not processed: OCR engine error]"

    def fail_ocr(_upload, _content, _evidence, **_kwargs):
        calls["count"] += 1
        return timeout_marker, "fault-injected-ocr-timeout"

    try:
        with Session() as db:
            db.add(Person(id=person_id, name="Page retry fixture"))
            db.flush()
            db.add(Caregiver(id=caregiver_id, name="Page retry caregiver", relationship="family", person_id=person_id))
            db.commit()

        with Session() as db:
            uploaded = _upload_document_for_lifecycle(
                db, person_id, caregiver_id, "page-failure.txt",
                b"Original document bytes remain unchanged during OCR timeout retries.",
            )

        monkeypatch.setattr(document_lifecycle, "_extract", fail_ocr)
        with Session() as db:
            first = extract_saved_document(uploaded["evidence_id"], _request(person_id, caregiver_id), db)
            assert first["extraction_status"] == "partial"
            assert first["retryable_page_numbers"] == [1]
            assert first["page_retry_attempts"] == {"1": 1}

        for expected_attempt in range(2, 8):
            with Session() as db:
                result = extract_saved_document(uploaded["evidence_id"], _request(person_id, caregiver_id), db)
                assert result["extraction_status"] == "partial"
                assert result["page_retry_attempts"] == {"1": expected_attempt}
                if expected_attempt < 7:
                    assert result["retryable_page_numbers"] == [1]
                    assert result["retry_exhausted_page_numbers"] == []
                else:
                    assert result["retryable_page_numbers"] == []
                    assert result["retry_exhausted_page_numbers"] == [1]

        with Session() as db:
            exhausted = extract_saved_document(uploaded["evidence_id"], _request(person_id, caregiver_id), db)
            assert exhausted["page_retry_attempts"] == {"1": 7}
            assert exhausted["retry_exhausted_page_numbers"] == [1]
            assert calls["count"] == 7
            stored_upload = db.query(EvidenceUpload).filter_by(evidence_id=uploaded["evidence_id"]).one()
            assert bytes(stored_upload.content) == b"Original document bytes remain unchanged during OCR timeout retries."
    finally:
        engine.dispose()



def test_postgres_document_upload_compensates_external_binary_after_implicit_flush_failure(monkeypatch):
    """A failed implicit savepoint flush must roll back metadata and delete the S3 object."""
    from app.api import collaboration as collaboration_api

    engine = create_engine(DATABASE_URL, pool_pre_ping=True)
    Session = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    suffix = uuid.uuid4().hex
    person_id = f"doc-flush-failure-person-{suffix}"
    caregiver_id = f"doc-flush-failure-caregiver-{suffix}"
    storage_key = f"ci-document-flush-failure/{suffix}"
    deleted_objects = []
    stored_evidence_ids = []
    flush_calls = 0

    def fake_store_document_binary(*, person_id, evidence_id, data, mime_type):
        stored_evidence_ids.append(evidence_id)
        return {
            "content": None,
            "storage_backend": "s3",
            "storage_key": storage_key,
            "size_bytes": len(data),
            "sha256": hashlib.sha256(data).hexdigest(),
        }

    def record_delete(storage_backend, key, **kwargs):
        deleted_objects.append((
            storage_backend,
            key,
            kwargs.get("expected_person_id"),
            kwargs.get("expected_evidence_id"),
        ))

    try:
        with Session() as db:
            db.add(Person(id=person_id, name="Document flush failure fixture"))
            db.flush()
            db.add(Caregiver(
                id=caregiver_id,
                name="Document flush failure caregiver",
                relationship="family",
                person_id=person_id,
            ))
            db.commit()
            # Create the access grant before patching Session.flush. The test
            # must fail the second flush inside upload_evidence(), not the
            # fixture's unrelated caregiver-access setup flush.
            _ensure_test_caregiver_access(db, person_id, caregiver_id)
            db.commit()

        monkeypatch.setattr(collaboration_api, "store_document_binary", fake_store_document_binary)
        monkeypatch.setattr(collaboration_api, "delete_document_object", record_delete)

        with Session() as db:
            original_flush = db.flush

            def fail_second_flush(*args, **kwargs):
                nonlocal flush_calls
                flush_calls += 1
                if flush_calls == 2:
                    # The upload's initial Evidence flush succeeds. This
                    # PostgreSQL error simulates begin_nested() failing while
                    # flushing the pending EvidenceUpload metadata.
                    db.execute(text("SELECT 1 / 0"))
                return original_flush(*args, **kwargs)

            monkeypatch.setattr(db, "flush", fail_second_flush)
            with pytest.raises(HTTPException) as failure:
                _upload_document_for_lifecycle(
                    db,
                    person_id,
                    caregiver_id,
                    "flush-failure-discharge-note.txt",
                    b"Synthetic CI bytes for external-object compensation",
                )
            assert failure.value.status_code == 503
            assert flush_calls >= 2

        assert deleted_objects == [(
            "s3",
            storage_key,
            person_id,
            stored_evidence_ids[0],
        )]

        with Session() as verify:
            assert verify.query(Evidence).filter_by(person_id=person_id).count() == 0
            assert verify.query(EvidenceUpload).join(Evidence).filter(
                Evidence.person_id == person_id
            ).count() == 0
            assert verify.query(QwenBackgroundJob).filter_by(person_id=person_id).count() == 0
    finally:
        engine.dispose()



def test_postgres_invited_caregiver_can_retrieve_shared_document_and_respects_document_only_scope():
    suffix = uuid.uuid4().hex[:10]
    owner_email = f"primary-shared-doc-{suffix}@example.test"
    invite_email = f"shared-doc-{suffix}@example.test"
    with TestClient(app) as client:
        owner = client.post(
            "/api/v1/sessions/anonymous",
            json={"caregiver_name": "Primary caregiver"},
        )
        assert owner.status_code == 201, owner.text
        owner_body = owner.json()
        owner_headers = {"Authorization": f"Bearer {owner_body['access_token']}"}
        person_id = owner_body["person"]["id"]
        primary_caregiver_id = owner_body["caregiver"]["id"]

        account = client.post(
            "/api/v1/accounts",
            headers=owner_headers,
            json={"email": owner_email, "password": "primary-shared-doc-password-456"},
        )
        assert account.status_code == 201, account.text
        invitation = client.post(
            "/api/v1/caregiver-access/invitations",
            headers=owner_headers,
            json={"email": invite_email, "expires_in_days": 7},
        )
        assert invitation.status_code == 201, invitation.text
        accepted = client.post(
            "/api/v1/caregiver-access/invitations/accept",
            json={
                "token": invitation.json()["invitation_token"],
                "email": invite_email,
                "password": "shared-doc-recipient-password-456",
                "name": "Second caregiver",
            },
        )
        assert accepted.status_code == 201, accepted.text
        collaborator_id = accepted.json()["caregiver_id"]
        collaborator_headers = {"Authorization": f"Bearer {accepted.json()['access_token']}"}

        original = b"The room was quiet after lunch. This is a synthetic shared-care document."
        uploaded = client.post(
            "/api/v1/upload",
            headers=owner_headers,
            data={
                "person_id": person_id,
                "caregiver_id": primary_caregiver_id,
                "evidence_type": "document",
            },
            files={"file": (f"shared-note-{suffix}.txt", original, "text/plain")},
        )
        assert uploaded.status_code == 201, uploaded.text
        evidence_id = uploaded.json()["evidence_id"]

        extracted = client.post(
            f"/api/v1/documents/{evidence_id}/extract",
            headers=owner_headers,
            json={},
        )
        assert extracted.status_code == 201, extracted.text
        analysis_id = extracted.json()["analysis_id"]

        shared_analysis = client.get(
            f"/api/v1/documents/analyses/{analysis_id}",
            headers=collaborator_headers,
        )
        assert shared_analysis.status_code == 200, shared_analysis.text
        assert shared_analysis.json()["extracted_text"] == original.decode("utf-8")

        shared_status = client.get(
            "/api/v1/documents/status",
            headers=collaborator_headers,
        )
        assert shared_status.status_code == 200, shared_status.text
        assert any(item["evidence_id"] == evidence_id for item in shared_status.json()["items"])

        shared_download = client.get(
            f"/api/v1/upload/{evidence_id}",
            headers=collaborator_headers,
        )
        assert shared_download.status_code == 200, shared_download.text
        assert shared_download.content == original

        shared_intelligence = client.get(
            "/api/v1/documents/intelligence",
            headers=collaborator_headers,
        )
        assert shared_intelligence.status_code == 200, shared_intelligence.text
        assert any(item["source_evidence_id"] == evidence_id for item in shared_intelligence.json()["items"])

        restricted = client.patch(
            f"/api/v1/caregiver-access/members/{collaborator_id}/access-scope",
            headers=owner_headers,
            json={"access_scope": "documents_only"},
        )
        assert restricted.status_code == 200, restricted.text

        # Document-only access preserves authorized document retrieval but
        # blocks Companion and the rest of the care record.
        still_shared = client.get(
            f"/api/v1/documents/analyses/{analysis_id}",
            headers=collaborator_headers,
        )
        assert still_shared.status_code == 200, still_shared.text
        still_downloadable = client.get(
            f"/api/v1/upload/{evidence_id}",
            headers=collaborator_headers,
        )
        assert still_downloadable.status_code == 200, still_downloadable.text
        blocked_companion = client.post(
            "/api/v1/conversation/message",
            headers=collaborator_headers,
            json={"person_id": person_id, "text": "What is in the care record?"},
        )
        assert blocked_companion.status_code == 403, blocked_companion.text
        blocked_events = client.get(
            f"/api/v1/events/{person_id}",
            headers=collaborator_headers,
        )
        assert blocked_events.status_code == 403, blocked_events.text


def test_postgres_document_upload_rolls_back_when_binary_storage_fails(monkeypatch):
    """A failed object-store write must leave no evidence, binary pointer, or intake job."""
    from app.api import collaboration as collaboration_api

    engine = create_engine(DATABASE_URL, pool_pre_ping=True)
    Session = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    suffix = uuid.uuid4().hex
    person_id = f"doc-storage-failure-person-{suffix}"
    caregiver_id = f"doc-storage-failure-caregiver-{suffix}"

    def fail_storage(**kwargs):
        raise ConnectionError("object storage temporarily unavailable")

    try:
        with Session() as db:
            db.add(Person(id=person_id, name="Document storage failure fixture"))
            db.flush()
            db.add(Caregiver(
                id=caregiver_id,
                name="Document storage failure caregiver",
                relationship="family",
                person_id=person_id,
            ))
            db.flush()
            _ensure_test_caregiver_access(db, person_id, caregiver_id)
            db.commit()

        monkeypatch.setattr(collaboration_api, "store_document_binary", fail_storage)
        with Session() as db:
            with pytest.raises(HTTPException) as failure:
                _upload_document_for_lifecycle(
                    db,
                    person_id,
                    caregiver_id,
                    "storage-failure-discharge-note.txt",
                    b"Original file must not be reported as saved when storage is unavailable.",
                )
            assert failure.value.status_code == 503
            assert "Nothing was marked as saved" in failure.value.detail

        with Session() as verify:
            assert verify.query(Evidence).filter_by(person_id=person_id).count() == 0
            assert verify.query(EvidenceUpload).join(Evidence).filter(
                Evidence.person_id == person_id
            ).count() == 0
            assert verify.query(QwenBackgroundJob).filter_by(person_id=person_id).count() == 0
    finally:
        engine.dispose()


def test_postgres_older_document_retry_cannot_overwrite_a_newer_extraction(monkeypatch):
    """A retry that finishes late must return the newer committed extraction."""
    engine = create_engine(DATABASE_URL, pool_pre_ping=True)
    Session = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    suffix = uuid.uuid4().hex
    person_id = f"doc-stale-retry-person-{suffix}"
    caregiver_id = f"doc-stale-retry-caregiver-{suffix}"
    writer = PdfWriter()
    writer.add_blank_page(width=612, height=792)
    writer.add_blank_page(width=612, height=792)
    pdf_buffer = BytesIO()
    writer.write(pdf_buffer)
    original = pdf_buffer.getvalue()
    try:
        with Session() as db:
            db.add(Person(id=person_id, name="Concurrent document retry fixture"))
            db.flush()
            db.add(Caregiver(
                id=caregiver_id, name="Document retry caregiver",
                relationship="family", person_id=person_id,
            ))
            db.commit()

        with Session() as db:
            upload = _upload_document_for_lifecycle(
                db, person_id, caregiver_id, "concurrent-retry.pdf", original
            )
            evidence_id = upload["evidence_id"]
            source_text = (
                "[Page 1]\nOriginal page one.\n"
                "[Page 2 OCR]\n[Page not processed: OCR engine error]"
            )
            metadata = {
                "kind": "document_extraction_v1",
                "mime_type": "application/pdf",
                "filename": "concurrent-retry.pdf",
                "binary_sha256": hashlib.sha256(original).hexdigest(),
                "source_text_sha256": hashlib.sha256(source_text.strip().encode("utf-8")).hexdigest(),
                "page_count": 2,
                "processed_page_numbers": [1],
                "unreadable_page_numbers": [],
                "extraction_method": "tesseract_ocr",
                "extraction_attempt_count": 1,
                "document_intelligence": {"status": "reviewed"},
            }
            analysis = CaptureAnalysis(
                id=f"doc-stale-retry-analysis-{suffix}",
                person_id=person_id,
                caregiver_id=caregiver_id,
                source_evidence_id=evidence_id,
                source_text=source_text,
                extraction_status="partial",
                candidates=metadata,
                review_history=[],
            )
            db.add(analysis)
            db.commit()
            analysis_id = analysis.id

        def finish_older_retry(*args, **kwargs):
            # Simulate a newer request committing while the older OCR work is
            # outside the row lock. The late retry must not replace this result.
            with Session() as newer_db:
                current = newer_db.query(CaptureAnalysis).filter_by(
                    id=analysis_id, person_id=person_id,
                    source_evidence_id=evidence_id,
                ).with_for_update().one()
                newer_text = "[Page 1]\nNewer committed extraction.\n[Page 2 OCR]\nNewer page two."
                newer_metadata = dict(current.candidates)
                newer_metadata["source_text_sha256"] = hashlib.sha256(
                    newer_text.strip().encode("utf-8")
                ).hexdigest()
                newer_metadata["newer_request_marker"] = "committed-before-older-retry"
                newer_metadata["processed_page_numbers"] = [1, 2]
                replacement = CaptureAnalysis(
                    id=f"doc-stale-retry-replacement-{suffix}",
                    person_id=person_id,
                    caregiver_id=caregiver_id,
                    source_evidence_id=evidence_id,
                    source_text=newer_text,
                    extraction_status="available",
                    candidates=newer_metadata,
                    review_history=[],
                )
                newer_db.add(replacement)
                newer_db.flush()
                current_metadata = dict(current.candidates)
                current_metadata["superseded_by_analysis_id"] = replacement.id
                current.candidates = current_metadata
                newer_db.commit()
            return (
                "[Page 1]\nOriginal page one.\n[Page 2 OCR]\nLate older retry result.",
                "tesseract_ocr",
            )

        monkeypatch.setattr(lifecycle_module, "_extract", finish_older_retry)
        with Session() as retry_db:
            result = extract_saved_document(
                evidence_id, _request(person_id, caregiver_id), retry_db
            )

        assert result["analysis_id"] == f"doc-stale-retry-replacement-{suffix}"
        assert result["extraction_status"] == "available"
        # The extraction endpoint returns bounded metadata, not the raw source text.
        # Verify the winning extraction from its persisted PostgreSQL row below.
        assert "extracted_text" not in result
        with Session() as verify_db:
            superseded = verify_db.query(CaptureAnalysis).filter_by(id=analysis_id).one()
            saved = verify_db.query(CaptureAnalysis).filter_by(
                id=f"doc-stale-retry-replacement-{suffix}",
                person_id=person_id, source_evidence_id=evidence_id,
            ).one()
            assert superseded.candidates["superseded_by_analysis_id"] == saved.id
            assert saved.candidates["newer_request_marker"] == "committed-before-older-retry"
            assert "Newer committed extraction." in saved.source_text
            assert saved.extraction_status == "available"
    finally:
        engine.dispose()

def test_postgres_upload_idempotent_replay_reports_persisted_extraction_state():
    """A retry receipt must reflect the committed extraction, not hard-code pending."""
    suffix = uuid.uuid4().hex
    payload = b"PostgreSQL durable extraction replay fixture. Follow-up appointment requested."
    ingestion_key = f"pg-document-replay-{suffix}"
    with TestClient(app) as client:
        session = client.post(
            "/api/v1/sessions/anonymous",
            json={"caregiver_name": "Document replay caregiver"},
        )
        assert session.status_code == 201, session.text
        body = session.json()
        headers = {"Authorization": f"Bearer {body['access_token']}"}
        form = {
            "person_id": body["person"]["id"],
            "caregiver_id": body["caregiver"]["id"],
            "evidence_type": "document",
            "ingestion_key": ingestion_key,
        }
        first = client.post(
            "/api/v1/upload",
            headers=headers,
            data=form,
            files={"file": ("replay-note.txt", payload, "text/plain")},
        )
        assert first.status_code == 201, first.text
        evidence_id = first.json()["evidence_id"]
        assert first.json()["persisted"] is True
        assert first.json()["source_integrity"]["text_extraction_status"] == "server_extraction_pending"

        extracted = client.post(
            f"/api/v1/documents/{evidence_id}/extract",
            headers=headers,
            json={},
        )
        assert extracted.status_code == 201, extracted.text
        assert extracted.json()["extraction_status"] == "available"

        replay = client.post(
            "/api/v1/upload",
            headers=headers,
            data=form,
            files={"file": ("replay-note.txt", payload, "text/plain")},
        )
        assert replay.status_code == 201, replay.text
        receipt = replay.json()
        assert receipt["evidence_id"] == evidence_id
        assert receipt["persisted"] is True
        assert receipt["idempotent_replay"] is True
        assert receipt["source_integrity"]["text_extraction_available"] is True
        assert receipt["source_integrity"]["text_extraction_status"] == "available"

        retrieved = client.get(
            f"/api/v1/documents/analyses/{extracted.json()['analysis_id']}",
            headers=headers,
        )
        assert retrieved.status_code == 200, retrieved.text
        assert retrieved.json()["extracted_text"] == payload.decode("utf-8")


def test_postgres_concurrent_same_upload_retry_key_creates_one_evidence_row():
    """Concurrent retries of one client capture key must converge on one durable row."""
    suffix = uuid.uuid4().hex
    payload = b"Concurrent upload idempotency fixture. Original bytes must be stored once."
    ingestion_key = f"pg-concurrent-upload-{suffix}"
    with TestClient(app) as client:
        session = client.post(
            "/api/v1/sessions/anonymous",
            json={"caregiver_name": "Concurrent upload caregiver"},
        )
        assert session.status_code == 201, session.text
        body = session.json()
        headers = {"Authorization": f"Bearer {body['access_token']}"}
        form = {
            "person_id": body["person"]["id"],
            "caregiver_id": body["caregiver"]["id"],
            "evidence_type": "document",
            "ingestion_key": ingestion_key,
        }

        def submit():
            return client.post(
                "/api/v1/upload",
                headers=headers,
                data=form,
                files={"file": ("concurrent-note.txt", payload, "text/plain")},
            )

        # Both requests begin independently. PostgreSQL's transaction-scoped
        # idempotency lock must make the second request observe the first commit.
        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(submit), pool.submit(submit)]
            responses = [future.result(timeout=45) for future in futures]

        assert [response.status_code for response in responses] == [201, 201], [
            response.text for response in responses
        ]
        receipts = [response.json() for response in responses]
        evidence_ids = {receipt["evidence_id"] for receipt in receipts}
        assert len(evidence_ids) == 1
        assert all(receipt["persisted"] is True for receipt in receipts)
        assert sorted(receipt["idempotent_replay"] for receipt in receipts) == [False, True]
        assert all(receipt["sha256"] == hashlib.sha256(payload).hexdigest() for receipt in receipts)

        evidence_id = next(iter(evidence_ids))
        stored = client.get(f"/api/v1/upload/{evidence_id}", headers=headers)
        assert stored.status_code == 200, stored.text
        assert stored.content == payload


def test_postgres_upload_retry_key_rejects_changed_payload_without_mutating_original():
    """A retry token cannot be repurposed to replace the bytes it originally saved."""
    suffix = uuid.uuid4().hex
    ingestion_key = f"pg-upload-payload-conflict-{suffix}"
    original = b"Original caregiver document bytes. These must remain immutable."
    changed = b"Different bytes submitted with the same retry key."
    with TestClient(app) as client:
        created = client.post(
            "/api/v1/sessions/anonymous",
            json={"caregiver_name": "Upload conflict caregiver"},
        )
        assert created.status_code == 201, created.text
        body = created.json()
        headers = {"Authorization": f"Bearer {body['access_token']}"}
        form = {
            "person_id": body["person"]["id"],
            "caregiver_id": body["caregiver"]["id"],
            "evidence_type": "document",
            "ingestion_key": ingestion_key,
        }
        saved = client.post(
            "/api/v1/upload",
            headers=headers,
            data=form,
            files={"file": ("immutable-note.txt", original, "text/plain")},
        )
        assert saved.status_code == 201, saved.text
        evidence_id = saved.json()["evidence_id"]

        conflict = client.post(
            "/api/v1/upload",
            headers=headers,
            data=form,
            files={"file": ("immutable-note.txt", changed, "text/plain")},
        )
        assert conflict.status_code == 409, conflict.text

        retrieved = client.get(f"/api/v1/upload/{evidence_id}", headers=headers)
        assert retrieved.status_code == 200, retrieved.text
        assert retrieved.content == original
        replay = client.post(
            "/api/v1/upload",
            headers=headers,
            data=form,
            files={"file": ("immutable-note.txt", original, "text/plain")},
        )
        assert replay.status_code == 201, replay.text
        assert replay.json()["evidence_id"] == evidence_id
        assert replay.json()["idempotent_replay"] is True
