"""Privileged CLI for the governed dementia knowledge catalogue.

Run from backend/ after applying Alembic migrations. This script never creates
schema, bypasses review, or writes person-specific LCR records.
"""
from __future__ import annotations

import argparse
import json
from datetime import UTC, date, datetime
from pathlib import Path

from app.core.database import SessionLocal
from app.models.dementia_knowledge import (
    DementiaKnowledgeDomain,
    DementiaKnowledgeItem,
    DementiaKnowledgeReviewAssignment,
    DementiaKnowledgeSource,
    DementiaKnowledgeSourceRevision,
)
from app.services.dementia_knowledge import (
    EvidenceClass,
    assign_knowledge_review,
    create_knowledge_item,
    format_approved_knowledge_for_companion,
    ingest_source_revision,
    retrieve_approved_knowledge,
    review_knowledge_item,
    review_source_revision,
)
from app.services.dementia_source_ingestion import fetch_publisher_source


def _date(value: str | None) -> date | None:
    return date.fromisoformat(value) if value else None


def _datetime(value: str | None) -> datetime:
    if not value:
        return datetime.now(UTC)
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise argparse.ArgumentTypeError("timestamps must include a timezone offset")
    return parsed


def _print(value) -> None:
    print(json.dumps(value, ensure_ascii=False, default=str, indent=2))


def _catalog(db) -> None:
    domains = db.query(DementiaKnowledgeDomain).order_by(
        DementiaKnowledgeDomain.display_order
    ).all()
    sources = db.query(DementiaKnowledgeSource).order_by(
        DementiaKnowledgeSource.publisher, DementiaKnowledgeSource.title
    ).all()
    revisions = db.query(DementiaKnowledgeSourceRevision).all()
    items = db.query(DementiaKnowledgeItem).all()
    _print({
        "domains": [
            {"id": row.domain_id, "title": row.title, "description": row.description}
            for row in domains
        ],
        "sources": [
            {
                "id": row.source_id,
                "publisher": row.publisher,
                "title": row.title,
                "url": row.canonical_url,
                "jurisdiction": row.jurisdiction,
                "status": row.status,
                "revision_count": sum(1 for rev in revisions if rev.source_id == row.source_id),
            }
            for row in sources
        ],
        "items": {
            "draft": sum(1 for row in items if row.status == "draft"),
            "approved": sum(1 for row in items if row.status == "approved"),
            "retired": sum(1 for row in items if row.status == "retired"),
            "total": len(items),
        },
    })


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Manage governed dementia knowledge in PostgreSQL.")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("catalog", help="Show the domain/source catalogue and item lifecycle counts.")

    ingest = sub.add_parser("ingest-source", help="Ingest an exact UTF-8 source revision as unreviewed.")
    ingest.add_argument("--source-id", required=True)
    ingest.add_argument("--file", required=True, type=Path)
    ingest.add_argument("--source-version")
    ingest.add_argument("--extraction-method", required=True, choices=[
        "publisher_html_text", "publisher_pdf_text", "manual_pdf_text_extraction",
        "manual_html_text_extraction", "publisher_downloaded_text", "other_documented",
    ])
    ingest.add_argument("--retrieved-at", help="ISO timestamp with timezone; defaults to current UTC.")
    ingest.add_argument("--published-on")
    ingest.add_argument("--publisher-reviewed-on")

    ingest_url = sub.add_parser("ingest-source-url", help="Fetch the registered publisher URL and store an unreviewed revision.")
    ingest_url.add_argument("--source-id", required=True)

    assign_review = sub.add_parser("assign-review", help="Assign an exact source revision or draft item to a credential-registered reviewer.")
    assign_review.add_argument("--target-type", required=True, choices=["source_revision", "knowledge_item"])
    assign_review.add_argument("--target-id", required=True)
    assign_review.add_argument("--reviewer-id", required=True)
    assign_review.add_argument("--reviewer-qualification", required=True)
    assign_review.add_argument("--assigned-by", required=True)
    assign_review.add_argument("--rationale", required=True)
    assign_review.add_argument("--due-on", required=True)
    assign_review.add_argument("--assigned-at", help="ISO timestamp with timezone; defaults to current UTC.")

    review_source = sub.add_parser("review-source", help="Approve/reject an exact source revision assigned to the reviewer.")
    review_source.add_argument("--revision-id", required=True)
    review_source.add_argument("--reviewer-id", required=True)
    review_source.add_argument("--reviewer-qualification", required=True)
    review_source.add_argument("--rationale", required=True)
    review_source.add_argument("--review-due-on")
    review_source.add_argument("--decision", choices=["approved", "rejected"], default="approved")

    create = sub.add_parser("create-item", help="Create a draft knowledge item linked to an exact source excerpt.")
    create.add_argument("--item-key", required=True)
    create.add_argument("--domain-id", required=True)
    create.add_argument("--title", required=True)
    create.add_argument("--file", required=True, type=Path, help="UTF-8 file containing the proposed item text.")
    create.add_argument("--evidence-class", required=True, choices=[value.value for value in EvidenceClass])
    create.add_argument("--jurisdiction", required=True)
    create.add_argument("--applicable-context", required=True)
    create.add_argument("--limitations", required=True)
    create.add_argument("--source-revision-id", required=True)
    create.add_argument("--supporting-excerpt", required=True)
    create.add_argument("--source-locator")

    review_item = sub.add_parser("review-item", help="Approve/reject an exact draft knowledge item.")
    review_item.add_argument("--item-id", required=True)
    review_item.add_argument("--reviewer-id", required=True)
    review_item.add_argument("--reviewer-qualification", required=True)
    review_item.add_argument("--rationale", required=True)
    review_item.add_argument("--review-due-on")
    review_item.add_argument("--decision", choices=["approved", "rejected"], default="approved")

    search = sub.add_parser("search", help="Search only current approved knowledge available to Companion.")
    search.add_argument("--query", required=True)
    search.add_argument("--limit", type=int, choices=range(1, 4), default=3)

    return parser


