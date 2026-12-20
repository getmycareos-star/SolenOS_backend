"""Durable storage for original document binaries.

PostgreSQL remains the metadata and care-record authority. New binaries use the
configured S3-compatible bucket when enabled; existing PostgreSQL-backed rows
remain readable for backwards compatibility and local development.
"""
from __future__ import annotations

import hashlib
import os
from functools import lru_cache
from types import SimpleNamespace
from typing import Any


def _backend() -> str:
    value = os.getenv("DOCUMENT_STORAGE_BACKEND", "postgres").strip().lower()
    if value not in {"postgres", "s3"}:
        raise RuntimeError(f"Unsupported DOCUMENT_STORAGE_BACKEND: {value}")
    return value


@lru_cache(maxsize=1)
def _s3_client():
    required = {
        "DOCUMENT_S3_ENDPOINT": os.getenv("DOCUMENT_S3_ENDPOINT"),
        "DOCUMENT_S3_REGION": os.getenv("DOCUMENT_S3_REGION"),
        "DOCUMENT_S3_ACCESS_KEY_ID": os.getenv("DOCUMENT_S3_ACCESS_KEY_ID"),
        "DOCUMENT_S3_SECRET_ACCESS_KEY": os.getenv("DOCUMENT_S3_SECRET_ACCESS_KEY"),
        "DOCUMENT_S3_BUCKET": os.getenv("DOCUMENT_S3_BUCKET"),
    }
    missing = [name for name, value in required.items() if not value]
    if missing:
        raise RuntimeError(
            "S3 document storage is enabled but configuration is incomplete: "
            + ", ".join(missing)
        )

    import boto3
    from botocore.config import Config

    addressing_style = os.getenv("DOCUMENT_S3_ADDRESSING_STYLE", "path").strip().lower()
    if addressing_style not in {"path", "virtual", "auto"}:
        raise RuntimeError("DOCUMENT_S3_ADDRESSING_STYLE must be path, virtual, or auto")
    return boto3.client(
        "s3",
        endpoint_url=required["DOCUMENT_S3_ENDPOINT"],
        region_name=required["DOCUMENT_S3_REGION"],
        aws_access_key_id=required["DOCUMENT_S3_ACCESS_KEY_ID"],
        aws_secret_access_key=required["DOCUMENT_S3_SECRET_ACCESS_KEY"],
        config=Config(
            signature_version="s3v4",
            s3={"addressing_style": addressing_style},
            retries={"max_attempts": 3, "mode": "standard"},
        ),
    )


def _bucket_name() -> str:
    value = os.getenv("DOCUMENT_S3_BUCKET", "").strip()
    if not value:
        raise RuntimeError("DOCUMENT_S3_BUCKET is not configured")
    return value


def store_document_binary(
    *,
    person_id: str,
    evidence_id: str,
    data: bytes,
    mime_type: str,
) -> dict[str, Any]:
    """Store bytes and return the fields required by EvidenceUpload."""
    payload = bytes(data)
    digest = hashlib.sha256(payload).hexdigest()
    if _backend() == "postgres":
        return {
            "storage_backend": "postgres",
            "storage_key": None,
            "content": payload,
            "size_bytes": len(payload),
            "sha256": digest,
        }

    # The evidence UUID is generated and flushed before this call. A failed
    # object write aborts the database transaction; it is never reported saved.
    key = f"care-records/{person_id}/documents/{evidence_id}"
    _s3_client().put_object(
        Bucket=_bucket_name(),
        Key=key,
        Body=payload,
        ContentType=mime_type,
        Metadata={"sha256": digest, "evidence-id": evidence_id},
    )
    return {
        "storage_backend": "s3",
        "storage_key": key,
        "content": payload,
        "size_bytes": len(payload),
        "sha256": digest,
    }


def _is_missing_s3_object_error(exc: Exception) -> bool:
    """Return true only for an explicit object-not-found response, never a network error."""
    response = getattr(exc, "response", None)
    if isinstance(response, dict):
        error = response.get("Error") or {}
        metadata = response.get("ResponseMetadata") or {}
        code = str(error.get("Code") or "").strip().lower()
        status = metadata.get("HTTPStatusCode")
        return code in {"nosuchkey", "notfound", "404"} or status == 404
    # Keep the storage unit tests independent of botocore while matching the
    # missing-key behavior of an S3-compatible SDK response.
    return isinstance(exc, KeyError)


