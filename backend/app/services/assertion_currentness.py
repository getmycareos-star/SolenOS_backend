"""Shared currentness gate for source assertions used by intelligence consumers.

The gate is person-scoped, correction-aware, dependency-aware and revision-aware.
It fails closed when the lineage stores cannot be read or the assertion scan
exceeds its configured bound.
"""
from __future__ import annotations

import json
from typing import Any

from sqlalchemy.orm import Session
from sqlalchemy import or_

from app.models.care_continuity import (
    CareAssertion,
    CareDependencyReassessment,
    CareStateRevision,
    EvidenceClaimDependency,
    EvidenceSourceRelationship,
)
from app.models.collaboration import ConversationMessage, ConversationSession
MAX_ASSERTIONS_FOR_CURRENTNESS = 10000
MAX_LINEAGE_ROWS_FOR_CURRENTNESS = 50000

from app.services.lcr_context import (
    _claim_dependency_blockers,
    _claim_dependency_temporal_staleness,
    _claim_dependency_unknowns,
)


def load_current_assertion_ids(
    db: Session,
    person_id: str,
    *,
    max_assertions: int = MAX_ASSERTIONS_FOR_CURRENTNESS,
) -> tuple[set[str], bool]:
    """Return eligible assertion IDs and whether currentness is safe to assert."""
    try:
        assertions = db.query(CareAssertion).filter(
            CareAssertion.person_id == person_id,
        ).limit(max_assertions + 1).all()
        if len(assertions) > max_assertions:
            return set(), False

        statuses = {
            str(row.id): str(row.assertion_status or "reported").casefold()
            for row in assertions
        }
        assertion_times = {str(row.id): row.recorded_at for row in assertions}

        # A Companion assertion that names a source message is only admissible
        # while that exact user message still resolves to the same person's
        # conversation and the caregiver who authored the assertion. LCR
        # context already enforces this provenance contract; this shared gate
        # must enforce it too because Delta, safety and other consumers call it
        # without necessarily loading the full LCR projection.
        message_backed = [row for row in assertions if row.source_message_id]
        invalid_message_assertion_ids: set[str] = set()
        if message_backed:
            message_ids = {str(row.source_message_id) for row in message_backed}
            message_rows = db.query(
                ConversationMessage, ConversationSession,
            ).join(
                ConversationSession,
                ConversationSession.id == ConversationMessage.session_id,
            ).filter(
                ConversationMessage.id.in_(sorted(message_ids)),
                ConversationSession.person_id == person_id,
            ).all()
            valid_message_sources = {
                (str(message.id), str(message.session_id), str(session.caregiver_id))
                for message, session in message_rows
                if str(message.role or "").casefold() == "user"
            }
            for assertion in message_backed:
                expected = (
                    str(assertion.source_message_id),
                    str(assertion.source_conversation_id or ""),
                    str(assertion.created_by_caregiver_id or ""),
                )
                if (
                    not assertion.source_conversation_id
                    or not assertion.created_by_caregiver_id
                    or expected not in valid_message_sources
                ):
                    invalid_message_assertion_ids.add(str(assertion.id))
        dependency_query = db.query(EvidenceClaimDependency).filter(
                EvidenceClaimDependency.person_id == person_id,
            ).limit(MAX_LINEAGE_ROWS_FOR_CURRENTNESS + 1)
        dependency_records = dependency_query.all()
        if len(dependency_records) > MAX_LINEAGE_ROWS_FOR_CURRENTNESS:
            return set(), False
        dependency_rows = [
            {
                "claim_id": str(row.claim_id),
                "depends_on_claim_id": str(row.depends_on_claim_id),
                "dependency_type": str(row.dependency_type or ""),
            }
            for row in dependency_records
        ]
        missing_sources = {
            row["depends_on_claim_id"] for row in dependency_rows
            if row["depends_on_claim_id"] not in statuses
        }
        revision_rows = db.query(CareStateRevision).filter(
            CareStateRevision.person_id == person_id,
            CareStateRevision.target_type.in_(("care_assertions", "care_assertion")),
        ).order_by(
            CareStateRevision.changed_at.desc(),
            CareStateRevision.target_id.asc(),
        ).limit(MAX_LINEAGE_ROWS_FOR_CURRENTNESS + 1).all()
        if len(revision_rows) > MAX_LINEAGE_ROWS_FOR_CURRENTNESS:
            return set(), False
        revision_times: dict[str, Any] = {}
        for row in revision_rows:
            target_id = str(row.target_id)
            if target_id and target_id not in revision_times and row.changed_at is not None:
                revision_times[target_id] = row.changed_at

        terminal = {"rejected", "superseded", "retracted", "withdrawn"}
        blockers = _claim_dependency_blockers(statuses, dependency_rows)
        stale = _claim_dependency_temporal_staleness(
            assertion_times, dependency_rows, revision_times,
        )
        unknowns = _claim_dependency_unknowns(
            missing_sources, dependency_rows, statuses,
            blocked_source_ids=set(blockers) | stale,
        )

        reassessments = db.query(CareDependencyReassessment).filter(
            CareDependencyReassessment.person_id == person_id,
        ).limit(MAX_LINEAGE_ROWS_FOR_CURRENTNESS + 1).all()
        if len(reassessments) > MAX_LINEAGE_ROWS_FOR_CURRENTNESS:
            return set(), False
        reviewed_ids = {
            str(row.supersedes_id) for row in reassessments
            if row.outcome_status in {"reviewed_current", "reviewed_rejected", "reviewed_corrected"}
            and row.supersedes_id
        }
        pending_assertion_ids: set[str] = set()
        pending_semantic_assertion_ids: set[str] = set()
        pending_event_ids: set[str] = set()
        pending_evidence_ids: set[str] = set()
        pending_lineage_relationship_ids: set[str] = set()
        global_barrier = False
        for row in reassessments:
            if row.outcome_status != "review_required" or str(row.id) in reviewed_ids:
                continue
            dependent_type = str(row.dependent_type or "")
            if dependent_type == "__all_consumers__":
                global_barrier = True
            elif dependent_type == "care_assertion":
                pending_assertion_ids.add(str(row.dependent_id))
            elif dependent_type == "care_event":
                pending_event_ids.add(str(row.dependent_id))
            elif dependent_type == "evidence":
                pending_evidence_ids.add(str(row.dependent_id))
            elif dependent_type == "evidence_source_relationship":
                pending_lineage_relationship_ids.add(str(row.dependent_id))
            elif dependent_type == "semantic_relationship_candidate":
                rationale = row.review_rationale
                if isinstance(rationale, str):
                    try:
                        rationale = json.loads(rationale)
                    except (TypeError, ValueError):
                        rationale = {}
                if isinstance(rationale, dict):
                    for key in ("left_assertion_id", "right_assertion_id"):
                        if rationale.get(key):
                            pending_semantic_assertion_ids.add(str(rationale[key]))

        if global_barrier:
            return set(), False
        pending_lineage_evidence_ids: set[str] = set()
        if pending_lineage_relationship_ids:
            if len(pending_lineage_relationship_ids) > MAX_LINEAGE_ROWS_FOR_CURRENTNESS:
                return set(), False
            lineage_relationship_rows = db.query(EvidenceSourceRelationship).filter(
                EvidenceSourceRelationship.person_id == person_id,
                EvidenceSourceRelationship.id.in_(sorted(pending_lineage_relationship_ids)),
            ).limit(len(pending_lineage_relationship_ids) + 1).all()
            if len(lineage_relationship_rows) != len(pending_lineage_relationship_ids):
                return set(), False
            for relationship in lineage_relationship_rows:
                for evidence_id in (
                    relationship.source_evidence_id,
                    relationship.related_evidence_id,
                ):
                    if evidence_id:
                        pending_lineage_evidence_ids.add(str(evidence_id))

        pending_source_assertion_ids = {
            str(row.id) for row in assertions
            if (
                (row.source_event_id and str(row.source_event_id) in pending_event_ids)
                or bool({
                    str(value) for value in (row.evidence_ids or []) if value
                }.intersection(
                    pending_evidence_ids | pending_lineage_evidence_ids
                ))
            )
        }
        blocked_ids = (
            set(blockers) | stale | set(unknowns)
            | pending_assertion_ids | pending_semantic_assertion_ids
            | pending_source_assertion_ids | invalid_message_assertion_ids
        )
        eligible = {
            assertion_id for assertion_id, status in statuses.items()
            if status not in terminal and assertion_id not in blocked_ids
        }
        return eligible, True
    except Exception:
        # Unknown lineage is not admissible evidence for a derived conclusion.
        return set(), False