def main() -> int:
    args = _build_parser().parse_args()
    db = SessionLocal()
    try:
        if args.command == "catalog":
            _catalog(db)
            return 0

        if args.command == "ingest-source":
            source = db.get(DementiaKnowledgeSource, args.source_id)
            if source is None:
                raise ValueError("unknown_knowledge_source")
            raw_text = args.file.read_text(encoding="utf-8")
            revision = ingest_source_revision(
                db,
                args.source_id,
                raw_text,
                retrieved_at=_datetime(args.retrieved_at),
                extraction_method=args.extraction_method,
                source_version=args.source_version,
                publisher_published_on=_date(args.published_on),
                publisher_reviewed_on=_date(args.publisher_reviewed_on),
            )
            db.commit()
            _print({
                "status": revision.review_status,
                "source_id": revision.source_id,
                "source_revision_id": revision.id,
                "content_sha256": revision.content_sha256,
                "characters": len(revision.content_text),
                "review_required": True,
            })
            return 0

        if args.command == "ingest-source-url":
            source = db.get(DementiaKnowledgeSource, args.source_id)
            if source is None:
                raise ValueError("unknown_knowledge_source")
            fetched = fetch_publisher_source(source.canonical_url)
            revision = ingest_source_revision(
                db,
                args.source_id,
                fetched["content_text"],
                retrieved_at=datetime.now(UTC),
                extraction_method=fetched["extraction_method"],
                source_version=fetched["source_version"] or None,
            )
            db.commit()
            _print({
                "status": revision.review_status,
                "source_id": revision.source_id,
                "source_revision_id": revision.id,
                "content_sha256": revision.content_sha256,
                "characters": len(revision.content_text),
                "extraction_method": revision.extraction_method,
                "review_required": True,
                "available_to_companion": False,
            })
            return 0

        if args.command == "assign-review":
            assignment = assign_knowledge_review(
                db,
                args.target_type,
                args.target_id,
                reviewer_id=args.reviewer_id,
                reviewer_qualification=args.reviewer_qualification,
                assigned_by=args.assigned_by,
                assignment_rationale=args.rationale,
                due_on=_date(args.due_on),
                assigned_at=_datetime(args.assigned_at),
            )
            db.commit()
            _print({
                "assignment_id": assignment.id,
                "target_type": assignment.target_type,
                "target_id": assignment.target_id,
                "reviewer_id": assignment.reviewer_id,
                "status": assignment.status,
                "due_on": assignment.due_on,
            })
            return 0

        if args.command == "review-source":
            review = review_source_revision(
                db,
                args.revision_id,
                reviewer_id=args.reviewer_id,
                reviewer_qualification=args.reviewer_qualification,
                rationale=args.rationale,
                review_due_on=_date(args.review_due_on),
                decision=args.decision,
            )
            db.commit()
            _print({"review_id": review.id, "source_revision_id": review.source_revision_id, "decision": review.decision})
            return 0

        if args.command == "create-item":
            if not db.get(DementiaKnowledgeDomain, args.domain_id):
                raise ValueError("unknown_knowledge_domain")
            content = args.file.read_text(encoding="utf-8")
            item = create_knowledge_item(
                db,
                item_key=args.item_key,
                domain_id=args.domain_id,
                title=args.title,
                content=content,
                evidence_class=EvidenceClass(args.evidence_class),
                jurisdiction=args.jurisdiction,
                applicable_context=args.applicable_context,
                limitations=args.limitations,
                source_references=[{
                    "source_revision_id": args.source_revision_id,
                    "supporting_excerpt": args.supporting_excerpt,
                    "source_locator": args.source_locator,
                }],
            )
            db.commit()
            _print({
                "status": item.status,
                "knowledge_item_id": item.id,
                "item_key": item.item_key,
                "content_sha256": item.content_sha256,
                "review_required": True,
            })
            return 0

        if args.command == "review-item":
            review = review_knowledge_item(
                db,
                args.item_id,
                reviewer_id=args.reviewer_id,
                reviewer_qualification=args.reviewer_qualification,
                rationale=args.rationale,
                review_due_on=_date(args.review_due_on),
                decision=args.decision,
            )
            db.commit()
            _print({"review_id": review.id, "knowledge_item_id": review.knowledge_item_id, "decision": review.decision})
            return 0

        if args.command == "search":
            items = retrieve_approved_knowledge(db, args.query, limit=args.limit)
            _print({
                "count": len(items),
                "items": [
                    {
                        "item_id": item["item_id"],
                        "title": item["title"],
                        "domain": item["domain_id"],
                        "evidence_class": item["evidence_class"],
                        "sources": item["sources"],
                    }
                    for item in items
                ],
                "formatted_companion_context": format_approved_knowledge_for_companion(items),
            })
            return 0

        raise ValueError("unknown_command")
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


if __name__ == "__main__":
    raise SystemExit(main())