def _require_expected_person_id(upload: Any, expected_person_id: str) -> str:
    owner_id = str(expected_person_id or "").strip()
    if not owner_id:
        raise RuntimeError("Document binary access requires an independently verified care-recipient owner")
    stored_owner_id = str(getattr(upload, "person_id", None) or "").strip()
    if stored_owner_id and stored_owner_id != owner_id:
        raise RuntimeError("Document upload row does not match the verified care-recipient owner")
    return owner_id


def _validate_s3_storage_key(
    upload: Any,
    storage_key: str | None,
    *,
    expected_person_id: str | None = None,
) -> str:
    """Bind an S3 object key to the evidence ID and, when known, its person owner."""
    evidence_id = str(getattr(upload, "evidence_id", None) or "").strip()
    key = str(storage_key or "").strip()
    if not evidence_id:
        raise RuntimeError("S3-backed document is missing its evidence identifier")
    expected_suffix = f"/documents/{evidence_id}"
    if not key.startswith("care-records/") or not key.endswith(expected_suffix):
        raise RuntimeError("S3 document key does not match its evidence identifier")
    if expected_person_id is not None:
        expected_key = f"care-records/{str(expected_person_id)}/documents/{evidence_id}"
        if key != expected_key:
            raise RuntimeError("S3 document key does not match its care-recipient owner")
    return key


def _verify_payload_integrity(upload: Any, payload: bytes) -> bytes:
    """Verify bytes against immutable upload metadata and return the same bytes."""
    expected_size = int(getattr(upload, "size_bytes", -1))
    expected_hash = str(getattr(upload, "sha256", "") or "")
    if expected_size < 0 or not expected_hash:
        raise RuntimeError("Original document is missing persisted size or checksum metadata")
    if len(payload) != expected_size:
        raise RuntimeError("Original document size does not match its persisted metadata")
    if hashlib.sha256(payload).hexdigest() != expected_hash:
        raise RuntimeError("Original document checksum does not match its persisted metadata")
    return payload


def verify_document_binary(upload: Any, *, expected_person_id: str) -> bytes:
    """Read and verify the primary persisted original without repairing storage.

    For S3-backed rows this verifies the object-store copy only. The independent
    PostgreSQL recovery copy is checked by verify_document_recovery_copy().
    A missing object, network error, permission error, or checksum mismatch is
    surfaced; this function never recreates an object.
    """
    owner_id = _require_expected_person_id(upload, expected_person_id)
    backend = (getattr(upload, "storage_backend", None) or "postgres").strip().lower()
    if backend == "s3":
        key = _validate_s3_storage_key(
            upload, getattr(upload, "storage_key", None),
            expected_person_id=owner_id,
        )
        response = _s3_client().get_object(Bucket=_bucket_name(), Key=key)
        body = response["Body"]
        try:
            payload = body.read()
        finally:
            close = getattr(body, "close", None)
            if callable(close):
                close()
    elif backend == "postgres":
        payload = bytes(getattr(upload, "content", None) or b"")
    else:
        raise RuntimeError(f"Unsupported document storage backend: {backend}")
    return _verify_payload_integrity(upload, payload)


def verify_document_recovery_copy(upload: Any, *, expected_person_id: str) -> bytes:
    """Verify the independent PostgreSQL recovery copy without object-store I/O.

    S3 mode is designed to retain the original bytes in EvidenceUpload.content so
    a missing object can be reconstructed. A valid S3 object does not prove that
    this recovery copy is present or intact, so audits must check both layers.
    """
    owner_id = _require_expected_person_id(upload, expected_person_id)
    backend = (getattr(upload, "storage_backend", None) or "postgres").strip().lower()
    if backend == "postgres":
        return verify_document_binary(upload, expected_person_id=owner_id)
    if backend != "s3":
        raise RuntimeError(f"Unsupported document storage backend: {backend}")
    stored_copy = getattr(upload, "content", None)
    if stored_copy is None:
        raise RuntimeError("PostgreSQL document recovery copy is missing")
    payload = bytes(stored_copy)
    return _verify_payload_integrity(upload, payload)


