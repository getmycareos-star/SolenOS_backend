from __future__ import annotations

import hashlib
import io
from types import SimpleNamespace

import pytest

from app.services import document_binary_storage as storage


class FakeS3:
    def __init__(self):
        self.objects = {}
        self.put_calls = []
        self.delete_calls = []

    def put_object(self, **kwargs):
        self.put_calls.append(kwargs)
        self.objects[(kwargs["Bucket"], kwargs["Key"])] = bytes(kwargs["Body"])

    def get_object(self, **kwargs):
        return {"Body": io.BytesIO(self.objects[(kwargs["Bucket"], kwargs["Key"])])}

    def delete_object(self, **kwargs):
        self.delete_calls.append(kwargs)
        self.objects.pop((kwargs["Bucket"], kwargs["Key"]), None)


def test_postgres_storage_remains_a_durable_compatible_fallback(monkeypatch):
    monkeypatch.setenv("DOCUMENT_STORAGE_BACKEND", "postgres")
    payload = b"original discharge document"
    stored = storage.store_document_binary(
        person_id="person-1",
        evidence_id="evidence-1",
        data=payload,
        mime_type="text/plain",
    )
    assert stored["storage_backend"] == "postgres"
    assert stored["storage_key"] is None
    assert stored["content"] == payload
    row = SimpleNamespace(
        storage_backend="postgres",
        storage_key=None,
        person_id="person-1",
        content=stored["content"],
        size_bytes=stored["size_bytes"],
        sha256=stored["sha256"],
    )
    assert storage.read_document_binary(row, expected_person_id=row.person_id) == payload
    storage.delete_document_binary(row, expected_person_id=row.person_id)


def test_s3_storage_writes_reads_verifies_and_deletes_original_binary(monkeypatch):
    monkeypatch.setenv("DOCUMENT_STORAGE_BACKEND", "s3")
    monkeypatch.setenv("DOCUMENT_S3_BUCKET", "solenos-care-documents")
    client = FakeS3()
    monkeypatch.setattr(storage, "_s3_client", lambda: client)
    payload = b"original object storage bytes"

    stored = storage.store_document_binary(
        person_id="person-1",
        evidence_id="evidence-2",
        data=payload,
        mime_type="application/pdf",
    )
    assert stored["storage_backend"] == "s3"
    assert stored["content"] == payload
    assert stored["storage_key"] == "care-records/person-1/documents/evidence-2"
    assert client.put_calls[0]["Metadata"]["sha256"] == hashlib.sha256(payload).hexdigest()

    row = SimpleNamespace(
        storage_backend=stored["storage_backend"],
        evidence_id="evidence-2",
        person_id="person-1",
        storage_key=stored["storage_key"],
        content=stored["content"],
        size_bytes=stored["size_bytes"],
        sha256=stored["sha256"],
    )
    assert storage.read_document_binary(row, expected_person_id=row.person_id) == payload
    storage.delete_document_binary(row, expected_person_id=row.person_id)
    assert client.delete_calls == [{
        "Bucket": "solenos-care-documents",
        "Key": stored["storage_key"],
    }]


def test_s3_object_can_be_restored_from_the_postgresql_recovery_copy(monkeypatch):
    monkeypatch.setenv("DOCUMENT_STORAGE_BACKEND", "s3")
    monkeypatch.setenv("DOCUMENT_S3_BUCKET", "solenos-care-documents")
    client = FakeS3()
    monkeypatch.setattr(storage, "_s3_client", lambda: client)
    payload = b"backup recovery document"
    stored = storage.store_document_binary(
        person_id="person-2",
        evidence_id="evidence-recovery",
        data=payload,
        mime_type="application/pdf",
    )
    row = SimpleNamespace(
        evidence_id="evidence-recovery",
        person_id="person-2",
        storage_backend="s3",
        storage_key=stored["storage_key"],
        content=stored["content"],
        mime_type="application/pdf",
        size_bytes=stored["size_bytes"],
        sha256=stored["sha256"],
    )
    storage.delete_document_binary(row, expected_person_id=row.person_id)
    assert ("solenos-care-documents", stored["storage_key"]) not in client.objects
    restored = storage.restore_document_binary_from_database(row, expected_person_id=row.person_id)
    assert restored == payload
    assert storage.read_document_binary(row, expected_person_id=row.person_id) == payload


def test_s3_missing_object_is_recovered_automatically_from_verified_postgres_copy(monkeypatch):
    monkeypatch.setenv("DOCUMENT_STORAGE_BACKEND", "s3")
    monkeypatch.setenv("DOCUMENT_S3_BUCKET", "solenos-care-documents")
    client = FakeS3()
    monkeypatch.setattr(storage, "_s3_client", lambda: client)
    payload = b"recover after object deletion"
    stored = storage.store_document_binary(
        person_id="person-recovery",
        evidence_id="evidence-auto-recovery",
        data=payload,
        mime_type="application/pdf",
    )
    row = SimpleNamespace(
        evidence_id="evidence-auto-recovery",
        person_id="person-recovery",
        storage_backend="s3",
        storage_key=stored["storage_key"],
        content=stored["content"],
        mime_type="application/pdf",
        size_bytes=stored["size_bytes"],
        sha256=stored["sha256"],
    )

    storage.delete_document_binary(row, expected_person_id=row.person_id)
    assert storage.read_document_binary(row, expected_person_id=row.person_id) == payload
    assert client.objects[("solenos-care-documents", stored["storage_key"])] == payload
    assert len(client.put_calls) == 2


