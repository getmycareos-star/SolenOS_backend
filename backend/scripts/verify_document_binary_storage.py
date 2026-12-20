"""Read-only, bounded-connection verification of persisted document binaries.

The scan reads a bounded page of PostgreSQL metadata, closes its database
session, and only then performs object-storage I/O. It never repairs, creates,
deletes, or overwrites objects. The high-water mark prevents uploads created
after the scan starts from extending the run indefinitely; this is not a
transactionally consistent snapshot of rows modified during the scan.
"""
from __future__ import annotations

import argparse
import json
from datetime import datetime, timezone

from sqlalchemy import and_, or_
from sqlalchemy.orm import load_only

from app.core.database import SessionLocal
from app.models.collaboration import EvidenceUpload
from app.models.care import Evidence
from app.services.document_binary_storage import (
    verify_document_binary,
    verify_document_recovery_copy,
)


def _load_page(*, after, through, page_size: int):
    """Load and detach one keyset page; return it after releasing the DB session."""
    db = SessionLocal()
    try:
        query = db.query(
            EvidenceUpload,
            Evidence.person_id.label("evidence_person_id"),
        ).options(load_only(
            EvidenceUpload.evidence_id,
            EvidenceUpload.filename,
            EvidenceUpload.mime_type,
            EvidenceUpload.storage_backend,
            EvidenceUpload.storage_key,
            EvidenceUpload.size_bytes,
            EvidenceUpload.sha256,
            EvidenceUpload.person_id,
            EvidenceUpload.created_at,
        )).outerjoin(
            Evidence,
            Evidence.id == EvidenceUpload.evidence_id,
        ).order_by(
            EvidenceUpload.created_at.asc(),
            EvidenceUpload.evidence_id.asc(),
        )
        if after is not None:
            last_created_at, last_evidence_id = after
            query = query.filter(or_(
                EvidenceUpload.created_at > last_created_at,
                and_(
                    EvidenceUpload.created_at == last_created_at,
                    EvidenceUpload.evidence_id > last_evidence_id,
                ),
            ))
        through_created_at, through_evidence_id = through
        query = query.filter(or_(
            EvidenceUpload.created_at < through_created_at,
            and_(
                EvidenceUpload.created_at == through_created_at,
                EvidenceUpload.evidence_id <= through_evidence_id,
            ),
        ))
        pairs = query.limit(page_size).all()
        rows = []
        for upload, evidence_person_id in pairs:
            # Transient attributes survive expunge and bind the S3 key to the
            # authoritative Evidence owner without adding a database column.
            upload.verified_person_id = evidence_person_id
            upload.evidence_parent_present = evidence_person_id is not None
            db.expunge(upload)
            rows.append(upload)
        return rows
    finally:
        db.close()


def _load_document_content(evidence_id: str, expected_person_id: str):
    """Fetch one binary in a short-lived session to bound audit memory use."""
    db = SessionLocal()
    try:
        return db.query(EvidenceUpload.content).filter(
            EvidenceUpload.evidence_id == evidence_id,
            EvidenceUpload.person_id == expected_person_id,
        ).scalar()
    finally:
        db.close()


def _high_water_mark():
    """Capture the final row key before scanning, without reading document bytes."""
    db = SessionLocal()
    try:
        row = db.query(
            EvidenceUpload.created_at,
            EvidenceUpload.evidence_id,
        ).order_by(
            EvidenceUpload.created_at.desc(),
            EvidenceUpload.evidence_id.desc(),
        ).first()
        return (row[0], row[1]) if row else None
    finally:
        db.close()


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--limit", type=int, default=0,
        help="Optional maximum number of rows to verify (0 means all)",
    )
    parser.add_argument(
        "--batch-size", type=int, default=50,
        help="Rows loaded per database session before object-storage checks (1-500)",
    )
    args = parser.parse_args()
    if args.limit < 0:
        parser.error("--limit cannot be negative")
    if not 1 <= args.batch_size <= 500:
        parser.error("--batch-size must be between 1 and 500")

    started_at = datetime.now(timezone.utc)
    through = _high_water_mark()
    checked = 0
    failures = []
    rows_by_backend = {"postgres": 0, "s3": 0, "unknown": 0}
    verified_by_backend = {"postgres": 0, "s3": 0, "unknown": 0}
    recovery_copy_counts = {"checked": 0, "verified": 0, "failed": 0}
    cursor = None

    while through is not None and (args.limit == 0 or checked < args.limit):
        page_size = args.batch_size
        if args.limit:
            page_size = min(page_size, args.limit - checked)
        rows = _load_page(after=cursor, through=through, page_size=page_size)
        if not rows:
            break
        next_cursor = (rows[-1].created_at, rows[-1].evidence_id)

        # The page is detached and its SQLAlchemy session is closed here.
        # S3 calls therefore cannot pin a PostgreSQL connection for their duration.
        for upload in rows:
            checked += 1
            # Do not materialize an entire page of large document binaries.
            # Each original/recovery copy is loaded separately and its session
            # is closed before object-storage I/O begins.
            upload.content = _load_document_content(
                str(upload.evidence_id), str(upload.verified_person_id or "")
            )
            backend = (upload.storage_backend or "postgres").strip().lower()
            backend_key = backend if backend in {"postgres", "s3"} else "unknown"
            rows_by_backend[backend_key] += 1
            if not getattr(upload, "evidence_parent_present", False):
                failures.append({
                    "evidence_id": str(upload.evidence_id),
                    "storage_backend": upload.storage_backend or "postgres",
                    "storage_layer": "database_parent",
                    "error_type": "MissingEvidenceParent",
                    "error": "EvidenceUpload has no matching Evidence owner row",
                })
            try:
                verify_document_binary(
                    upload,
                    expected_person_id=getattr(upload, "verified_person_id", None),
                )
                verified_by_backend[backend_key] += 1
            except Exception as exc:
                failures.append({
                    "evidence_id": str(upload.evidence_id),
                    "storage_backend": upload.storage_backend or "postgres",
                    "storage_layer": "primary",
                    "error_type": type(exc).__name__,
                    "error": str(exc)[:300],
                })
            if backend == "s3":
                recovery_copy_counts["checked"] += 1
                try:
                    verify_document_recovery_copy(
                        upload, expected_person_id=getattr(upload, "verified_person_id", None)
                    )
                    recovery_copy_counts["verified"] += 1
                except Exception as exc:
                    recovery_copy_counts["failed"] += 1
                    failures.append({
                        "evidence_id": str(upload.evidence_id),
                        "storage_backend": upload.storage_backend,
                        "storage_layer": "postgres_recovery_copy",
                        "error_type": type(exc).__name__,
                        "error": str(exc)[:300],
                    })
        cursor = next_cursor

    report = {
        "started_at": started_at.isoformat(),
        "finished_at": datetime.now(timezone.utc).isoformat(),
        "checked": checked,
        "failed": len({item["evidence_id"] for item in failures}),
        "failed_checks": len(failures),
        "rows_by_backend": rows_by_backend,
        "verified_by_backend": verified_by_backend,
        "s3_recovery_copies": recovery_copy_counts,
        "failures": failures,
        "read_only": True,
        "scan_consistency": "bounded_high_water_mark_not_transactional_snapshot",
        "high_water_mark_present": through is not None,
        "ok": not failures,
    }
    print(json.dumps(report, ensure_ascii=False, sort_keys=True))
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