def read_document_binary(upload: Any, *, expected_person_id: str) -> bytes:
    """Read and integrity-check an original, repairing only an explicitly missing S3 object.

    Network, permission, and integrity errors fail closed. Audits must use
    verify_document_binary(), which never performs repair writes.
    """
    owner_id = _require_expected_person_id(upload, expected_person_id)
    backend = (getattr(upload, "storage_backend", None) or "postgres").strip().lower()
    if backend == "s3":
        key = _validate_s3_storage_key(
            upload, getattr(upload, "storage_key", None),
            expected_person_id=owner_id,
        )
        try:
            response = _s3_client().get_object(Bucket=_bucket_name(), Key=key)
        except Exception as exc:
            if not _is_missing_s3_object_error(exc):
                raise
            return restore_document_binary_from_database(
                upload, expected_person_id=expected_person_id
            )
        body = response["Body"]
        try:
            payload = body.read()
        finally:
            close = getattr(body, "close", None)
            if callable(close):
                close()
    elif backend == "postgres":
        payload = bytes(getattr(upload, "content", None) or b"")
    else:
        raise RuntimeError(f"Unsupported document storage backend: {backend}")
    return _verify_payload_integrity(upload, payload)


def restore_document_binary_from_database(upload: Any, *, expected_person_id: str) -> bytes:
    """Rebuild a missing S3 object from the PostgreSQL recovery copy."""
    owner_id = _require_expected_person_id(upload, expected_person_id)
    backend = (getattr(upload, "storage_backend", None) or "postgres").strip().lower()
    if backend == "postgres":
        return read_document_binary(upload, expected_person_id=owner_id)
    if backend != "s3":
        raise RuntimeError(f"Unsupported document storage backend: {backend}")

    stored_copy = getattr(upload, "content", None)
    if stored_copy is None:
        raise RuntimeError("PostgreSQL document recovery copy is missing")
    payload = bytes(stored_copy)
    expected_size = int(getattr(upload, "size_bytes", -1))
    expected_hash = str(getattr(upload, "sha256", "") or "")
    if len(payload) != expected_size or hashlib.sha256(payload).hexdigest() != expected_hash:
        raise RuntimeError("PostgreSQL document recovery copy failed its integrity check")

    key = _validate_s3_storage_key(
        upload, getattr(upload, "storage_key", None),
        expected_person_id=owner_id,
    )
    _s3_client().put_object(
        Bucket=_bucket_name(),
        Key=key,
        Body=payload,
        ContentType=getattr(upload, "mime_type", "application/octet-stream"),
        Metadata={"sha256": expected_hash, "evidence-id": str(getattr(upload, "evidence_id", ""))},
    )
    return read_document_binary(upload, expected_person_id=owner_id)


def delete_document_binary(upload: Any, *, expected_person_id: str) -> None:
    """Delete an external object; PostgreSQL-backed binaries cascade with metadata."""
    owner_id = _require_expected_person_id(upload, expected_person_id)
    backend = (getattr(upload, "storage_backend", None) or "postgres").strip().lower()
    if backend == "postgres":
        return
    if backend != "s3":
        raise RuntimeError(f"Unsupported document storage backend: {backend}")
    key = _validate_s3_storage_key(
        upload, getattr(upload, "storage_key", None),
        expected_person_id=owner_id,
    )
    _s3_client().delete_object(Bucket=_bucket_name(), Key=key)


def delete_document_object(
    storage_backend: str,
    storage_key: str | None,
    *,
    expected_person_id: str | None = None,
    expected_evidence_id: str | None = None,
) -> None:
    """Delete an object only within the expected care-recipient/evidence namespace."""
    if storage_backend == "postgres":
        return
    if storage_backend != "s3" or not storage_key:
        raise RuntimeError("Cannot delete document object without valid storage coordinates")
    owner_id = str(expected_person_id or "").strip()
    if not owner_id:
        raise RuntimeError("S3 object deletion requires the verified care-recipient owner")
    key = str(storage_key).strip()
    prefix = f"care-records/{owner_id}/documents/"
    evidence_id = key[len(prefix):] if key.startswith(prefix) else ""
    if (
        not evidence_id
        or "/" in evidence_id
        or evidence_id in {".", ".."}
        or (
            expected_evidence_id is not None
            and evidence_id != str(expected_evidence_id)
        )
    ):
        raise RuntimeError("S3 document key does not match its care-recipient/evidence owner")
    _validate_s3_storage_key(
        SimpleNamespace(evidence_id=evidence_id),
        key,
        expected_person_id=owner_id,
    )
    _s3_client().delete_object(Bucket=_bucket_name(), Key=key)