def test_s3_network_errors_do_not_trigger_database_object_recreation(monkeypatch):
    monkeypatch.setenv("DOCUMENT_STORAGE_BACKEND", "s3")
    monkeypatch.setenv("DOCUMENT_S3_BUCKET", "solenos-care-documents")

    class UnavailableS3:
        def get_object(self, **kwargs):
            raise ConnectionError("object storage temporarily unavailable")

    monkeypatch.setattr(storage, "_s3_client", lambda: UnavailableS3())
    row = SimpleNamespace(
        evidence_id="evidence-network-error",
        person_id="person",
        storage_backend="s3",
        storage_key="care-records/person/documents/evidence-network-error",
        content=b"valid recovery copy",
        mime_type="application/pdf",
        size_bytes=len(b"valid recovery copy"),
        sha256=hashlib.sha256(b"valid recovery copy").hexdigest(),
    )
    with pytest.raises(ConnectionError, match="temporarily unavailable"):
        storage.read_document_binary(row, expected_person_id=row.person_id)


def test_s3_storage_fails_closed_when_bucket_credentials_are_missing(monkeypatch):
    monkeypatch.setenv("DOCUMENT_STORAGE_BACKEND", "s3")
    for name in (
        "DOCUMENT_S3_ENDPOINT",
        "DOCUMENT_S3_REGION",
        "DOCUMENT_S3_ACCESS_KEY_ID",
        "DOCUMENT_S3_SECRET_ACCESS_KEY",
        "DOCUMENT_S3_BUCKET",
    ):
        monkeypatch.delenv(name, raising=False)
    storage._s3_client.cache_clear()
    with pytest.raises(RuntimeError, match="configuration is incomplete"):
        storage.store_document_binary(
            person_id="person-1",
            evidence_id="evidence-3",
            data=b"must not be silently stored in the wrong backend",
            mime_type="application/pdf",
        )


def test_s3_storage_rejects_corrupt_original_bytes(monkeypatch):
    monkeypatch.setenv("DOCUMENT_STORAGE_BACKEND", "s3")
    monkeypatch.setenv("DOCUMENT_S3_BUCKET", "solenos-care-documents")
    client = FakeS3()
    monkeypatch.setattr(storage, "_s3_client", lambda: client)
    client.objects[("solenos-care-documents", "care-records/person/documents/evidence-corrupt")] = b"corrupt"
    row = SimpleNamespace(
        evidence_id="evidence-corrupt",
        person_id="person",
        storage_backend="s3",
        storage_key="care-records/person/documents/evidence-corrupt",
        size_bytes=7,
        sha256=hashlib.sha256(b"expected").hexdigest(),
        content=None,
    )
    with pytest.raises(RuntimeError, match="checksum"):
        storage.read_document_binary(row, expected_person_id=row.person_id)


def test_read_only_verification_never_repairs_a_missing_s3_object(monkeypatch):
    monkeypatch.setenv("DOCUMENT_STORAGE_BACKEND", "s3")
    monkeypatch.setenv("DOCUMENT_S3_BUCKET", "solenos-care-documents")
    client = FakeS3()
    monkeypatch.setattr(storage, "_s3_client", lambda: client)
    payload = b"recovery copy must not be written during an audit"
    row = SimpleNamespace(
        evidence_id="evidence-audit-missing",
        person_id="person",
        storage_backend="s3",
        storage_key="care-records/person/documents/evidence-audit-missing",
        content=payload,
        mime_type="application/pdf",
        size_bytes=len(payload),
        sha256=hashlib.sha256(payload).hexdigest(),
    )

    with pytest.raises(KeyError):
        storage.verify_document_binary(row, expected_person_id=row.person_id)

    assert client.put_calls == []
    assert client.objects == {}


def test_read_only_verification_checks_postgres_copy_without_mutation(monkeypatch):
    monkeypatch.setenv("DOCUMENT_STORAGE_BACKEND", "postgres")
    payload = b"postgres original"
    row = SimpleNamespace(
        storage_backend="postgres",
        person_id="person-postgres",
        content=payload,
        size_bytes=len(payload),
        sha256=hashlib.sha256(payload).hexdigest(),
    )

    assert storage.verify_document_binary(row, expected_person_id=row.person_id) == payload