def load_unresolved_dependent_ids(
    db: Session,
    person_id: str,
    dependent_type: str,
) -> tuple[set[str], bool]:
    """Load correction-pending IDs for one derived-record family.

    A person-wide barrier or unreadable ledger makes the whole family
    unavailable. Reviewed rows supersede only the exact review-required row
    named by supersedes_id; they do not clear later invalidations.
    """
    try:
        rows = db.query(CareDependencyReassessment).filter(
            CareDependencyReassessment.person_id == person_id,
            or_(
                CareDependencyReassessment.dependent_type == dependent_type,
                CareDependencyReassessment.dependent_type == "__all_consumers__",
            ),
        ).order_by(
            CareDependencyReassessment.created_at.asc(),
            CareDependencyReassessment.id.asc(),
        ).limit(MAX_LINEAGE_ROWS_FOR_CURRENTNESS + 1).all()
        if len(rows) > MAX_LINEAGE_ROWS_FOR_CURRENTNESS:
            return set(), False
        reviewed_ids = {
            str(row.supersedes_id)
            for row in rows
            if row.outcome_status in {
                "reviewed_current", "reviewed_rejected", "reviewed_corrected",
            } and row.supersedes_id
        }
        unresolved = {
            str(row.dependent_id)
            for row in rows
            if row.outcome_status == "review_required"
            and str(row.id) not in reviewed_ids
            and row.dependent_type == dependent_type
        }
        global_pending = any(
            row.dependent_type == "__all_consumers__"
            and row.outcome_status == "review_required"
            and str(row.id) not in reviewed_ids
            for row in rows
        )
        if global_pending:
            return set(), False
        return unresolved, True
    except Exception:
        return set(), False