def test_s3_primary_object_and_postgres_recovery_copy_are_verified_independently(monkeypatch):
    monkeypatch.setenv("DOCUMENT_STORAGE_BACKEND", "s3")
    monkeypatch.setenv("DOCUMENT_S3_BUCKET", "solenos-care-documents")
    client = FakeS3()
    monkeypatch.setattr(storage, "_s3_client", lambda: client)
    payload = b"two independent copies must both be intact"
    stored = storage.store_document_binary(
        person_id="person-dual-copy",
        evidence_id="evidence-dual-copy",
        data=payload,
        mime_type="application/pdf",
    )
    row = SimpleNamespace(
        evidence_id="evidence-dual-copy",
        person_id="person-dual-copy",
        storage_backend="s3",
        storage_key=stored["storage_key"],
        content=stored["content"],
        mime_type="application/pdf",
        size_bytes=stored["size_bytes"],
        sha256=stored["sha256"],
    )

    assert storage.verify_document_binary(row, expected_person_id=row.person_id) == payload
    assert storage.verify_document_recovery_copy(row, expected_person_id=row.person_id) == payload

    # A valid object must not conceal a missing/corrupt PostgreSQL recovery copy.
    row.content = b"corrupt recovery copy"
    assert storage.verify_document_binary(row, expected_person_id=row.person_id) == payload
    with pytest.raises(RuntimeError, match="checksum"):
        storage.verify_document_recovery_copy(row, expected_person_id=row.person_id)

    # Conversely, a valid recovery copy does not make a corrupt primary object pass.
    row.content = payload
    client.objects[("solenos-care-documents", stored["storage_key"])] = b"corrupt primary object"
    with pytest.raises(RuntimeError, match="checksum"):
        storage.verify_document_binary(row, expected_person_id=row.person_id)
    assert storage.verify_document_recovery_copy(row, expected_person_id=row.person_id) == payload

    # Both verification paths are read-only; only the initial store wrote an object.
    assert len(client.put_calls) == 1
    assert client.delete_calls == []


def test_s3_zero_byte_recovery_copy_is_valid_when_metadata_matches(monkeypatch):
    monkeypatch.setenv("DOCUMENT_STORAGE_BACKEND", "s3")
    monkeypatch.setenv("DOCUMENT_S3_BUCKET", "solenos-care-documents")
    client = FakeS3()
    monkeypatch.setattr(storage, "_s3_client", lambda: client)
    stored = storage.store_document_binary(
        person_id="person-empty",
        evidence_id="evidence-empty",
        data=b"",
        mime_type="application/pdf",
    )
    row = SimpleNamespace(
        evidence_id="evidence-empty",
        person_id="person-empty",
        storage_backend="s3",
        storage_key=stored["storage_key"],
        content=stored["content"],
        size_bytes=stored["size_bytes"],
        sha256=stored["sha256"],
    )

    assert storage.verify_document_binary(row, expected_person_id=row.person_id) == b""
    assert storage.verify_document_recovery_copy(row, expected_person_id=row.person_id) == b""


def test_s3_storage_key_is_bound_to_evidence_and_expected_person(monkeypatch):
    monkeypatch.setenv("DOCUMENT_STORAGE_BACKEND", "s3")
    monkeypatch.setenv("DOCUMENT_S3_BUCKET", "solenos-care-documents")
    client = FakeS3()
    monkeypatch.setattr(storage, "_s3_client", lambda: client)
    payload = b"owner-bound document"
    stored = storage.store_document_binary(
        person_id="person-owner",
        evidence_id="evidence-owner",
        data=payload,
        mime_type="application/pdf",
    )
    row = SimpleNamespace(
        evidence_id="evidence-owner",
        person_id="person-owner",
        storage_backend="s3",
        storage_key=stored["storage_key"],
        content=stored["content"],
        size_bytes=stored["size_bytes"],
        sha256=stored["sha256"],
    )

    assert storage.verify_document_binary(row, expected_person_id="person-owner") == payload
    with pytest.raises(RuntimeError, match="care-recipient owner"):
        storage.verify_document_binary(row, expected_person_id="different-person")
    with pytest.raises(RuntimeError, match="care-recipient owner"):
        storage.restore_document_binary_from_database(
            row, expected_person_id="different-person"
        )
    with pytest.raises(RuntimeError, match="care-recipient owner"):
        storage.delete_document_binary(row, expected_person_id="different-person")
    assert len(client.put_calls) == 1
    assert client.delete_calls == []
    with pytest.raises(RuntimeError, match="owner"):
        storage.delete_document_object(
            "s3",
            stored["storage_key"],
            expected_person_id="different-person",
            expected_evidence_id="evidence-owner",
        )
    assert client.delete_calls == []
    with pytest.raises(RuntimeError, match="care-recipient/evidence owner"):
        storage.delete_document_object(
            "s3",
            stored["storage_key"],
            expected_person_id="person-owner",
            expected_evidence_id="different-evidence",
        )
    assert client.delete_calls == []
    storage.delete_document_object(
        "s3",
        stored["storage_key"],
        expected_person_id="person-owner",
        expected_evidence_id="evidence-owner",
    )
    assert client.delete_calls == [{
        "Bucket": "solenos-care-documents",
        "Key": stored["storage_key"],
    }]

    row.storage_key = "care-records/person-owner/documents/different-evidence"
    with pytest.raises(RuntimeError, match="evidence identifier"):
        storage.verify_document_binary(row, expected_person_id=row.person_id)
