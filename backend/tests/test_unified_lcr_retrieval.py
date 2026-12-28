"""PostgreSQL integration tests for unified Companion retrieval scope."""
import hashlib
from contextlib import nullcontext
import json
import os
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import Column, DateTime, JSON, String, Table, Text, create_engine, text
from sqlalchemy.orm import Session
from sqlalchemy.engine import make_url
from sqlalchemy.pool import StaticPool

from app.models.capture_analysis import CaptureAnalysis
from app.models.care import CareEvent, Caregiver, Correction, Evidence, Person
from app.models.time_location import Appointment
from app.models.appointment_workspace import AppointmentWorkspaceRecord, AppointmentWorkspaceRevision
from app.models.caregiver_intelligence import CaregiverHandoff, CaregiverProfile
from app.core.caregiver_enums import HandoffAcceptanceStatus
from app.models.care_continuity import CareActionOutcome, CareAssertion, CareRecordRelationship, CareStateRevision, EvidenceObservation, EvidenceReviewRecord, EvidenceClaimAssessment, EvidenceClaimDependency
from app.models.collaboration import ConversationMessage, ConversationSession, EvidenceUpload
from app.models.ai_output_governance import AIOutputLCRProposal, AIOutputLCRDecision
from app.models.cuaf import (
    CuafActionProposal, CuafAssertionWriteReceipt, CuafAuditEvent,
    CuafAuthorization, CuafClarification, CuafContextVerification,
    CuafExecutionRecord, CuafInteraction, CuafInterpretation, CuafPermissionGrant,
)
from app.models.qwen_background_job import QwenBackgroundJob, QwenModelOutput
from app.services.lcr_context import _document_extraction_metadata, _apply_text_search_filter, _expanded_search_terms, _information_status, _load_source_schema, _query_search_terms, _retrieval_score, build_lcr_context, format_lcr_context_for_prompt, _temporal_window_predicate, _attach_lcr_source_lineage
from app.api.collaboration import (
    _collect_full_lcr_context_pages,
    _lcr_retrieval_incomplete_notice,
    _should_fetch_full_lcr_context_pages,
)
from app.schemas.care_continuity import EvidenceClaimAssessmentCreate
import app.api.care_continuity as care_continuity_api
from app.services.retrieval_quality_evaluation import evaluate_retrieval_case
from app.services.claim_dependency_snapshot import build_claim_dependency_snapshot, dependency_snapshot_covers_source
from app.services.unified_lcr_retrieval import (
    _conversation_context,
    _merge_recent_and_relevant_conversation_context,
    MAX_CONVERSATION_CONTEXT_ITEMS,
    _temporal_window,
    build_unified_lcr_context,
    resolve_care_entity_reference,
    _assertion_conflict_groups,
)





def test_companion_prompt_discloses_sources_withheld_for_correction_review():
    context = {
        "sources": {
            "baselines": {
                "status": "empty",
                "items": [],
                "dependency_review": {
                    "status": "review_required",
                    "withheld_record_count": 3,
                    "person_wide_barrier": True,
                    "checked": True,
                },
            },
        },
    }

    prompt_context = format_lcr_context_for_prompt(context)

    assert '"source_type": "baselines"' in prompt_context
    assert '"status": "review_required"' in prompt_context
    assert '"withheld_record_count": 3' in prompt_context
    assert "empty result does not mean no information exists" in prompt_context





def test_companion_prompt_receives_qualified_longitudinal_attribute_assessments():
    context = {
        "sources": {},
        "historical_understanding": {
            "longitudinal_attribute_assessments": [{
                "subject_type": "person",
                "attribute": "mobility_support",
                "unit": "level",
                "status": "partial_history",
                "observed_state": "repeated_reported_difference",
                "persistence_status": "not_established_due_to_incomplete_retrieval",
                "recording_frequency": "not_comparable",
                "first_event_day": "2026-01-01",
                "last_event_day": "2026-01-20",
                "distinct_event_days": 3,
                "record_count": 3,
                "observation_gap_threshold_days": 30,
                "observation_gap_status": "recording_gaps_present",
                "observation_gap_candidate_count": 1,
                "observation_gaps": [{
                    "last_observed_event_day": "2026-01-01",
                    "next_observed_event_day": "2026-03-01",
                    "unobserved_calendar_days": 58,
                    "threshold_days": 30,
                }],
                "supporting_record_ids": ["r1", "r2", "r3"],
                "interpretation_limit": "Retrieval was incomplete; persistence is not established.",
                "windows": [{
                    "window_start": "2026-01-01",
                    "window_end": "2026-01-20",
                    "window_days": 20,
                    "record_count": 3,
                    "distinct_event_days": 3,
                    "distinct_reporter_count": 2,
                    "reported_values": ["independent", "needs_help"],
                    "coverage_status": "observations_recorded",
                }],
            }],
        },
    }

    prompt_context = format_lcr_context_for_prompt(context)

    assert "longitudinal_attribute_assessments" in prompt_context
    assert "repeated_reported_difference" in prompt_context
    assert "not_established_due_to_incomplete_retrieval" in prompt_context
    assert "Retrieval was incomplete" in prompt_context
    assert "recording_gaps_present" in prompt_context
    assert "unobserved_calendar_days" in prompt_context



def test_companion_prompt_discloses_unavailable_dependency_review_ledger():
    context = {
        "sources": {
            "baselines": {
                "status": "unavailable_dependency_review",
                "items": [],
                "interpretation_limit": "Derived information was withheld because correction review could not be checked.",
            },
        },
    }

    prompt_context = format_lcr_context_for_prompt(context)

    assert '"source_type": "baselines"' in prompt_context
    assert '"status": "unavailable"' in prompt_context
    assert '"checked": false' in prompt_context
    assert "correction review could not be checked" in prompt_context



def test_unified_retrieval_marks_unrequested_lineage_as_not_truncated():
    context = {"sources": {"events": {"items": [{"id": "event-no-evidence"}]}}}

    _attach_lcr_source_lineage(object(), context, "person-1")

    assert context["evidence_lineage"]["status"] == "not_requested"
    assert context["evidence_lineage"]["scope_truncated"] is False
    assert context["evidence_lineage"]["review_required"] is False



def test_unified_retrieval_does_not_call_correction_withheld_sources_not_requested():
    context = {
        "sources": {
            "baselines": {
                "status": "empty",
                "items": [],
                "dependency_review": {
                    "status": "review_required",
                    "withheld_record_count": 2,
                    "person_wide_barrier": True,
                    "checked": True,
                },
            },
        },
    }

    _attach_lcr_source_lineage(object(), context, "person-1")

    assert context["evidence_lineage"]["status"] == "review_required"
    assert context["evidence_lineage"]["review_required"] is True
    assert "withheld pending correction review" in context["evidence_lineage"]["interpretation_limit"]


def test_unified_retrieval_attaches_same_person_source_lineage(monkeypatch):
    event = {"id": "event-1", "evidence_ids": ["evidence-derived", "evidence-missing"]}
    evidence = {"id": "evidence-derived", "type": "document"}
    monkeypatch.setattr(
        "app.services.lcr_context.load_evidence_lineage_scope",
        lambda *args, **kwargs: {
            "evidence_rows": [
                SimpleNamespace(
                    id="evidence-derived",
                    parent_evidence_id="evidence-original",
                    original_source_reference=None,
                ),
            ],
            "relationships": [],
            "has_more": False,
            "truncated": False,
        },
    )
    context = {"sources": {
        "events": {"items": [event]},
        "evidence": {"items": [evidence]},
    }}

    _attach_lcr_source_lineage(object(), context, "person-1")

    assert context["evidence_lineage"]["status"] == "partial"
    assert context["evidence_lineage"]["missing_seed_count"] == 1
    assert event["source_lineage"][0]["independence_status"] == "shared_origin"
    assert evidence["source_lineage"][0]["independence_status"] == "lineage_unavailable"
    assert context["evidence_lineage"]["scope_truncated"] is True
    prompt_context = format_lcr_context_for_prompt(context)
    assert '"status": "partial"' in prompt_context
    assert "missing links must not be interpreted as proof of independence" in prompt_context.lower()





def test_unified_retrieval_withholds_source_lineage_under_correction_review(monkeypatch):
    class _ReviewQuery:
        def filter(self, *args):
            return self

        def order_by(self, *args):
            return self

        def limit(self, *args):
            return self

        def all(self):
            return [
                SimpleNamespace(
                    id="reassessment-1",
                    dependent_id="source-link-1",
                    supersedes_id=None,
                    outcome_status="review_required",
                ),
            ]

    class _ReviewDb:
        def begin_nested(self):
            return nullcontext()

        def query(self, *args):
            return _ReviewQuery()

    event = {"id": "event-lineage-review", "evidence_ids": ["evidence-a", "evidence-b"]}
    relationship = SimpleNamespace(
        id="source-link-1",
        source_evidence_id="evidence-a",
        related_evidence_id="evidence-b",
        relationship_type="same_origin",
        source_independence_status="shared_origin",
        origin_group_key="origin-1",
    )
    monkeypatch.setattr(
        "app.services.lcr_context.load_evidence_lineage_scope",
        lambda *args, **kwargs: {
            "evidence_rows": [
                SimpleNamespace(id="evidence-a", parent_evidence_id=None, original_source_reference=None),
                SimpleNamespace(id="evidence-b", parent_evidence_id=None, original_source_reference=None),
            ],
            "relationships": [relationship],
            "has_more": False,
            "truncated": False,
        },
    )
    context = {"sources": {"events": {"items": [event]}}}

    _attach_lcr_source_lineage(_ReviewDb(), context, "person-1")

    assert context["evidence_lineage"]["status"] == "review_required"
    assert context["evidence_lineage"]["review_required"] is True
    assert context["evidence_lineage"]["dependency_review_required_relationship_count"] == 1
    assert event["source_lineage"] == [
        {"evidence_id": "evidence-a", "lineage_id": None, "independence_status": "lineage_review_required"},
        {"evidence_id": "evidence-b", "lineage_id": None, "independence_status": "lineage_review_required"},
    ]


def test_shared_lcr_lineage_resolves_nested_claim_evidence_links(monkeypatch):
    assertion = {
        "id": "assertion-1",
        "evidence_links": [{"evidence_id": "evidence-claim-source"}],
    }
    monkeypatch.setattr(
        "app.services.lcr_context.load_evidence_lineage_scope",
        lambda _db, _person_id, selected, **kwargs: {
            "evidence_rows": [
                SimpleNamespace(
                    id="evidence-claim-source",
                    parent_evidence_id=None,
                    source_text_sha256=None,
                    original_source_reference=None,
                ),
            ],
            "relationships": [],
            "has_more": False,
            "truncated": False,
        },
    )
    context = {"sources": {"claim_assessments": {"items": [assertion]}}}

    _attach_lcr_source_lineage(object(), context, "person-1")

    assert context["evidence_lineage"]["status"] == "assessed"
    assert assertion["source_lineage"][0]["evidence_id"] == "evidence-claim-source"



def test_companion_lineage_prompt_marks_exact_content_matches_as_review_candidates(monkeypatch):
    digest = "a" * 64
    rows = [
        SimpleNamespace(id="evidence-a", parent_evidence_id=None, source_text_sha256=digest, original_source_reference=None),
        SimpleNamespace(id="evidence-b", parent_evidence_id=None, source_text_sha256=digest, original_source_reference=None),
    ]
    monkeypatch.setattr(
        "app.services.lcr_context.load_evidence_lineage_scope",
        lambda *args, **kwargs: {
            "evidence_rows": rows,
            "relationships": [],
            "has_more": False,
            "truncated": False,
        },
    )
    context = {
        "sources": {
            "evidence": {"items": [{"id": "evidence-a"}, {"id": "evidence-b"}]},
        },
    }

    _attach_lcr_source_lineage(object(), context, "person-1")
    prompt_context = format_lcr_context_for_prompt(context)

    assert context["evidence_lineage"]["status"] == "assessed"
    assert context["evidence_lineage"]["review_required"] is True
    assert context["evidence_lineage"]["duplicate_candidates"][0]["review_required"] is True
    assert "exact_content_duplicate_candidate" in prompt_context
    assert "independent_corroboration_established" in prompt_context



def test_unified_retrieval_does_not_label_missing_evidence_references_as_independent(monkeypatch):
    event = {"id": "event-2", "evidence_ids": ["missing-evidence"]}
    monkeypatch.setattr(
        "app.services.lcr_context.load_evidence_lineage_scope",
        lambda *args, **kwargs: {
            "evidence_rows": [],
            "relationships": [],
            "has_more": True,
            "truncated": True,
            "unavailable": True,
            "reason": "evidence_table_unavailable",
        },
    )
    context = {"sources": {"events": {"items": [event]}}}

    _attach_lcr_source_lineage(object(), context, "person-1")

    assert context["evidence_lineage"]["status"] == "unavailable"
    assert event["source_lineage"][0]["independence_status"] == "lineage_unavailable"



def test_current_care_projection_keeps_recorder_distinct_from_reporter():
    linked_evidence = SimpleNamespace(
        uploaded_by_caregiver_id="caregiver-who-uploaded-evidence",
        reported_by_caregiver_id=None,
        reported_by_label="My sister",
    )
    actors = care_continuity_api._current_care_source_actors(
        {
            "created_by_caregiver_id": "caregiver-who-recorded",
            "reported_by_label": "My sister",
        },
        linked_evidence,
    )
    assert actors == {
        "recorded_by_caregiver_id": "caregiver-who-recorded",
        "recorded_by_label": None,
        "uploaded_by_caregiver_id": "caregiver-who-uploaded-evidence",
        "reported_by_caregiver_id": None,
        "reported_by_label": "My sister",
        "observer_caregiver_id": None,
        "observer_label": None,
    }


def test_current_care_source_label_does_not_substitute_reporter_or_document_author():
    primary_source = SimpleNamespace(
        evidence_kind="document",
        reported_by_label="Aunt Mary",
        original_author="Hospital discharge summary author",
    )
    label = care_continuity_api._current_care_source_label(
        {"observer_label": "Visiting nurse", "author_label": "Hospital author"},
        "evidence",
        primary_source,
    )
    assert label is None


def test_current_care_source_label_uses_source_type_for_caregiver_reports():
    primary_source = SimpleNamespace(evidence_kind="caregiver_report")
    assert care_continuity_api._current_care_source_label({}, "evidence", primary_source) == "Caregiver report"
    assert care_continuity_api._current_care_source_label({}, "action_outcomes", None) == "Caregiver report"


def test_current_care_projection_preserves_observer_separately_from_reporter():
    actors = care_continuity_api._current_care_source_actors({
        "created_by_caregiver_id": "caregiver-recorder",
        "observer_caregiver_id": "caregiver-observer",
        "observer_label": "Visiting nurse",
    })
    assert actors["recorded_by_caregiver_id"] == "caregiver-recorder"
    assert actors["reported_by_caregiver_id"] is None
    assert actors["reported_by_label"] is None
    assert actors["observer_caregiver_id"] == "caregiver-observer"
    assert actors["observer_label"] == "Visiting nurse"


def test_current_care_projection_does_not_treat_document_author_as_reporter():
    linked_evidence = SimpleNamespace(
        uploaded_by_caregiver_id="document-uploader",
        reported_by_caregiver_id=None,
        reported_by_label=None,
        original_author="Hospital discharge summary author",
    )
    actors = care_continuity_api._current_care_source_actors(
        {"created_by_caregiver_id": "caregiver-who-recorded"},
        linked_evidence,
    )
    assert actors["recorded_by_caregiver_id"] == "caregiver-who-recorded"
    assert actors["uploaded_by_caregiver_id"] == "document-uploader"
    assert actors["reported_by_caregiver_id"] is None
    assert actors["reported_by_label"] is None


def test_current_care_projection_uses_only_explicit_reporter_identity():
    linked_evidence = SimpleNamespace(
        reported_by_caregiver_id="caregiver-who-reported",
        reported_by_label="My sister",
    )
    actors = care_continuity_api._current_care_source_actors(
        {
            "uploaded_by_caregiver_id": "caregiver-who-uploaded",
            "caregiver_id": "legacy-session-caregiver",
        },
        linked_evidence,
    )
    assert actors["recorded_by_caregiver_id"] == "caregiver-who-uploaded"
    assert actors["uploaded_by_caregiver_id"] == "caregiver-who-uploaded"
    assert actors["reported_by_caregiver_id"] == "caregiver-who-reported"
    assert actors["reported_by_label"] == "My sister"


def test_longitudinal_conversation_retrieval_has_a_deliberate_multi_session_window():
    # A single-digit dialogue window loses earlier care context across sessions.
    # The hard cap remains bounded; this is not an unlimited archive dump.
    assert MAX_CONVERSATION_CONTEXT_ITEMS == 96


def test_companion_context_does_not_treat_legacy_pdf_page_total_as_verified():
    source_text = "[Page 1 OCR]\nFirst page.\n[Page 2 OCR]\nSecond page."
    source_text_sha256 = hashlib.sha256(source_text.strip().encode("utf-8")).hexdigest()
    legacy = _document_extraction_metadata({
        "filename": "legacy-discharge.pdf",
        "mime_type": "application/pdf",
        "page_count": 2,
        "source_text_sha256": source_text_sha256,
        "processed_page_numbers": [1, 2],
        "unprocessed_page_numbers": [],
    }, source_text)
    status, explanation = _information_status("document_extractions", {
        "extraction_status": "available",
        "extraction_metadata": legacy,
    })
    assert legacy["page_count_verified"] is False
    assert status == "document_page_count_unverified"
    assert "do not assume every page was read" in explanation

    verified = _document_extraction_metadata({
        "filename": "verified-discharge.pdf",
        "mime_type": "application/pdf",
        "page_count": 2,
        "page_count_source": "original_binary",
        "source_text_sha256": source_text_sha256,
        "processed_page_numbers": [1, 2],
        "unprocessed_page_numbers": [],
    }, source_text)
    verified_status, _ = _information_status("document_extractions", {
        "extraction_status": "available",
        "extraction_metadata": verified,
    })
    assert verified["page_count_verified"] is True
    assert verified_status == "document_extracted_unreviewed"


def test_document_extraction_metadata_verifies_original_upload_hash_before_trusting_pdf_page_count():
    source_text = "[Page 1 OCR]\nFirst page.\n[Page 2 OCR]\nSecond page."
    digest = hashlib.sha256(source_text.strip().encode("utf-8")).hexdigest()
    extraction = {
        "filename": "verified-discharge.pdf",
        "mime_type": "application/pdf",
        "page_count": 2,
        "page_count_source": "original_binary",
        "binary_sha256": "verified-upload-digest",
        "source_text_sha256": digest,
        "processed_page_numbers": [1, 2],
        "unprocessed_page_numbers": [],
    }

    verified = _document_extraction_metadata(
        extraction, source_text, "verified-upload-digest", upload_check_performed=True,
    )
    mismatched = _document_extraction_metadata(
        {**extraction, "binary_sha256": "different-upload-digest"},
        source_text,
        "verified-upload-digest",
        upload_check_performed=True,
    )

    assert verified["original_upload_present"] is True
    assert verified["binary_integrity_verified"] is True
    assert verified["source_text_integrity_verified"] is True
    assert verified["page_count_verified"] is True
    assert mismatched["binary_integrity_verified"] is False
    assert mismatched["page_count_verified"] is False


def test_generic_record_understanding_question_does_not_become_lexical_filter():
    assert _query_search_terms("Please help me understand the care information saved for her.") == []


def _postgres_conversation_db():
    database_url = os.environ.get("TEST_POSTGRES_URL") or os.environ.get("DATABASE_URL", "")
    if database_url.startswith("postgresql+psycopg://"):
        database_url = database_url.replace(
            "postgresql+psycopg://", "postgresql+psycopg2://", 1
        )
    if not database_url.startswith(("postgresql://", "postgresql+psycopg2://")):
        pytest.skip("unified Companion retrieval integration requires PostgreSQL DATABASE_URL")
    if make_url(database_url).host not in {"localhost", "127.0.0.1", "::1"}:
        pytest.skip("unified Companion retrieval tests require a disposable local PostgreSQL service")

    schema = "test_lcr_retrieval_" + uuid.uuid4().hex
    engine = create_engine(database_url, pool_pre_ping=True)
    with engine.begin() as connection:
        connection.exec_driver_sql(f'CREATE SCHEMA "{schema}"')
    connection = engine.connect()
    connection.exec_driver_sql(f'SET search_path TO "{schema}"')

    metadata = ConversationSession.metadata
    if "care_facts" not in metadata.tables:
        Table(
            "care_facts", metadata,
            Column("id", String, primary_key=True),
            Column("person_id", String, nullable=False),
            Column("subject_type", String),
            Column("subject_id", String),
            Column("fact_type", String),
            Column("fact_value", Text),
            Column("epistemic_status", String),
            Column("effective_at", DateTime(timezone=True)),
            Column("recorded_at", DateTime(timezone=True)),
            Column("created_at", DateTime(timezone=True)),
            Column("superseded_by_fact_id", String),
            Column("created_by_caregiver_id", String),
            Column("review_notes", Text),
        )
    if "situations" not in metadata.tables:
        Table("situations", metadata, Column("id", String, primary_key=True))
    if "evidence" not in metadata.tables:
        Table(
            "evidence", metadata,
            Column("id", String, primary_key=True),
            Column("person_id", String, nullable=False),
            Column("evidence_status", String),
            Column("epistemic_status", String),
        )
    if "evidence_review_records" not in metadata.tables:
        Table(
            "evidence_review_records", metadata,
            Column("id", String, primary_key=True),
            Column("evidence_id", String, nullable=False),
            Column("person_id", String, nullable=False),
            Column("review_type", String, nullable=False),
            Column("outcome", String, nullable=False),
            Column("rationale", Text, nullable=False),
            Column("criteria", JSON, nullable=False),
            Column("policy_version", String, nullable=False),
            Column("source_attribution_snapshot", Text, nullable=False),
            Column("reviewed_by_caregiver_id", String),
            Column("request_key", String),
            Column("request_fingerprint", String),
            Column("created_at", DateTime(timezone=True), nullable=False),
        )
    if "care_fact_evidence" not in metadata.tables:
        Table(
            "care_fact_evidence", metadata,
            Column("person_id", String, nullable=False),
            Column("fact_id", String, nullable=False),
            Column("evidence_id", String, nullable=False),
            Column("evidence_role", String, nullable=False),
            Column("source_span", Text),
            Column("created_at", DateTime(timezone=True)),
        )
    connection.exec_driver_sql("CREATE TABLE situations (id VARCHAR PRIMARY KEY)")
    metadata.create_all(
        connection,
        tables=[
            Person.__table__, Caregiver.__table__, CareEvent.__table__, Appointment.__table__,
            AppointmentWorkspaceRecord.__table__, AppointmentWorkspaceRevision.__table__,
            ConversationSession.__table__, ConversationMessage.__table__,
            CaregiverProfile.__table__, CaregiverHandoff.__table__,
            metadata.tables["care_facts"], metadata.tables["evidence"],
            metadata.tables["evidence_review_records"],
            metadata.tables["care_fact_evidence"], EvidenceUpload.__table__,
            QwenBackgroundJob.__table__, QwenModelOutput.__table__,
            AIOutputLCRProposal.__table__, AIOutputLCRDecision.__table__,
            CuafInteraction.__table__, CuafInterpretation.__table__,
            CuafContextVerification.__table__, CuafClarification.__table__,
            CuafActionProposal.__table__, CuafAuthorization.__table__,
            CuafPermissionGrant.__table__, CuafExecutionRecord.__table__,
            CuafAuditEvent.__table__,
            CareAssertion.__table__, EvidenceClaimAssessment.__table__,
            EvidenceClaimDependency.__table__, CareStateRevision.__table__,
            CareActionOutcome.__table__, EvidenceObservation.__table__,
            CareRecordRelationship.__table__, Correction.__table__,
            CaptureAnalysis.__table__, CuafAssertionWriteReceipt.__table__,
        ],
    )
    return engine, connection, schema



def _sqlite_retrieval_db():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    connection = engine.connect()
    metadata = ConversationSession.metadata
    if "situations" not in metadata.tables:
        Table("situations", metadata, Column("id", String, primary_key=True))
    connection.exec_driver_sql("CREATE TABLE situations (id VARCHAR PRIMARY KEY)")
    metadata.create_all(connection, tables=[
        Person.__table__, Caregiver.__table__, CareEvent.__table__, Evidence.__table__,
        EvidenceUpload.__table__, Appointment.__table__,
        AppointmentWorkspaceRecord.__table__, AppointmentWorkspaceRevision.__table__,
        CareAssertion.__table__, CareStateRevision.__table__, CareActionOutcome.__table__, CaptureAnalysis.__table__,
        ConversationSession.__table__, ConversationMessage.__table__,
        QwenBackgroundJob.__table__, QwenModelOutput.__table__,
        AIOutputLCRProposal.__table__, AIOutputLCRDecision.__table__,
        CuafInteraction.__table__, CuafInterpretation.__table__,
        CuafContextVerification.__table__, CuafClarification.__table__,
        CuafActionProposal.__table__, CuafAuthorization.__table__,
        CuafPermissionGrant.__table__, CuafExecutionRecord.__table__,
        CuafAuditEvent.__table__, CuafAssertionWriteReceipt.__table__,
    ])
    connection.commit()
    return engine, connection

def _close_postgres_conversation_db(engine, connection, schema):
    connection.close()
    with engine.begin() as cleanup:
        cleanup.exec_driver_sql(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
    engine.dispose()


def test_delta_source_refs_exclude_withdrawn_and_review_blocked_evidence():
    engine, connection, schema = _postgres_conversation_db()
    try:
        metadata = ConversationSession.metadata
        with Session(bind=connection) as db:
            db.add_all([
                Person(id="delta-source-eligibility-person", name="Delta source recipient"),
                Caregiver(
                    id="delta-source-eligibility-caregiver", name="Delta source caregiver",
                    relationship="family", person_id="delta-source-eligibility-person",
                ),
            ])
            db.flush()
            now = datetime.now(UTC)
            evidence_table = metadata.tables["evidence"]
            db.execute(evidence_table.insert(), [
                {
                    "id": "delta-source-active", "person_id": "delta-source-eligibility-person",
                    "type": "caregiver_report", "source_text": "Synthetic source delta-source-active.",
                    "uploaded_by_caregiver_id": "delta-source-eligibility-caregiver",
                    "evidence_status": "active", "epistemic_status": "reported",
                },
                {
                    "id": "delta-source-withdrawn", "person_id": "delta-source-eligibility-person",
                    "type": "caregiver_report", "source_text": "Synthetic source delta-source-withdrawn.",
                    "uploaded_by_caregiver_id": "delta-source-eligibility-caregiver",
                    "evidence_status": "withdrawn", "epistemic_status": "reported",
                },
                {
                    "id": "delta-source-contested", "person_id": "delta-source-eligibility-person",
                    "type": "caregiver_report", "source_text": "Synthetic source delta-source-contested.",
                    "uploaded_by_caregiver_id": "delta-source-eligibility-caregiver",
                    "evidence_status": "active", "epistemic_status": "reported",
                },
                {
                    "id": "delta-source-quality-blocked", "person_id": "delta-source-eligibility-person",
                    "type": "caregiver_report", "source_text": "Synthetic source delta-source-quality-blocked.",
                    "uploaded_by_caregiver_id": "delta-source-eligibility-caregiver",
                    "evidence_status": "active", "epistemic_status": "reported",
                },
                {
                    "id": "delta-source-inferred", "person_id": "delta-source-eligibility-person",
                    "type": "caregiver_report", "source_text": "Synthetic inferred source.",
                    "uploaded_by_caregiver_id": "delta-source-eligibility-caregiver",
                    "evidence_status": "active", "epistemic_status": "inferred",
                },
            ])
            db.execute(metadata.tables["evidence_review_records"].insert(), [
                {
                    "id": "delta-source-review-contested",
                    "rationale": "A source review decision for the Delta lifecycle test.",
                    "criteria": [], "policy_version": "delta-source-review-v1",
                    "source_attribution_snapshot": "{}",
                    "reviewed_by_caregiver_id": "delta-source-eligibility-caregiver",
                    "evidence_id": "delta-source-contested",
                    "person_id": "delta-source-eligibility-person",
                    "review_type": "reliability", "outcome": "contested", "created_at": now,
                },
                {
                    "id": "delta-source-review-quality",
                    "rationale": "A source review decision for the Delta lifecycle test.",
                    "criteria": "[]", "policy_version": "delta-source-review-v1",
                    "source_attribution_snapshot": "{}",
                    "reviewed_by_caregiver_id": "delta-source-eligibility-caregiver",
                    "evidence_id": "delta-source-quality-blocked",
                    "person_id": "delta-source-eligibility-person",
                    "review_type": "quality", "outcome": "insufficient", "created_at": now,
                },
            ])
            db.commit()
            from app.services.delta_engine import _resolve_delta_source_refs
            references = _resolve_delta_source_refs(
                db,
                "delta-source-eligibility-person",
                [
                    "delta-source-active", "delta-source-withdrawn",
                    "delta-source-contested", "delta-source-quality-blocked",
                    "delta-source-inferred",
                ],
            )
        assert [item["record_id"] for item in references] == ["delta-source-active"]
        assert references[0]["evidence_status"] == "active"
        assert references[0]["source_review_state"] == "no_adverse_latest_review"
    finally:
        _close_postgres_conversation_db(engine, connection, schema)


def test_lcr_fact_projection_retains_verified_person_scoped_evidence_links():
    engine, connection, schema = _postgres_conversation_db()
    try:
        metadata = ConversationSession.metadata
        with Session(bind=connection) as db:
            db.add_all([
                Person(id="fact-lineage-person", name="Care recipient"),
                Person(id="other-fact-person", name="Other care recipient"),
            ])
            db.flush()
            db.add_all([
                Caregiver(
                    id="fact-lineage-caregiver", name="Caregiver",
                    relationship="family", person_id="fact-lineage-person",
                ),
                Caregiver(
                    id="other-fact-caregiver", name="Other caregiver",
                    relationship="family", person_id="other-fact-person",
                ),
            ])
            db.flush()
            now = datetime.now(UTC)
            db.execute(
                metadata.tables["care_facts"].insert(),
                [{
                    "id": "fact-with-source", "person_id": "fact-lineage-person",
                    "subject_type": "person", "subject_id": "fact-lineage-person",
                    "fact_type": "sleep_pattern", "fact_value": "Caregiver reported overnight waking.",
                    "epistemic_status": "reported", "effective_at": now,
                    "recorded_at": now, "created_at": now,
                    "superseded_by_fact_id": None, "created_by_caregiver_id": "fact-lineage-caregiver",
                    "review_notes": None,
                }],
            )
            db.execute(metadata.tables["evidence"].insert(), [
                {
                    "id": "fact-source-evidence", "person_id": "fact-lineage-person",
                    "type": "note", "source_text": "Caregiver reported overnight waking.",
                    "uploaded_by_caregiver_id": "fact-lineage-caregiver",
                },
                {
                    "id": "other-person-evidence", "person_id": "other-fact-person",
                    "type": "note", "source_text": "Private information for another person.",
                    "uploaded_by_caregiver_id": "other-fact-caregiver",
                },
            ])
            db.execute(metadata.tables["care_fact_evidence"].insert(), [
                {
                    "person_id": "fact-lineage-person", "fact_id": "fact-with-source",
                    "evidence_id": "fact-source-evidence", "evidence_role": "supports",
                    "source_span": "Caregiver reported overnight waking.", "created_at": now,
                },
                {
                    # Even a malformed cross-person link row must not make the
                    # other person's evidence visible in this person's LCR.
                    "person_id": "fact-lineage-person", "fact_id": "fact-with-source",
                    "evidence_id": "other-person-evidence", "evidence_role": "supports",
                    "source_span": "Private information for another person.", "created_at": now,
                },
            ])
            db.commit()
            _load_source_schema.cache_clear()
            context = build_lcr_context(
                db, "fact-lineage-person", caregiver_id="fact-lineage-caregiver",
                query="sleep", include_all_history=True,
            )
            from app.services.delta_engine import _resolve_delta_source_refs
            delta_references = _resolve_delta_source_refs(
                db, "fact-lineage-person", ["fact-with-source"],
            )
        fact = next(item for item in context["sources"]["facts"]["items"] if item["id"] == "fact-with-source")
        prompt_context = format_lcr_context_for_prompt(context)
        assert "fact-source-evidence" in prompt_context
        assert fact["evidence_ids"] == ["fact-source-evidence"]
        assert fact["evidence_link_status"] == "verified_person_scoped_links"
        assert fact["evidence_links"] == [{
            "evidence_id": "fact-source-evidence",
            "evidence_role": "supports",
            "source_span": "Caregiver reported overnight waking.",
            "integrity_status": "verified_person_scoped",
        }]
        fact_reference = next(ref for ref in delta_references if ref["record_type"] == "care_fact")
        assert fact_reference["record_id"] == "fact-with-source"
        assert fact_reference["source_evidence"] == [{
            "evidence_id": "fact-source-evidence",
            "evidence_role": "supports",
            "source_span": "Caregiver reported overnight waking.",
        }]
    finally:
        _close_postgres_conversation_db(engine, connection, schema)


def test_full_history_projection_returns_more_than_fifty_matches_in_one_scan():
    engine, connection, schema = _postgres_conversation_db()
    try:
        with Session(bind=connection) as db:
            db.add(Person(id="wide-person", name="Care recipient"))
            db.flush()
            db.add(Caregiver(
                id="wide-caregiver", name="Caregiver", relationship="family",
                person_id="wide-person",
            ))
            db.flush()
            now = datetime.now(UTC)
            db.add_all([
                CareEvent(
                    id=f"sleep-event-{index}", person_id="wide-person",
                    event_type="daily_observation", status="recorded",
                    occurred_at=now - timedelta(days=index),
                    occurred_at_timezone="Africa/Lagos",
                    location="Home",
                    title=f"Sleep history {index}",
                    description=f"Caregiver recorded sleep observation {index}.",
                    evidence_ids=[], created_by_caregiver_id="wide-caregiver",
                )
                for index in range(75)
            ])
            db.commit()
            from app.services.lcr_context import _load_source_schema
            _load_source_schema.cache_clear()
            context = build_lcr_context(
                db, "wide-person", caregiver_id="wide-caregiver",
                query="sleep", limit_per_source=200, include_all_history=True,
            )
        events = context["sources"]["events"]
        assert events["limit"] == 200
        assert events["candidate_count"] == 75
        assert events["returned_count"] == 75
        assert events["candidate_scan_complete"] is True
        assert events["has_more"] is False
        assert events["returned_history_complete"] is True
        assert events["items"][0]["occurred_at_timezone"] == "Africa/Lagos"
        assert events["items"][0]["location"] == "Home"
    finally:
        _close_postgres_conversation_db(engine, connection, schema)


def test_full_history_projection_discloses_more_than_two_hundred_matches():
    engine, connection, schema = _postgres_conversation_db()
    try:
        with Session(bind=connection) as db:
            db.add(Person(id="partial-person", name="Care recipient"))
            db.flush()
            db.add(Caregiver(
                id="partial-caregiver", name="Caregiver", relationship="family",
                person_id="partial-person",
            ))
            db.flush()
            now = datetime.now(UTC)
            db.add_all([
                CareEvent(
                    id=f"sleep-overflow-{index}", person_id="partial-person",
                    event_type="daily_observation", status="recorded",
                    occurred_at=now - timedelta(days=index),
                    title=f"Sleep history {index}",
                    description=f"Caregiver recorded sleep observation {index}.",
                    evidence_ids=[], created_by_caregiver_id="partial-caregiver",
                )
                for index in range(205)
            ])
            db.commit()
            from app.services.lcr_context import _load_source_schema
            _load_source_schema.cache_clear()
            context = build_lcr_context(
                db, "partial-person", caregiver_id="partial-caregiver",
                query="sleep", limit_per_source=200, include_all_history=True,
            )
        events = context["sources"]["events"]
        assert events["candidate_count"] == 205
        assert events["returned_count"] == 200
        assert events["has_more"] is True
        assert events["returned_history_complete"] is False
        assert context["retrieval_projection_complete"] is False
    finally:
        _close_postgres_conversation_db(engine, connection, schema)


def test_companion_history_is_person_and_caregiver_scoped_and_not_evidence():
    engine, connection, schema = _postgres_conversation_db()
    metadata = ConversationSession.metadata
    try:
        with Session(bind=connection) as db:
            person = Person(id="person-a", name="Care recipient A")
            other_person_record = Person(id="person-b", name="Care recipient B")
            db.add_all([person, other_person_record])
            db.flush()
            db.add_all([
                Caregiver(id="caregiver-a", name="Caregiver A", relationship="family", person_id="person-a"),
                Caregiver(id="caregiver-b", name="Caregiver B", relationship="family", person_id="person-a"),
                Caregiver(id="caregiver-c", name="Caregiver C", relationship="family", person_id="person-b"),
            ])
            db.flush()
            db.add_all([
                CaregiverProfile(
                    id="profile-a", person_id="person-a", session_caregiver_id="caregiver-a",
                    name="Caregiver A", relationship="family",
                ),
                CaregiverProfile(
                    id="profile-b", person_id="person-a", session_caregiver_id="caregiver-b",
                    name="Caregiver B", relationship="family",
                ),
                CaregiverProfile(
                    id="profile-c", person_id="person-b", session_caregiver_id="caregiver-c",
                    name="Caregiver C", relationship="family",
                ),
            ])
            db.flush()
            db.add_all([
                CaregiverHandoff(
                    id="handoff-person-a", person_id="person-a",
                    from_caregiver_id="profile-a", to_caregiver_id="profile-b",
                    responsibility_type="Sleep observations",
                    scope="Overnight waking history",
                    context="Caregiver A handed over repeated overnight waking observations.",
                    acceptance_status=HandoffAcceptanceStatus.ACCEPTED,
                    acceptance_evidence="Caregiver B accepted the handoff.",
                    is_completed=True,
                ),
                CaregiverHandoff(
                    id="handoff-person-b", person_id="person-b",
                    from_caregiver_id="profile-c", to_caregiver_id="profile-c",
                    responsibility_type="Sleep observations",
                    scope="Private overnight waking history",
                    context="This handoff belongs to a different care recipient.",
                    acceptance_status=HandoffAcceptanceStatus.ACCEPTED,
                    is_completed=True,
                ),
            ])
            db.flush()
            own = ConversationSession(
                id="own-session", person_id="person-a", caregiver_id="caregiver-a", status="active"
            )
            other_caregiver = ConversationSession(
                id="other-caregiver-session", person_id="person-a",
                caregiver_id="caregiver-b", status="active"
            )
            other_person = ConversationSession(
                id="other-person-session", person_id="person-b",
                caregiver_id="caregiver-a", status="active"
            )
            db.add_all([own, other_caregiver, other_person])
            db.flush()
            db.add_all([
                ConversationMessage(
                    id="own-message", session_id=own.id, role="user",
                    content="Caregiver reported repeated waking overnight",
                    evidence_ids_json="[]",
                ),
                ConversationMessage(
                    id="assistant-message", session_id=own.id, role="assistant",
                    content="Unsupported assistant summary about waking",
                    evidence_ids_json="[]",
                ),
                ConversationMessage(
                    id="other-caregiver-message", session_id=other_caregiver.id, role="user",
                    content="Private waking detail from another caregiver",
                    evidence_ids_json="[]",
                ),
                ConversationMessage(
                    id="other-person-message", session_id=other_person.id, role="user",
                    content="Private waking detail for another person",
                    evidence_ids_json="[]",
                ),
            ])
            # Insert the current fact first so PostgreSQL can enforce the
            # immediate self-referencing supersession foreign key.
            db.execute(metadata.tables["care_facts"].insert(), [
                {
                    "id": "sleep-fact-current", "person_id": "person-a",
                    "subject_type": "person", "subject_id": "person-a",
                    "fact_type": "sleep_pattern", "fact_value": "Recent sleep report described fewer interruptions.",
                    "epistemic_status": "reported", "effective_at": datetime.now(UTC) - timedelta(days=6),
                    "recorded_at": datetime.now(UTC) - timedelta(days=6),
                    "created_at": datetime.now(UTC) - timedelta(days=6),
                    "superseded_by_fact_id": None,
                    "created_by_caregiver_id": "caregiver-a",
                },
            ])
            db.execute(metadata.tables["care_facts"].insert(), [
                {
                    "id": "sleep-fact-old", "person_id": "person-a",
                    "subject_type": "person", "subject_id": "person-a",
                    "fact_type": "sleep_pattern", "fact_value": "Earlier sleep report described frequent waking.",
                    "epistemic_status": "reported", "effective_at": datetime.now(UTC) - timedelta(days=45),
                    "recorded_at": datetime.now(UTC) - timedelta(days=45),
                    "created_at": datetime.now(UTC) - timedelta(days=45),
                    "superseded_by_fact_id": "sleep-fact-current",
                    "created_by_caregiver_id": "caregiver-a",
                },
            ])
            db.commit()
            result = _conversation_context(
                db, person_id="person-a", caregiver_id="caregiver-a",
                query="sleep waking", limit=8,
            )
            from app.services.lcr_context import _load_source_schema
            _load_source_schema.cache_clear()
            lcr_context = build_unified_lcr_context(
                db, "person-a", "caregiver-a",
                query="sleep handoff", limit_per_source=20, include_all_history=True, can_view_documents=True,
            )

        assert result["returned_count"] == 2
        handoffs = lcr_context["sources"]["handoffs"]
        assert handoffs["candidate_scan_complete"] is True
        assert handoffs["candidate_count"] == 1
        assert [item["id"] for item in handoffs["items"]] == ["handoff-person-a"]
        facts = {item["id"]: item["information_status"] for item in lcr_context["sources"]["facts"]["items"]}
        assert facts["sleep-fact-old"] == "historical_fact"
        assert facts["sleep-fact-current"] != "historical_fact"
        by_id = {item["id"]: item for item in result["items"]}
        assert set(by_id) == {"own-message", "assistant-message"}
        assert all(item["information_status"] == "conversation_context_only" for item in by_id.values())
        assert all(item["is_lcr_assertion"] is False for item in by_id.values())
        assert all(item["is_care_evidence"] is False for item in by_id.values())
        assert by_id["assistant-message"]["role"] == "assistant"
        assert by_id["own-message"]["source_attribution"] == "caregiver_companion_message"
        assert by_id["assistant-message"]["source_attribution"] == "solenos_companion_response"
        assert "Private waking detail" not in str(result)
    finally:
        _close_postgres_conversation_db(engine, connection, schema)


def test_companion_history_is_bounded_across_prior_sessions():
    engine, connection, schema = _postgres_conversation_db()
    try:
        with Session(bind=connection) as db:
            person = Person(id="person-a", name="Care recipient A")
            db.add(person)
            db.flush()
            db.add(Caregiver(
                id="caregiver-a", name="Caregiver A", relationship="family", person_id="person-a",
                timezone="America/New_York", timezone_configured=True,
            ))
            db.flush()
            active = ConversationSession(
                id="active-session", person_id="person-a",
                caregiver_id="caregiver-a", status="active"
            )
            archived = ConversationSession(
                id="archived-session", person_id="person-a",
                caregiver_id="caregiver-a", status="archived"
            )
            db.add_all([active, archived])
            db.flush()
            db.add_all([
                ConversationMessage(
                    id=f"active-{index}", session_id=active.id, role="user",
                    content=f"Caregiver note {index}", evidence_ids_json="[]"
                )
                for index in range(10)
            ])
            # Assistant turns must not consume the independent caregiver-history quota.
            db.add_all([
                ConversationMessage(
                    id=f"assistant-{index}", session_id=active.id, role="assistant",
                    content=f"Assistant response {index}", evidence_ids_json="[]"
                )
                for index in range(10)
            ])
            db.add(ConversationMessage(
                id="archived-message", session_id=archived.id, role="user",
                content="Archived caregiver note", evidence_ids_json="[]"
            ))
            db.commit()
            result = _conversation_context(
                db, person_id="person-a", caregiver_id="caregiver-a",
                query=None, limit=3,
            )
        assert result["returned_count"] == 3
        assert result["has_more"] is True
        assert result["caregiver_returned_count"] == 3
        assert result["caregiver_has_more"] is True
        assert all(item["role"] == "user" for item in result["caregiver_items"])
        assert all(
            item["session_id"] in {"active-session", "archived-session"}
            for item in result["caregiver_items"]
        )
    finally:
        _close_postgres_conversation_db(engine, connection, schema)




def test_companion_cross_session_history_keeps_a_bounded_96_message_window():
    engine, connection, schema = _postgres_conversation_db()
    try:
        with Session(bind=connection) as db:
            db.add(Person(id="long-history-person", name="Care recipient"))
            db.flush()
            db.add(Caregiver(
                id="long-history-caregiver", name="Caregiver", relationship="family",
                person_id="long-history-person",
            ))
            db.flush()
            session = ConversationSession(
                id="long-history-session", person_id="long-history-person",
                caregiver_id="long-history-caregiver", status="archived",
            )
            db.add(session)
            db.flush()
            db.add_all([
                ConversationMessage(
                    id=f"long-history-message-{index}", session_id=session.id,
                    role="user", content=f"Caregiver historical observation {index}",
                    evidence_ids_json="[]",
                )
                for index in range(110)
            ])
            db.commit()
            result = _conversation_context(
                db, person_id="long-history-person",
                caregiver_id="long-history-caregiver", query="historical observation", limit=200,
            )
            second_page = _conversation_context(
                db, person_id="long-history-person",
                caregiver_id="long-history-caregiver", query="historical observation",
                limit=96, offset=result["next_offset"],
            )
            active_session = ConversationSession(
                id="long-history-active-session", person_id="long-history-person",
                caregiver_id="long-history-caregiver", status="active",
            )
            db.add(active_session)
            db.flush()
            db.add(ConversationMessage(
                id="active-session-history-message", session_id=active_session.id,
                role="user", content="Caregiver historical observation from the active session",
                evidence_ids_json="[]",
            ))
            db.commit()
            initial_context = build_unified_lcr_context(
                db, "long-history-person", "long-history-caregiver",
                query="historical observation",
                conversation_query=None,
                include_all_history=True,
                conversation_limit=96,
                exclude_conversation_session_id=active_session.id,
            )
            recent_relevant_context = build_unified_lcr_context(
                db, "long-history-person", "long-history-caregiver",
                query="historical observation",
                conversation_query="historical observation",
                include_recent_conversation_context=True,
                conversation_limit=96,
                exclude_conversation_session_id=active_session.id,
            )
            # A later write must not shift offset boundaries or enter this
            # request's multi-page result after its initial retrieval snapshot.
            db.add(ConversationMessage(
                id="late-arriving-history-message",
                session_id=session.id,
                role="user",
                content="Caregiver historical observation arrived after retrieval began",
                evidence_ids_json="[]",
                created_at=datetime.now(UTC) + timedelta(days=1),
            ))
            db.commit()
            complete_history = _collect_full_lcr_context_pages(
                db, "long-history-person", "long-history-caregiver",
                "historical observation", initial_context,
                conversation_query=None,
                exclude_conversation_session_id=active_session.id,
                limit_per_source=96,
                max_pages=2,
                can_view_documents=False,
            )
            partial_history = _collect_full_lcr_context_pages(
                db, "long-history-person", "long-history-caregiver",
                "historical observation", initial_context,
                conversation_query="historical observation",
                exclude_conversation_session_id=active_session.id,
                limit_per_source=96,
                max_pages=1,
                can_view_documents=False,
            )
            assert _should_fetch_full_lcr_context_pages(
                recent_relevant_context, care_journey_request=False,
            ) is True
            merged_history = _collect_full_lcr_context_pages(
                db, "long-history-person", "long-history-caregiver",
                "historical observation", recent_relevant_context,
                conversation_query="historical observation",
                exclude_conversation_session_id=active_session.id,
                limit_per_source=96,
                max_pages=2,
                can_view_documents=False,
            )
        assert result["limit"] == 96
        assert result["returned_count"] == 96
        assert result["has_more"] is True
        assert result["next_offset"] == 96
        assert result["candidate_count"] == 110
        assert result["caregiver_has_more"] is True
        assert second_page["offset"] == 96
        assert second_page["returned_count"] == 14
        assert second_page["has_more"] is False
        assert second_page["caregiver_returned_count"] == 14
        assert second_page["caregiver_has_more"] is False
        assert len({
            item["id"] for item in result["items"] + second_page["items"]
        }) == 110
        assert all(item["information_status"] == "conversation_context_only" for item in result["items"] + second_page["items"])
        assert all(item["is_lcr_assertion"] is False and item["is_care_evidence"] is False for item in result["items"] + second_page["items"])
        complete_source = complete_history["sources"]["companion_conversation"]
        assert complete_source["returned_count"] == 110
        assert complete_source["caregiver_returned_count"] == 110
        assert complete_source["has_more"] is False
        assert complete_source["archive_coverage"]["complete"] is True
        assert complete_source["archive_coverage"]["pages_fetched"] == 2
        assert "active-session-history-message" not in {
            item["id"] for item in complete_source["items"]
        }
        assert "late-arriving-history-message" not in {
            item["id"] for item in complete_source["items"]
        }
        partial_source = partial_history["sources"]["companion_conversation"]
        assert partial_source["archive_coverage"]["has_more"] is True
        assert partial_source["archive_coverage"]["complete"] is False
        assert partial_source["archive_coverage"]["page_limit_reached"] is True
        merged_source = merged_history["sources"]["companion_conversation"]
        assert merged_source["returned_count"] == 110
        assert merged_source["caregiver_returned_count"] == 110
        assert merged_source["archive_coverage"]["complete"] is True
        assert "active-session-history-message" not in {
            item["id"] for item in merged_source["caregiver_items"]
        }
        assert "late-arriving-history-message" not in {
            item["id"] for item in merged_source["caregiver_items"]
        }
        assert len({item["id"] for item in merged_source["caregiver_items"]}) == 110
    finally:
        _close_postgres_conversation_db(engine, connection, schema)

def test_conversation_search_scans_past_recent_candidate_window():
    engine, connection, schema = _postgres_conversation_db()
    try:
        with Session(bind=connection) as db:
            person = Person(id="person-search", name="Care recipient")
            caregiver = Caregiver(
                id="caregiver-search", name="Caregiver", relationship="family",
                person_id="person-search",
            )
            db.add(person)
            db.flush()
            db.add(caregiver)
            db.flush()
            old_session = ConversationSession(
                id="old-search-session", person_id="person-search",
                caregiver_id="caregiver-search", status="archived",
            )
            db.add(old_session)
            db.flush()
            old_message = ConversationMessage(
                id="old-relevant-message", session_id=old_session.id, role="user",
                content="We discussed sleep and the new medication after the clinic visit.",
                evidence_ids_json="[]",
            )
            db.add(old_message)
            db.flush()
            for index in range(125):
                session = ConversationSession(
                    id=f"recent-search-session-{index}", person_id="person-search",
                    caregiver_id="caregiver-search", status="archived",
                )
                db.add(session)
                db.flush()
                db.add(ConversationMessage(
                    id=f"recent-sleep-message-{index}", session_id=session.id,
                    role="user", content=f"Caregiver mentioned sleep was unchanged on routine day {index}.",
                    evidence_ids_json="[]",
                ))
            db.commit()

            result = _conversation_context(
                db, person_id="person-search", caregiver_id="caregiver-search",
                query="What did we discuss about sleep and medication?",
                limit=8,
            )
            ids = {item["id"] for item in result["items"]}
            assert "old-relevant-message" in ids
            ranked_scores = {
                item["id"]: item["retrieval_score"] for item in result["items"]
            }
            assert ranked_scores["old-relevant-message"] > 0
            assert result["candidate_count"] == 126
            assert result["candidate_scan_complete"] is True
            assert result["has_more"] is True
            assert "old-relevant-message" in {item["id"] for item in result["caregiver_items"]}
            assert result["caregiver_candidate_count"] == 126
            assert result["caregiver_candidate_scan_complete"] is True
    finally:
        connection.close()
        engine.dispose()

def test_hybrid_retrieval_includes_all_four_persisted_source_pathways():
    engine, connection, schema = _postgres_conversation_db()
    try:
        now = datetime.now(UTC)
        with Session(bind=connection) as db:
            person = Person(id="person-a", name="Care recipient")
            other_person = Person(id="person-b", name="Different care recipient")
            caregiver = Caregiver(
                id="caregiver-a", name="Caregiver A", relationship="family", person_id="person-a",
                timezone="America/New_York", timezone_configured=True,
            )
            caregiver_b = Caregiver(
                id="caregiver-b", name="Caregiver B", relationship="family", person_id="person-a",
                timezone="America/New_York", timezone_configured=True,
            )
            caregiver_c = Caregiver(
                id="caregiver-c", name="Caregiver C", relationship="family", person_id="person-b",
                timezone="America/New_York", timezone_configured=True,
            )
            # Flush parent rows before caregivers so this fixture remains valid
            # even when mapper relationship metadata is not available for ordering.
            db.add_all([person, other_person])
            db.flush()
            db.add_all([caregiver, caregiver_b, caregiver_c])
            db.flush()
            event = CareEvent(
                id="daily-care-event", person_id="person-a", event_type="daily_observation",
                status="recorded", occurred_at=now - timedelta(days=1), title="Sleep disruption",
                description="Caregiver recorded repeated waking during the night.",
                evidence_ids=[], created_by_caregiver_id="caregiver-a",
            )
            longitudinal_events = [
                CareEvent(
                    id="sleep-history-86d", person_id="person-a", event_type="daily_observation",
                    status="recorded", occurred_at=now - timedelta(days=86),
                    title="Night-time restlessness",
                    description="Caregiver reported that she remained awake for long stretches.",
                    evidence_ids=[], created_by_caregiver_id="caregiver-a",
                ),
                CareEvent(
                    id="sleep-history-43d", person_id="person-a", event_type="daily_observation",
                    status="recorded", occurred_at=now - timedelta(days=43),
                    title="Repeated overnight waking",
                    description="Caregiver recorded several episodes of waking during the night.",
                    evidence_ids=[], created_by_caregiver_id="caregiver-a",
                ),
                CareEvent(
                    id="sleep-history-6d", person_id="person-a", event_type="daily_observation",
                    status="recorded", occurred_at=now - timedelta(days=6),
                    title="Quieter night",
                    description="Caregiver reported fewer interruptions during the overnight rest period.",
                    evidence_ids=[], created_by_caregiver_id="caregiver-a",
                ),
            ]
            document_evidence = Evidence(
                id="document-evidence", person_id="person-a", type="document",
                source_text="Uploaded clinic letter", uploaded_by_caregiver_id="caregiver-a",
            )
            failed_document_evidence = Evidence(
                id="failed-document-evidence", person_id="person-a", type="document",
                source_text="Uploaded but unreadable clinic letter", uploaded_by_caregiver_id="caregiver-a",
            )
            # A candidate envelope is not proof that its linked source is a
            # document. Daily Care evidence must never enter document retrieval.
            daily_care_evidence = Evidence(
                id="daily-care-source-evidence", person_id="person-a", type="daily_care",
                source_text="Caregiver recorded reduced appetite during Daily Care.",
                uploaded_by_caregiver_id="caregiver-a",
            )
            document_source_text = "Clinic letter: sleep disturbance was reported by the family."
            document_original_bytes = b"original clinic letter"
            document_binary_sha256 = hashlib.sha256(document_original_bytes).hexdigest()
            extraction = CaptureAnalysis(
                id="document-extraction", person_id="person-a", caregiver_id="caregiver-a",
                source_event_id=None, source_evidence_id="document-evidence", source_text=document_source_text,
                extraction_status="available", candidates={
                    "kind": "document_extraction_v1",
                    "filename": "clinic-letter.txt",
                    "mime_type": "text/plain",
                    "binary_sha256": document_binary_sha256,
                    "source_text_sha256": hashlib.sha256(document_source_text.strip().encode("utf-8")).hexdigest(),
                    "extraction_method": "server_text",
                }, review_history=[],
            )
            other_caregiver_extraction = CaptureAnalysis(
                id="other-caregiver-document", person_id="person-a", caregiver_id="caregiver-b",
                source_evidence_id="other-caregiver-evidence", source_text="Private document extraction",
                extraction_status="available", candidates={"kind": "document_extraction_v1"}, review_history=[],
            )
            failed_extraction = CaptureAnalysis(
                id="failed-document-extraction", person_id="person-a", caregiver_id="caregiver-a",
                source_evidence_id="failed-document-evidence", source_text="Must not be retrieved",
                extraction_status="failed", candidates={"kind": "document_extraction_v1"}, review_history=[],
            )
            daily_care_misclassified_extraction = CaptureAnalysis(
                id="daily-care-misclassified-as-document", person_id="person-a",
                caregiver_id="caregiver-a", source_evidence_id="daily-care-source-evidence",
                source_text="Daily Care text must remain in its own source family.",
                extraction_status="available",
                candidates={"kind": "document_extraction_v1"}, review_history=[],
            )
            other_person_event = CareEvent(
                id="other-person-event", person_id="person-b", event_type="daily_observation",
                status="recorded", occurred_at=now - timedelta(days=1), title="Private sleep event",
                description="Private record for another person", evidence_ids=[], created_by_caregiver_id="caregiver-c",
            )
            other_person_extraction = CaptureAnalysis(
                id="other-person-document", person_id="person-b", caregiver_id="caregiver-c",
                source_evidence_id="other-person-evidence", source_text="Private extraction for another person",
                extraction_status="available", candidates={"kind": "document_extraction_v1"}, review_history=[],
            )
            prior_session = ConversationSession(
                id="prior-session", person_id="person-a", caregiver_id="caregiver-a", status="archived"
            )
            other_person_session = ConversationSession(
                id="other-person-session", person_id="person-b", caregiver_id="caregiver-c", status="active"
            )
            other_caregiver_session = ConversationSession(
                id="other-caregiver-session", person_id="person-a", caregiver_id="caregiver-b", status="active"
            )
            db.add_all([
                event, *longitudinal_events, document_evidence, failed_document_evidence, daily_care_evidence,
                extraction, other_caregiver_extraction, failed_extraction, daily_care_misclassified_extraction,
                other_person_event, other_person_extraction, prior_session, other_caregiver_session, other_person_session,
            ])
            db.flush()
            # Retrieval compatibility fixture: these terminal assertion states
            # predate the current CUAF write contract. Seed them with PostgreSQL
            # Core SQL (not ORM writes) so this test can verify historical read
            # behavior without weakening the production assertion mutation guard.
            db.execute(CareAssertion.__table__.insert(), [
                {
                    "id": "accepted-assertion", "person_id": "person-a",
                    "subject_type": "person", "subject_id": "person-a",
                    "field": "sleep_pattern", "assertion_kind": "reported_state",
                    "asserted_value": "Wakes repeatedly overnight",
                    "source_label": "Caregiver review", "source_text": "Sleep is interrupted",
                    "evidence_ids": [], "assertion_status": "accepted",
                    "epistemic_state": "reported",
                    "source_context": {
                        "kind": "caregiver_reviewed_document_candidate",
                        "authority": "caregiver_reviewed_report_not_independently_verified",
                        "document_candidate": {
                            "source_attribution": "professional_documented",
                            "negation_status": "explicitly_negated",
                            "modality": "tentative", "conditionality": "conditional",
                            "temporal_context": "historical", "statement_kind": "recommendation",
                            "page_number": 2,
                        },
                    },
                    "observed_at": now - timedelta(days=1),
                    "created_by_caregiver_id": "caregiver-a",
                },
                {
                    "id": "rejected-assertion", "person_id": "person-a",
                    "subject_type": "person", "subject_id": "person-a",
                    "field": "sleep_pattern", "assertion_kind": "reported_state",
                    "asserted_value": "Rejected sleep claim",
                    "source_label": "Caregiver rejection", "source_text": "Rejected assertion",
                    "evidence_ids": [], "assertion_status": "rejected",
                    "epistemic_state": "reported",
                    "observed_at": now - timedelta(days=1),
                    "created_by_caregiver_id": "caregiver-a",
                },
                {
                    "id": "superseded-assertion", "person_id": "person-a",
                    "subject_type": "person", "subject_id": "person-a",
                    "field": "sleep_pattern", "assertion_kind": "reported_state",
                    "asserted_value": "Earlier sleep report",
                    "source_label": "Earlier caregiver report",
                    "source_text": "This report was replaced by a later caregiver correction.",
                    "evidence_ids": [], "assertion_status": "superseded",
                    "epistemic_state": "reported",
                    "observed_at": now - timedelta(days=8),
                    "created_by_caregiver_id": "caregiver-a",
                },
                {
                    "id": "withdrawn-assertion", "person_id": "person-a",
                    "subject_type": "person", "subject_id": "person-a",
                    "field": "sleep_pattern", "assertion_kind": "reported_state",
                    "asserted_value": "Previously verified sleep claim",
                    "source_label": "Caregiver withdrawal",
                    "source_text": "This previously verified sleep claim was withdrawn.",
                    "evidence_ids": [], "assertion_status": "withdrawn",
                    "epistemic_state": "verified",
                    "observed_at": now - timedelta(days=2),
                    "created_by_caregiver_id": "caregiver-a",
                },
                {
                    "id": "retracted-assertion", "person_id": "person-a",
                    "subject_type": "person", "subject_id": "person-a",
                    "field": "sleep_pattern", "assertion_kind": "reported_state",
                    "asserted_value": "Previously accepted sleep claim",
                    "source_label": "Caregiver retraction",
                    "source_text": "The caregiver later retracted this previously accepted claim.",
                    "evidence_ids": [], "assertion_status": "retracted",
                    "epistemic_state": "verified",
                    "observed_at": now - timedelta(days=3),
                    "created_by_caregiver_id": "caregiver-a",
                },
                {
                    "id": "caregiver-reviewed-assertion", "person_id": "person-a",
                    "subject_type": "person", "subject_id": "person-a",
                    "field": "sleep_pattern",
                    "assertion_kind": "caregiver_reviewed_daily_care_observation",
                    "asserted_value": "Caregiver reviewed interrupted sleep observation",
                    "source_label": "Caregiver review",
                    "source_text": "Original daily care note and caregiver correction",
                    "evidence_ids": [], "assertion_status": "caregiver_reviewed",
                    "epistemic_state": "reported",
                    "observed_at": now - timedelta(days=1),
                    "created_by_caregiver_id": "caregiver-a",
                },
                {
                    "id": "pending-assertion", "person_id": "person-a",
                    "subject_type": "person", "subject_id": "person-a",
                    "field": "sleep_pattern", "assertion_kind": "reported_state",
                    "asserted_value": "Pending sleep claim",
                    "source_label": "Unreviewed model proposal",
                    "source_text": "Sleep claim awaiting review",
                    "evidence_ids": [], "assertion_status": "reported",
                    "epistemic_state": "reported",
                    "observed_at": now - timedelta(days=1),
                    "created_by_caregiver_id": None,
                },
                {
                    "id": "other-person-assertion", "person_id": "person-b",
                    "subject_type": "person", "subject_id": "person-b",
                    "field": "sleep_pattern", "assertion_kind": "reported_state",
                    "asserted_value": "Private assertion", "source_label": "Other record",
                    "source_text": "Private", "evidence_ids": [],
                    "assertion_status": "accepted", "epistemic_state": "reported",
                    "observed_at": now - timedelta(days=1),
                },
            ])
            db.add(EvidenceUpload(
                evidence_id="document-evidence",
                filename="clinic-letter.txt",
                mime_type="text/plain",
                content=document_original_bytes,
                size_bytes=len(document_original_bytes),
                sha256=document_binary_sha256,
            ))
            db.add_all([
                ConversationMessage(
                    id="prior-session-message", session_id="prior-session", role="user",
                    content="We discussed sleep and night waking last time.", evidence_ids_json="[]",
                ),
                ConversationMessage(
                    id="other-caregiver-message", session_id="other-caregiver-session", role="user",
                    content="Private sleep details from another caregiver.", evidence_ids_json="[]",
                ),
                ConversationMessage(
                    id="other-person-message", session_id="other-person-session", role="user",
                    content="Private sleep details for another person.", evidence_ids_json="[]",
                ),
            ])
            db.commit()

            # This is intentionally a new Companion session: retrieval must find
            # the previous session's message through the shared person/caregiver scope.
            context = build_unified_lcr_context(
                db, "person-a", "caregiver-a", query="sleep", limit_per_source=20, can_view_documents=True,
            )
            temporal_context = build_unified_lcr_context(
                db, "person-a", "caregiver-a", query="sleep yesterday", limit_per_source=20, can_view_documents=True,
            )
            journey_context = build_unified_lcr_context(
                db, "person-a", "caregiver-a", query="Give me the history of sleep",
                limit_per_source=20, include_all_history=True,
            )

        sources = context["sources"]
        assert {row["id"] for row in sources["events"]["items"]} >= {"daily-care-event"}
        assert {row["id"] for row in sources["document_extractions"]["items"]} == {
            "document-extraction", "failed-document-extraction",
        }
        failed_document = next(
            row for row in sources["document_extractions"]["items"]
            if row["id"] == "failed-document-extraction"
        )
        assert failed_document["information_status"] == "document_extraction_failed"
        assert {row["id"] for row in sources["assertions"]["items"]} == {
            "accepted-assertion", "caregiver-reviewed-assertion",
            "rejected-assertion", "superseded-assertion", "withdrawn-assertion",
            "retracted-assertion",
        }
        historical_assertions = {
            row["id"]: row["information_status"]
            for row in sources["assertions"]["items"]
        }
        assert historical_assertions["rejected-assertion"] == "historical_assertion"
        assert historical_assertions["superseded-assertion"] == "historical_assertion"
        assert historical_assertions["withdrawn-assertion"] == "historical_assertion"
        assert historical_assertions["retracted-assertion"] == "historical_assertion"
        assert "pending-assertion" not in str(sources["assertions"])
        assert "failed-document-extraction" not in str(sources["assertions"])
        assert "other-caregiver-document" not in str(sources["document_extractions"])
        assert "daily-care-misclassified-as-document" not in str(sources["document_extractions"]), (
            "candidate JSON must not override the linked Evidence type"
        )
        assert "other-person-document" not in str(sources["document_extractions"])
        assert "other-person-event" not in str(sources["events"])
        assert "other-person-assertion" not in str(sources["assertions"])
        history = sources["companion_conversation"]["items"]
        assert {row["id"] for row in history} == {"prior-session-message"}
        assert "other-person-message" not in str(history)
        assert history[0]["information_status"] == "conversation_context_only"
        assert sources["document_extractions"]["items"][0]["information_status"] == "document_extracted_unreviewed"
        active_reviewed_assertions = [
            row for row in sources["assertions"]["items"]
            if row["assertion_status"] in {"accepted", "caregiver_reviewed"}
        ]
        assert {row["id"] for row in active_reviewed_assertions} == {
            "accepted-assertion", "caregiver-reviewed-assertion",
        }
        assert all(
            item["information_status"] == "caregiver_reviewed_report"
            and item["epistemic_state"] == "reported"
            for item in active_reviewed_assertions
        ), (
            "caregiver acceptance/review must not upgrade a reported assertion to verified; "
            f"actual={[(item.get('id'), item.get('information_status'), item.get('epistemic_state'), item.get('dependency_currentness'), item.get('assertion_status')) for item in active_reviewed_assertions]}"
        )
        accepted_document = next(row for row in active_reviewed_assertions if row["id"] == "accepted-assertion")
        assert accepted_document["source_context"]["authority"] == "caregiver_reviewed_report_not_independently_verified"
        assert accepted_document["source_context"]["document_candidate"]["negation_status"] == "explicitly_negated"
        companion_prompt_context = format_lcr_context_for_prompt(context)
        assert "caregiver_reviewed_report_not_independently_verified" in companion_prompt_context
        assert '"negation_status":"explicitly_negated"' in companion_prompt_context
        assert '"page_number":2' in companion_prompt_context
        assert context["retrieval_contract"]["retrieval_strategy"] == "person_scoped_lexical_temporal"
        assert temporal_context["retrieval_contract"]["temporal_window"]["basis"] == "explicit_user_temporal_expression"
        assert "daily-care-event" in {row["id"] for row in temporal_context["sources"]["events"]["items"]}
        retrieval_benchmark = evaluate_retrieval_case(
            {
                "case_id": "synthetic-full-history-events",
                "expected_relevant": [
                    {"source": "events", "id": record_id, "relevance": 2}
                    for record_id in (
                        "daily-care-event", "sleep-history-86d",
                        "sleep-history-43d", "sleep-history-6d",
                    )
                ],
                "required_sources": ["events"],
                "minimums": {
                    "precision_at_k": 1.0,
                    "recall_at_k": 1.0,
                    "reciprocal_rank": 1.0,
                    "ndcg_at_k": 1.0,
                },
            },
            journey_context,
            k=4,
        )
        assert retrieval_benchmark["passed"] is True, retrieval_benchmark
        journey_events = journey_context["sources"]["events"]
        # This isolated fixture deliberately creates only the source tables
        # needed by this scenario, not the entire production LCR schema.
        # The events source can be completely scanned while the overall care
        # history must remain partial because other required/optional sources
        # are unavailable. Never turn a complete per-source scan into a false
        # claim that the entire care history was searched.
        assert journey_context["history_coverage"] == "partial_source_history"
        coverage = journey_context["historical_understanding"]["coverage"]
        assert (
            coverage["missing_required_sources"]
            or coverage["missing_optional_sources"]
            or not coverage["retrieval_scan_complete"]
        )
        assert journey_events["candidate_scan_complete"] is True
        assert journey_events["candidate_count"] == 4
        assert journey_events["has_more"] is False
        assert {row["id"] for row in journey_events["items"]} == {
            "daily-care-event", "sleep-history-86d", "sleep-history-43d", "sleep-history-6d",
        }
    finally:
        _close_postgres_conversation_db(engine, connection, schema)



def test_postgres_lcr_context_blocks_temporally_stale_claim_lineage_and_preserves_alternative_support(create_cuaf_authorized_assertion):
    engine, connection, schema = _postgres_conversation_db()
    try:
        now = datetime.now(UTC)
        with Session(bind=connection) as db:
            db.add(Person(id="temporal-lineage-person", name="Care recipient"))
            db.flush()
            db.add(Caregiver(
                id="temporal-lineage-caregiver", name="Caregiver",
                relationship="family", person_id="temporal-lineage-person",
            ))
            db.flush()

            def assertion(claim_id, recorded_days_ago, value):
                return create_cuaf_authorized_assertion(
                    db,
                    person_id="temporal-lineage-person",
                    caregiver_id="temporal-lineage-caregiver",
                    assertion_id=claim_id,
                    field="sleep_pattern",
                    assertion_kind="reported_state",
                    asserted_value=value,
                    source_label="Caregiver report",
                    source_text=f"Caregiver reported: {value}.",
                    evidence_ids=[],
                    assertion_status="accepted",
                    observed_at=now - timedelta(days=recorded_days_ago),
                    recorded_at=now - timedelta(days=recorded_days_ago),
                    prevalidated_scope=True,
                )

            db.add_all([
                assertion("source-root", 3, "Root report updated"),
                assertion("middle-derived", 5, "Derived middle conclusion"),
                assertion("downstream-derived", 7, "Derived downstream conclusion"),
                assertion("support-a", 3, "Alternative support A updated"),
                assertion("support-b", 6, "Alternative support B remains older"),
                assertion("supported-dependent", 5, "Conclusion with two alternatives"),
                assertion("support-c", 2, "Alternative support C updated"),
                assertion("support-d", 1, "Alternative support D updated"),
                assertion("all-supports-dependent", 5, "Conclusion whose alternatives are both stale"),
            ])
            db.flush()
            db.add_all([
                EvidenceClaimDependency(
                    id="edge-middle-root", person_id="temporal-lineage-person",
                    claim_id="middle-derived", depends_on_claim_id="source-root",
                    dependency_type="requires", rationale="Middle depends on root",
                    created_by_caregiver_id="temporal-lineage-caregiver",
                ),
                EvidenceClaimDependency(
                    id="edge-downstream-middle", person_id="temporal-lineage-person",
                    claim_id="downstream-derived", depends_on_claim_id="middle-derived",
                    dependency_type="derived_from", rationale="Downstream derives from middle",
                    created_by_caregiver_id="temporal-lineage-caregiver",
                ),
                EvidenceClaimDependency(
                    id="edge-supported-a", person_id="temporal-lineage-person",
                    claim_id="supported-dependent", depends_on_claim_id="support-a",
                    dependency_type="supports", rationale="First alternative support",
                    created_by_caregiver_id="temporal-lineage-caregiver",
                ),
                EvidenceClaimDependency(
                    id="edge-supported-b", person_id="temporal-lineage-person",
                    claim_id="supported-dependent", depends_on_claim_id="support-b",
                    dependency_type="supports", rationale="Second alternative support",
                    created_by_caregiver_id="temporal-lineage-caregiver",
                ),
                EvidenceClaimDependency(
                    id="edge-all-supports-c", person_id="temporal-lineage-person",
                    claim_id="all-supports-dependent", depends_on_claim_id="support-c",
                    dependency_type="supports", rationale="First alternative support",
                    created_by_caregiver_id="temporal-lineage-caregiver",
                ),
                EvidenceClaimDependency(
                    id="edge-all-supports-d", person_id="temporal-lineage-person",
                    claim_id="all-supports-dependent", depends_on_claim_id="support-d",
                    dependency_type="supports", rationale="Second alternative support",
                    created_by_caregiver_id="temporal-lineage-caregiver",
                ),
            ])
            db.add(CareStateRevision(
                id="source-root-revision", person_id="temporal-lineage-person",
                target_type="care_assertions", target_id="source-root",
                revision_number=1, change_kind="updated",
                before_state="Earlier root state", after_state="Updated root state",
                evidence_ids=[], changed_by_caregiver_id="temporal-lineage-caregiver",
                changed_at=now - timedelta(hours=2),
            ))
            db.commit()

            context = build_lcr_context(
                db, "temporal-lineage-person",
                caregiver_id="temporal-lineage-caregiver",
                include_all_history=True, only_sources={"assertions"},
            )

        items = {
            row["id"]: row
            for row in context["sources"]["assertions"]["items"]
        }
        correction_benchmark = evaluate_retrieval_case(
            {
                "case_id": "synthetic-transitive-correction-lineage",
                "expected_relevant": [
                    {"source": "assertions", "id": record_id, "relevance": 2}
                    for record_id in (
                        "source-root", "middle-derived", "downstream-derived",
                        "supported-dependent", "all-supports-dependent",
                    )
                ],
                "required_sources": ["assertions"],
                "must_not_be_current": [
                    {"source": "assertions", "id": "middle-derived"},
                    {"source": "assertions", "id": "downstream-derived"},
                    {"source": "assertions", "id": "all-supports-dependent"},
                ],
                "minimums": {"recall_at_k": 1.0},
            },
            context,
            k=5,
        )
        assert correction_benchmark["passed"] is True, correction_benchmark
        assert items["middle-derived"]["dependency_currentness"] == "blocked"
        assert items["middle-derived"]["dependency_temporally_stale"] is True
        assert items["middle-derived"]["dependency_currentness_reason"] == "upstream_revision_newer"
        assert items["downstream-derived"]["dependency_currentness"] == "blocked"
        assert items["downstream-derived"]["dependency_temporally_stale"] is True
        assert items["supported-dependent"]["dependency_currentness"] == "current"
        assert items["supported-dependent"]["dependency_temporally_stale"] is False
        assert items["all-supports-dependent"]["dependency_currentness"] == "blocked"
        assert items["all-supports-dependent"]["dependency_temporally_stale"] is True
        assert items["middle-derived"]["information_status"] == "dependent_assertion_not_current"
        assert items["downstream-derived"]["information_status"] == "dependent_assertion_not_current"
    finally:
        _close_postgres_conversation_db(engine, connection, schema)



def test_legacy_document_page_gaps_override_available_aggregate_status():
    from app.services.lcr_context import _information_status

    status, explanation = _information_status(
        "document_extractions",
        {
            "extraction_status": "available",
            "extraction_metadata": {
                "page_count": 4,
                "processed_page_numbers": [1, 2, 4],
                "unprocessed_page_numbers": [3],
                "unreadable_page_numbers": [],
            },
        },
    )

    assert status == "document_extraction_partial"
    assert "Pages not yet processed: 3." in explanation
    assert "do not treat this extraction as the complete document" in explanation


def test_temporal_retrieval_rejects_invalid_and_reversed_explicit_dates():
    now = datetime(2026, 11, 6, 12, tzinfo=UTC)
    with pytest.raises(ValueError, match="Invalid calendar date"):
        _temporal_window("What happened on 2026-02-30?", now=now)
    with pytest.raises(ValueError, match="start date is after the end date"):
        _temporal_window(
            "Show care history between 2026-11-07 and 2026-11-01",
            now=now,
        )


def test_temporal_retrieval_resolves_named_month_and_day_dates():
    now = datetime(2026, 11, 6, 12, tzinfo=UTC)

    month = _temporal_window("What happened in March 2025?", now=now)
    assert month is not None
    assert month["start"] == "2025-03-01T00:00:00+00:00"
    assert month["end"].startswith("2025-03-31T23:59:59")

    abbreviated_month = _temporal_window("Show me care from Sept 2024", now=now)
    assert abbreviated_month is not None
    assert abbreviated_month["start"] == "2024-09-01T00:00:00+00:00"
    assert abbreviated_month["end"].startswith("2024-09-30T23:59:59")

    full_date = _temporal_window("What happened on March 4th, 2025?", now=now)
    assert full_date is not None
    assert full_date["start"] == "2025-03-04T00:00:00+00:00"
    assert full_date["end"].startswith("2025-03-04T23:59:59")

    reversed_date = _temporal_window("What happened on 4 March 2025?", now=now)
    assert reversed_date is not None
    assert reversed_date["start"] == "2025-03-04T00:00:00+00:00"


def test_temporal_retrieval_rejects_invalid_named_month_dates():
    with pytest.raises(ValueError, match="Invalid calendar date"):
        _temporal_window(
            "What happened on February 30, 2025?",
            now=datetime(2026, 11, 6, 12, tzinfo=UTC),
        )


def test_temporal_retrieval_uses_exclusive_before_and_after_date_boundaries():
    now = datetime(2026, 11, 6, 12, tzinfo=UTC)
    before = _temporal_window("What happened before 2026-11-06?", now=now)
    after = _temporal_window("What happened after 2026-11-05?", now=now)
    assert before is not None and after is not None
    assert before["start"] == "0002-01-01T00:00:00+00:00"
    assert before["end"].startswith("2026-11-05T23:59:59")
    assert after["start"] == "2026-11-06T00:00:00+00:00"
    assert after["end"].startswith("9998-12-31T23:59:59")


def test_temporal_retrieval_resolves_explicit_relative_windows():
    now = datetime(2026, 11, 6, 12, tzinfo=UTC)
    window = _temporal_window("What happened yesterday with sleep?", now=now)
    assert window is not None
    assert window["start"] == "2026-11-05T00:00:00+00:00"
    assert window["end"].startswith("2026-11-05T23:59:59")
    assert _temporal_window("Tell me about sleep", now=now) is None
    local_window = _temporal_window(
        "What happened yesterday?",
        now=datetime(2026, 11, 6, 2, tzinfo=UTC),
        timezone_name="America/Los_Angeles",
    )
    assert local_window is not None
    assert local_window["start"] == "2026-11-04T08:00:00+00:00"
    assert local_window["timezone"] == "America/Los_Angeles"


def test_hybrid_retrieval_four_sources_and_status_gate_on_local_sqlite():
    engine, connection = _sqlite_retrieval_db()
    try:
        now = datetime.now(UTC)
        with connection.begin():
            connection.execute(Person.__table__.insert(), {"id": "person-local", "name": "Care recipient"})
            connection.execute(Caregiver.__table__.insert(), {
                "id": "caregiver-local", "name": "Caregiver", "relationship": "family",
                "person_id": "person-local", "timezone": "Africa/Lagos", "timezone_configured": True,
            })
            connection.execute(CareEvent.__table__.insert(), {
                "id": "daily-event-local", "person_id": "person-local", "event_type": "daily_observation",
                "status": "recorded", "occurred_at": now - timedelta(days=1), "occurred_at_precision": "exact", "title": "Sleep disruption",
                "description": "Repeated waking overnight", "evidence_ids": [], "created_by_caregiver_id": "caregiver-local",
            })
            connection.execute(CareActionOutcome.__table__.insert(), {
                "id": "action-outcome-local", "person_id": "person-local",
                "action_id": "follow-up-action-local", "action_type": "care_follow_up",
                "outcome_status": "completed", "notes": "Caregiver confirmed the sleep follow-up was completed.",
                "correction_text": None, "evidence_ids": [],
                "created_by_caregiver_id": "caregiver-local", "created_at": now,
            })
            connection.execute(CareAssertion.__table__.insert(), [
                {
                    "id": "accepted-local", "person_id": "person-local", "subject_type": "person", "subject_id": "person-local",
                    "field": "sleep_pattern", "assertion_kind": "reported_state", "asserted_value": "Repeated waking",
                    "source_label": "Caregiver review", "source_text": "Sleep interrupted", "evidence_ids": [],
                    "assertion_status": "accepted", "observed_at": now - timedelta(days=1),
                },
                {
                    "id": "pending-local", "person_id": "person-local", "subject_type": "person", "subject_id": "person-local",
                    "field": "sleep_pattern", "assertion_kind": "reported_state", "asserted_value": "Pending claim",
                    "source_label": "Model proposal", "source_text": "Unreviewed sleep claim", "evidence_ids": [],
                    "assertion_status": "reported", "observed_at": now - timedelta(days=1),
                },
                {
                    "id": "caregiver-reviewed-local", "person_id": "person-local", "subject_type": "person", "subject_id": "person-local",
                    "field": "sleep_pattern", "assertion_kind": "caregiver_reviewed_daily_care_observation",
                    "asserted_value": "Caregiver reviewed sleep observation", "source_label": "Caregiver review",
                    "source_text": "Original and corrected Daily Care values", "evidence_ids": [],
                    "assertion_status": "caregiver_reviewed", "observed_at": now - timedelta(days=1),
                    "created_by_caregiver_id": "caregiver-local",
                },
            ])
            local_document_text = "Clinic letter reports sleep disturbance."
            local_document_bytes = b"Original local clinic letter bytes"
            local_document_sha256 = hashlib.sha256(local_document_bytes).hexdigest()
            connection.execute(Evidence.__table__.insert(), {
                "id": "document-evidence-local",
                "person_id": "person-local",
                "type": "document",
                "source_text": local_document_text,
                "uploaded_by_caregiver_id": "caregiver-local",
                "reported_by_caregiver_id": "caregiver-local",
                "evidence_status": "active",
            })
            connection.execute(EvidenceUpload.__table__.insert(), {
                "evidence_id": "document-evidence-local",
                "filename": "clinic-letter.txt",
                "mime_type": "text/plain",
                "content": local_document_bytes,
                "size_bytes": len(local_document_bytes),
                "sha256": local_document_sha256,
            })
            connection.execute(CaptureAnalysis.__table__.insert(), {
                "id": "document-local", "person_id": "person-local", "caregiver_id": "caregiver-local",
                "source_evidence_id": "document-evidence-local", "source_text": local_document_text,
                "extraction_status": "available", "candidates": {
                    "kind": "document_extraction_v1",
                    "filename": "clinic-letter.txt",
                    "mime_type": "text/plain",
                    "binary_sha256": local_document_sha256,
                    "source_text_sha256": hashlib.sha256(local_document_text.strip().encode("utf-8")).hexdigest(),
                }, "review_history": [],
            })
            connection.execute(ConversationSession.__table__.insert(), {
                "id": "old-session-local", "person_id": "person-local", "caregiver_id": "caregiver-local", "status": "archived",
            })
            connection.execute(ConversationMessage.__table__.insert(), {
                "id": "old-message-local", "session_id": "old-session-local", "role": "user",
                "content": "We discussed sleep and night waking before.", "evidence_ids_json": "[]",
                "source_record_refs_json": "[]",
            })
        with Session(bind=connection) as db:
            context = build_unified_lcr_context(db, "person-local", "caregiver-local", query="sleep", can_view_documents=True)
            yesterday = build_unified_lcr_context(db, "person-local", "caregiver-local", query="sleep yesterday", can_view_documents=True)
        sources = context["sources"]
        assert "daily-event-local" in {row["id"] for row in sources["events"]["items"]}
        assert {row["id"] for row in sources["action_outcomes"]["items"]} == {"action-outcome-local"}
        assert sources["action_outcomes"]["items"][0]["outcome_status"] == "completed"
        assert "Caregiver confirmed the sleep follow-up was completed." in str(sources["action_outcomes"]["items"][0])
        assert {row["id"] for row in sources["document_extractions"]["items"]} == {"document-local"}
        assert {row["id"] for row in sources["assertions"]["items"]} == {
            "accepted-local", "caregiver-reviewed-local"
        }
        assert "pending-local" not in str(sources["assertions"])
        assert {row["id"] for row in sources["companion_conversation"]["items"]} == {"old-message-local"}
        assert "daily-event-local" in {row["id"] for row in yesterday["sources"]["events"]["items"]}
        assert sources["document_extractions"]["items"][0]["information_status"] == "document_extracted_unreviewed"
    finally:
        connection.close()
        engine.dispose()


def test_last_year_uses_previous_calendar_year_in_caregiver_timezone():
    window = _temporal_window(
        "What happened last year?",
        now=datetime(2026, 11, 15, 12, tzinfo=UTC),
        timezone_name="America/Los_Angeles",
    )
    assert window is not None
    assert window["basis"] == "explicit_previous_calendar_year"
    assert window["timezone"] == "America/Los_Angeles"
    assert window["start"] == "2025-01-01T08:00:00+00:00"
    assert window["end"] == "2026-01-01T07:59:59.999999+00:00"


def test_past_year_uses_rolling_twelve_month_window_in_caregiver_timezone():
    window = _temporal_window(
        "What changed in the past year?",
        now=datetime(2026, 11, 15, 12, tzinfo=UTC),
        timezone_name="America/Los_Angeles",
    )
    assert window is not None
    assert window["basis"] == "explicit_rolling_past_year"
    assert window["timezone"] == "America/Los_Angeles"
    assert window["start"] == "2025-11-15T08:00:00+00:00"
    assert window["end"] == "2026-11-16T07:59:59.999999+00:00"


def test_numbered_multi_year_window_is_rolling_and_timezone_aware():
    window = _temporal_window(
        "What changed in the last 2 years?",
        now=datetime(2026, 11, 15, 12, tzinfo=UTC),
        timezone_name="America/Los_Angeles",
    )
    assert window is not None
    assert window["basis"] == "explicit_rolling_past_2_years"
    assert window["timezone"] == "America/Los_Angeles"
    assert window["start"] == "2024-11-15T08:00:00+00:00"
    assert window["end"] == "2026-11-16T07:59:59.999999+00:00"


def test_written_number_multi_year_window_is_understood():
    window = _temporal_window(
        "What happened over the last two years?",
        now=datetime(2026, 11, 15, 12, tzinfo=UTC),
    )
    assert window is not None
    assert window["basis"] == "explicit_rolling_past_2_years"
    assert window["start"] == "2024-11-15T00:00:00+00:00"


def test_numbered_multi_year_window_clamps_leap_day_and_rejects_unbounded_ranges():
    leap_window = _temporal_window(
        "Show me the past 2 years",
        now=datetime(2024, 2, 29, 12, tzinfo=UTC),
    )
    assert leap_window is not None
    assert leap_window["start"] == "2022-02-28T00:00:00+00:00"
    with pytest.raises(ValueError, match="between one and twenty years"):
        _temporal_window("Show me the last 0 years", now=datetime(2026, 11, 6, 12, tzinfo=UTC))
    with pytest.raises(ValueError, match="between one and twenty years"):
        _temporal_window("Show me the past 21 years", now=datetime(2026, 11, 6, 12, tzinfo=UTC))


def test_long_relative_windows_are_not_silently_clamped_to_one_year():
    now = datetime(2026, 11, 15, 12, tzinfo=UTC)

    months = _temporal_window("What changed in the last 18 months?", now=now)
    days = _temporal_window("What changed in the past 500 days?", now=now)
    weeks = _temporal_window("What changed in the last 80 weeks?", now=now)

    assert months is not None and months["start"] == "2025-05-15T00:00:00+00:00"
    assert days is not None and days["start"] == "2025-07-04T00:00:00+00:00"
    assert weeks is not None and weeks["start"] == "2025-05-05T00:00:00+00:00"


def test_unsupported_long_relative_windows_fail_instead_of_silently_narrowing():
    now = datetime(2026, 11, 15, 12, tzinfo=UTC)

    with pytest.raises(ValueError, match="between one day and twenty years"):
        _temporal_window("What happened in the last 8000 days?", now=now)
    with pytest.raises(ValueError, match="between one week and twenty years"):
        _temporal_window("What happened in the last 1100 weeks?", now=now)
    with pytest.raises(ValueError, match="between one month and twenty years"):
        _temporal_window("What happened in the last 241 months?", now=now)
    with pytest.raises(ValueError, match="between one and twenty years"):
        _temporal_window("What happened in the past 100 years?", now=now)


def test_past_year_clamps_leap_day_when_prior_year_is_not_leap():
    window = _temporal_window(
        "Show me the past year",
        now=datetime(2025, 2, 28, 12, tzinfo=UTC),
    )
    assert window is not None
    assert window["start"] == "2024-02-28T00:00:00+00:00"


def test_this_year_is_bounded_from_local_january_first_through_today():
    window = _temporal_window(
        "Show me what changed this year.",
        now=datetime(2026, 11, 15, 12, tzinfo=UTC),
        timezone_name="UTC",
    )
    assert window is not None
    assert window["basis"] == "explicit_current_calendar_year"
    assert window["start"] == "2026-01-01T00:00:00+00:00"
    assert window["end"].startswith("2026-11-15T23:59:59")


def test_explicit_year_query_scans_the_full_calendar_year():
    window = _temporal_window(
        "What happened in 2025?",
        now=datetime(2026, 11, 15, 12, tzinfo=UTC),
        timezone_name="UTC",
    )
    assert window is not None
    assert window["start"] == "2025-01-01T00:00:00+00:00"
    assert window["end"] == "2025-12-31T23:59:59.999999+00:00"


def test_explicit_year_range_uses_caregiver_local_timezone():
    window = _temporal_window(
        "Show me the care history during 2024.",
        now=datetime(2026, 11, 15, 12, tzinfo=UTC),
        timezone_name="America/Los_Angeles",
    )
    assert window is not None
    assert window["start"] == "2024-01-01T08:00:00+00:00"
    assert window["end"] == "2025-01-01T07:59:59.999999+00:00"


def test_calendar_year_filter_does_not_require_year_in_care_note_or_message_text():
    engine, connection = _sqlite_retrieval_db()
    now = datetime(2026, 11, 15, 12, tzinfo=UTC)
    window = _temporal_window("What happened in 2025?", now=now, timezone_name="UTC")
    try:
        with Session(bind=connection) as db:
            db.add(Person(id="year-person", name="Care recipient"))
            db.flush()
            db.add(Caregiver(
                id="year-caregiver", name="Caregiver", relationship="family",
                person_id="year-person",
            ))
            db.flush()
            db.add_all([
                CareEvent(
                    id="event-in-2025", person_id="year-person",
                    event_type="daily_observation", status="recorded",
                    occurred_at=datetime(2025, 6, 10, 9, tzinfo=UTC),
                    title="Night waking", description="Caregiver recorded repeated waking.",
                    evidence_ids=[], created_by_caregiver_id="year-caregiver",
                ),
                CareEvent(
                    id="event-in-2024", person_id="year-person",
                    event_type="daily_observation", status="recorded",
                    occurred_at=datetime(2024, 12, 31, 9, tzinfo=UTC),
                    title="Night waking", description="Caregiver recorded repeated waking.",
                    evidence_ids=[], created_by_caregiver_id="year-caregiver",
                ),
            ])
            session = ConversationSession(
                id="year-session", person_id="year-person", caregiver_id="year-caregiver", status="active"
            )
            db.add(session)
            db.flush()
            db.add_all([
                ConversationMessage(
                    id="message-in-2025", session_id=session.id, role="user",
                    content="We discussed night waking.", evidence_ids_json="[]",
                    created_at=datetime(2025, 6, 10, 10, tzinfo=UTC),
                ),
                ConversationMessage(
                    id="message-in-2024", session_id=session.id, role="user",
                    content="We discussed night waking.", evidence_ids_json="[]",
                    created_at=datetime(2024, 12, 31, 10, tzinfo=UTC),
                ),
            ])
            db.commit()
            care_context = build_lcr_context(
                db, "year-person", caregiver_id="year-caregiver",
                query="What happened in 2025?", temporal_window=window,
            )
            conversation_context = _conversation_context(
                db, person_id="year-person", caregiver_id="year-caregiver",
                query="What happened in 2025?", limit=8, temporal_window=window,
            )
            exact_date_window = _temporal_window(
                "What happened on 2025-06-10?", now=now, timezone_name="UTC"
            )
            exact_date_care_context = build_lcr_context(
                db, "year-person", caregiver_id="year-caregiver",
                query="What happened on 2025-06-10?", temporal_window=exact_date_window,
            )
            exact_date_conversation_context = _conversation_context(
                db, person_id="year-person", caregiver_id="year-caregiver",
                query="What happened on 2025-06-10?", limit=8,
                temporal_window=exact_date_window,
            )
        assert {item["id"] for item in care_context["sources"]["events"]["items"]} == {"event-in-2025"}
        assert {item["id"] for item in conversation_context["items"]} == {"message-in-2025"}
        assert {item["id"] for item in exact_date_care_context["sources"]["events"]["items"]} == {"event-in-2025"}
        assert {item["id"] for item in exact_date_conversation_context["items"]} == {"message-in-2025"}
    finally:
        connection.close()
        engine.dispose()


def test_withdrawn_or_superseded_care_facts_remain_historical():
    for item in (
        {"superseded_by_fact_id": "replacement-fact", "epistemic_status": "verified"},
        {"superseded_by_fact_id": None, "epistemic_status": "withdrawn"},
        {"superseded_by_fact_id": None, "epistemic_status": "superseded"},
    ):
        status, explanation = _information_status("facts", item)
        assert status == "historical_fact"
        assert "do not present it as current" in explanation


def test_corrections_remain_caregiver_attributed_and_not_independently_verified():
    for processing_status, expected in (
        ("completed", "caregiver_correction_applied"),
        ("pending", "caregiver_correction_pending"),
        ("failed", "caregiver_correction_processing_failed"),
    ):
        status, explanation = _information_status(
            "corrections",
            {
                "processing_status": processing_status,
                "original_text": "Medication was given.",
                "corrected_text": "Caregiver did not witness it.",
                "caregiver_id": "caregiver-1",
            },
        )
        assert status == expected
        assert "caregiver-submitted correction" in explanation
        assert "not independent verification" in explanation


def test_invalidated_or_superseded_care_events_remain_historical():
    for event_status in ("invalidated", "superseded", "withdrawn", "deleted"):
        status, explanation = _information_status("events", {"status": event_status})
        assert status == "historical_event"
        assert "do not present it as current care information" in explanation

    status, explanation = _information_status("events", {"status": "unparsed_raw"})
    assert status == "unprocessed_capture"
    assert "not an accepted care event" in explanation


def test_topic_search_keeps_failed_document_extractions_as_visible_evidence_gaps():
    table = CaptureAnalysis.__table__
    statement, searchable = _apply_text_search_filter(
        table.select(),
        table,
        "document_extractions",
        ["medication"],
    )
    sql = str(statement)
    parameters = statement.compile().params

    assert searchable is True
    assert "source_text" in sql
    assert "extraction_status IN" in sql
    assert "failed" in str(parameters)
    assert "processing" in str(parameters)


def test_withdrawn_or_superseded_evidence_never_reads_as_current():
    for item in (
        {"evidence_status": "withdrawn", "epistemic_status": "caregiver_reported"},
        {"evidence_status": "superseded", "epistemic_status": "verified"},
        {"evidence_status": "active", "epistemic_status": "withdrawn"},
    ):
        status, explanation = _information_status("evidence", item)
        assert status == "historical_evidence"
        assert "do not treat it as current evidence" in explanation


def test_postgres_document_topic_retrieval_returns_verbatim_passage_beyond_preview():
    engine, connection, schema = _postgres_conversation_db()
    try:
        exact_passage = (
            "Page 4: The clinic letter says the medication was held until Friday, "
            "according to the discharge note."
        )
        source_text = ("Page 1: Routine administrative information. " * 180) + "\n" + exact_passage
        with Session(bind=connection) as db:
            person = Person(id="document-passage-person", name="Care recipient")
            db.add(person)
            db.flush()
            caregiver = Caregiver(
                id="document-passage-caregiver", name="Caregiver",
                relationship="family", person_id=person.id,
            )
            db.add(caregiver)
            db.flush()
            original_bytes = b"Original long clinic letter upload"
            original_sha256 = hashlib.sha256(original_bytes).hexdigest()
            db.add(Evidence(
                id="long-document-evidence",
                person_id=person.id,
                type="document",
                source_text=source_text,
                uploaded_by_caregiver_id=caregiver.id,
            ))
            db.flush()
            db.add(EvidenceUpload(
                evidence_id="long-document-evidence",
                filename="long-clinic-letter.txt",
                mime_type="text/plain",
                content=original_bytes,
                size_bytes=len(original_bytes),
                sha256=original_sha256,
            ))
            db.add(CaptureAnalysis(
                id="long-document-passage",
                person_id=person.id,
                caregiver_id=caregiver.id,
                source_evidence_id="long-document-evidence",
                source_text=source_text,
                extraction_status="available",
                candidates={
                    "kind": "document_extraction_v1",
                    "filename": "long-clinic-letter.txt",
                    "mime_type": "text/plain",
                    "binary_sha256": original_sha256,
                    "source_text_sha256": hashlib.sha256(source_text.strip().encode("utf-8")).hexdigest(),
                },
                review_history=[],
            ))
            db.flush()
            context = build_lcr_context(
                db,
                person.id,
                caregiver_id=caregiver.id,
                query="What does the clinic letter say about medication?",
                can_view_documents=True,
            )

        extraction = next(
            item for item in context["sources"]["document_extractions"]["items"]
            if item["id"] == "long-document-passage"
        )
        assert extraction["source_text"].endswith("… [truncated]")
        assert extraction["extraction_metadata"]["original_upload_present"] is True
        assert extraction["extraction_metadata"]["binary_integrity_verified"] is True
        assert extraction["extraction_metadata"]["source_text_integrity_verified"] is True
        assert any(exact_passage in item["text"] for item in extraction["retrieved_source_passages"])
        prompt = format_lcr_context_for_prompt(context, max_chars=12000)
        assert exact_passage in prompt
    finally:
        connection.close()
        engine.dispose()


def test_postgres_lcr_preserves_exact_document_quotation_for_companion(create_cuaf_authorized_assertion):
    engine, connection, schema = _postgres_conversation_db()
    try:
        quote = "The exact wording from the scanned clinic letter. " * 75
        with Session(bind=connection) as db:
            person = Person(id="exact-quote-person", name="Care recipient")
            db.add(person)
            db.flush()
            caregiver = Caregiver(
                id="exact-quote-caregiver", name="Caregiver",
                relationship="family", person_id=person.id,
            )
            db.add(caregiver)
            db.flush()
            create_cuaf_authorized_assertion(
                db,
                person_id=person.id,
                caregiver_id=caregiver.id,
                assertion_id="exact-document-quote-assertion",
                field="clinic_letter_statement",
                assertion_kind="document_reviewed_observation",
                asserted_value="A source-backed statement",
                source_label="Caregiver-reviewed document",
                source_text=quote,
                evidence_ids=["exact-document-evidence"],
                assertion_status="accepted",
                prevalidated_scope=True,
            )
            context = build_lcr_context(
                db, person.id, caregiver_id=caregiver.id, include_all_history=True,
            )
        assertion = next(
            item for item in context["sources"]["assertions"]["items"]
            if item["id"] == "exact-document-quote-assertion"
        )
        assert assertion["source_text"] == quote
        prompt = format_lcr_context_for_prompt(context, max_chars=12000)
        assert quote in prompt
    finally:
        connection.close()
        engine.dispose()


def test_postgres_lcr_keeps_failed_and_pending_document_extractions_visible():
    engine, connection, schema = _postgres_conversation_db()
    try:
        with Session(bind=connection) as db:
            person = Person(id="document-status-person", name="Care recipient")
            db.add(person)
            db.flush()
            caregiver = Caregiver(
                id="document-status-caregiver", name="Caregiver",
                relationship="family", person_id=person.id,
            )
            db.add(caregiver)
            db.flush()
            secondary_caregiver = Caregiver(
                id="document-status-secondary", name="Second Caregiver",
                relationship="family", person_id=person.id,
            )
            db.add(secondary_caregiver)
            db.flush()
            db.add_all([
                Evidence(
                    id="failed-document-evidence",
                    person_id=person.id,
                    type="document",
                    source_text="Unreadable clinic letter.",
                    uploaded_by_caregiver_id=caregiver.id,
                ),
                Evidence(
                    id="pending-document-evidence",
                    person_id=person.id,
                    type="document",
                    source_text="Clinic letter awaiting extraction.",
                    uploaded_by_caregiver_id=caregiver.id,
                ),
                Evidence(
                    id="deleted-document-evidence",
                    person_id=person.id,
                    type="document",
                    source_text="",
                    uploaded_by_caregiver_id=caregiver.id,
                    evidence_status="deleted_by_caregiver",
                ),
            ])
            db.flush()
            db.add_all([
                CaptureAnalysis(
                    id="failed-document-status",
                    person_id=person.id,
                    caregiver_id=caregiver.id,
                    source_evidence_id="failed-document-evidence",
                    source_text="",
                    extraction_status="failed",
                    candidates={
                        "kind": "document_extraction_v1",
                        "filename": "unreadable-clinic-scan.pdf",
                    },
                    review_history=[],
                ),
                CaptureAnalysis(
                    id="pending-document-status",
                    person_id=person.id,
                    caregiver_id=caregiver.id,
                    source_evidence_id="pending-document-evidence",
                    source_text="",
                    extraction_status="processing",
                    candidates={
                        "kind": "document_extraction_v1",
                        "filename": "processing-clinic-scan.pdf",
                    },
                    review_history=[],
                ),
                CaptureAnalysis(
                    id="deleted-document-status",
                    person_id=person.id,
                    # Simulate a derived extraction retained under a different
                    # caregiver identity after the uploader deletes the source.
                    caregiver_id=secondary_caregiver.id,
                    source_evidence_id="deleted-document-evidence",
                    source_text="Medication changed to 20 mg.",
                    extraction_status="completed",
                    candidates={
                        "kind": "document_extraction_v1",
                        "filename": "deleted-clinic-scan.pdf",
                    },
                    review_history=[],
                ),
            ])
            db.flush()
            context = build_lcr_context(
                db,
                person.id,
                caregiver_id=caregiver.id,
                query="What does the clinic letter say about medication?",
                can_view_documents=True,
            )

        extractions = {
            item["id"]: item
            for item in context["sources"]["document_extractions"]["items"]
        }
        assert extractions["failed-document-status"]["information_status"] == "document_extraction_failed"
        assert extractions["pending-document-status"]["information_status"] == "document_extraction_pending"
        assert "failed-document-status" in str(context["sources"]["document_extractions"])
        assert "pending-document-status" in str(context["sources"]["document_extractions"])
        assert "deleted-document-status" not in extractions
        assert "Medication changed to 20 mg." not in str(context["sources"]["document_extractions"])
    finally:
        connection.close()
        engine.dispose()


def test_postgres_lcr_marks_superseded_observation_versions_as_historical():
    engine, connection, schema = _postgres_conversation_db()
    try:
        with Session(bind=connection) as db:
            person = Person(id="observation-correction-person", name="Care recipient")
            db.add(person)
            db.flush()
            caregiver = Caregiver(
                id="observation-correction-caregiver", name="Caregiver",
                relationship="family", person_id=person.id,
            )
            db.add(caregiver)
            db.flush()
            db.add(Evidence(
                id="observation-correction-evidence",
                person_id=person.id,
                type="care_note",
                source_text="Caregiver correction source note.",
                uploaded_by_caregiver_id=caregiver.id,
                reported_by_caregiver_id=caregiver.id,
                evidence_status="active",
            ))
            db.flush()
            original = EvidenceObservation(
                id="observation-original",
                person_id=person.id,
                evidence_id="observation-correction-evidence",
                observation_kind="caregiver_report",
                epistemic_status="reported",
                subject_label="Care recipient",
                attribute="falls",
                value_text="One fall was reported.",
                source_passage="I saw one fall yesterday.",
                source_span_start=0,
                source_span_end=23,
                extraction_method="caregiver_report",
                extraction_version="1",
                created_by_caregiver_id=caregiver.id,
            )
            corrected = EvidenceObservation(
                id="observation-corrected",
                person_id=person.id,
                evidence_id="observation-correction-evidence",
                supersedes_observation_id=original.id,
                correction_rationale="The caregiver corrected the count after checking the original note.",
                observation_kind="caregiver_report",
                epistemic_status="reported",
                subject_label="Care recipient",
                attribute="falls",
                value_text="Two falls were reported.",
                source_passage="I saw two falls yesterday.",
                source_span_start=0,
                source_span_end=24,
                extraction_method="caregiver_correction",
                extraction_version="1",
                created_by_caregiver_id=caregiver.id,
            )
            db.add_all([original, corrected])
            db.flush()
            context = build_lcr_context(
                db, person.id, caregiver_id=caregiver.id, include_all_history=True,
            )

        observations = {
            item["id"]: item
            for item in context["sources"]["evidence_observations"]["items"]
        }
        assert observations["observation-original"]["information_status"] == "historical_observation"
        assert observations["observation-original"]["superseded_by_observation_ids"] == ["observation-corrected"]
        assert observations["observation-corrected"]["information_status"] != "historical_observation"
        assert observations["observation-corrected"]["supersedes_observation_id"] == "observation-original"
    finally:
        connection.close()
        engine.dispose()


def test_postgres_historical_scan_includes_delayed_report_and_recording_timestamps():
    engine, connection, schema = _postgres_conversation_db()
    try:
        window = _temporal_window(
            "What happened in March 2025?",
            now=datetime(2026, 11, 15, 12, tzinfo=UTC),
            timezone_name="UTC",
        )
        assert window is not None
        with Session(bind=connection) as db:
            person = Person(id="delayed-history-person", name="Care recipient")
            db.add(person)
            db.flush()
            caregiver = Caregiver(
                id="delayed-history-caregiver", name="Caregiver",
                relationship="family", person_id=person.id,
            )
            db.add(caregiver)
            db.flush()

            # Exercise the production temporal predicate against PostgreSQL
            # using the separate event-time, report-time and upload-time clocks.
            db.add_all([
                Evidence(
                    id="reported-in-window", person_id=person.id, type="care_note",
                    source_text="Caregiver reported this event in March.",
                    uploaded_by_caregiver_id=caregiver.id,
                    reported_by_caregiver_id=caregiver.id,
                    reported_at=datetime(2025, 3, 12, 10, tzinfo=UTC),
                    uploaded_at=datetime(2026, 1, 2, 10, tzinfo=UTC),
                    evidence_status="active",
                ),
                Evidence(
                    id="uploaded-in-window", person_id=person.id, type="care_note",
                    source_text="This source was uploaded in March.",
                    uploaded_by_caregiver_id=caregiver.id,
                    reported_by_caregiver_id=caregiver.id,
                    uploaded_at=datetime(2025, 3, 14, 10, tzinfo=UTC),
                    evidence_status="active",
                ),
                Evidence(
                    id="outside-window", person_id=person.id, type="care_note",
                    source_text="This source is outside the requested window.",
                    uploaded_by_caregiver_id=caregiver.id,
                    reported_by_caregiver_id=caregiver.id,
                    reported_at=datetime(2024, 12, 20, 10, tzinfo=UTC),
                    uploaded_at=datetime(2026, 1, 2, 10, tzinfo=UTC),
                    evidence_status="active",
                ),
                Evidence(
                    id="deleted-in-window", person_id=person.id, type="care_note",
                    source_text="This source was deleted by the caregiver.",
                    uploaded_by_caregiver_id=caregiver.id,
                    reported_by_caregiver_id=caregiver.id,
                    reported_at=datetime(2025, 3, 13, 10, tzinfo=UTC),
                    uploaded_at=datetime(2025, 3, 13, 10, tzinfo=UTC),
                    evidence_status="deleted_by_caregiver",
                ),
            ])
            db.flush()

            db.add_all([
                CareEvent(
                    id="recorded-in-window", person_id=person.id,
                    event_type="daily_observation", status="recorded",
                    occurred_at=datetime(2024, 12, 20, 9, tzinfo=UTC),
                    occurred_at_precision="exact",
                    occurred_at_timezone="UTC",
                    recorded_at=datetime(2025, 3, 15, 9, tzinfo=UTC),
                    title="Delayed care entry",
                    description="The caregiver entered this earlier event in March.",
                    evidence_ids=[], created_by_caregiver_id=caregiver.id,
                ),
                CareEvent(
                    id="unknown-event-time-recorded-in-window", person_id=person.id,
                    event_type="daily_observation", status="recorded",
                    occurred_at=None, occurred_at_precision="unknown",
                    occurred_at_timezone="UTC",
                    recorded_at=datetime(2025, 3, 16, 9, tzinfo=UTC),
                    title="Event date not remembered",
                    description="Caregiver could not recall when this happened.",
                    evidence_ids=[], created_by_caregiver_id=caregiver.id,
                    time_provenance="unknown",
                ),
                CareEvent(
                    id="outside-recording-window", person_id=person.id,
                    event_type="daily_observation", status="recorded",
                    occurred_at=datetime(2024, 12, 19, 9, tzinfo=UTC),
                    recorded_at=datetime(2024, 12, 20, 9, tzinfo=UTC),
                    title="Earlier care entry",
                    description="This entry was recorded before March.",
                    evidence_ids=[], created_by_caregiver_id=caregiver.id,
                ),
            ])
            db.flush()
            context = build_lcr_context(
                db, person.id, caregiver_id=caregiver.id,
                query="What was recorded in March?",
                temporal_window=window, include_all_history=True,
            )

        evidence_ids = {item["id"] for item in context["sources"]["evidence"]["items"]}
        event_ids = {item["id"] for item in context["sources"]["events"]["items"]}
        assert evidence_ids == {"reported-in-window", "uploaded-in-window"}
        assert event_ids == {"recorded-in-window", "unknown-event-time-recorded-in-window"}
        assert context["sources"]["evidence"]["candidate_scan_complete"] is True
        assert context["sources"]["events"]["candidate_scan_complete"] is True
        historical = context["historical_understanding"]
        delayed = next(item for item in historical["evidence"] if item["record_id"] == "recorded-in-window")
        assert delayed["event_time"].startswith("2024-12-20")
        assert delayed["recorded_at"].startswith("2025-03-15")
        unknown = next(item for item in historical["evidence"] if item["record_id"] == "unknown-event-time-recorded-in-window")
        assert unknown["event_time"] is None
        assert unknown["event_time_precision"] == "unknown"
        assert unknown["recorded_at"].startswith("2025-03-16")
    finally:
        connection.close()
        engine.dispose()


def test_postgres_companion_temporal_query_scans_entire_window_before_returning_bounded_page():
    engine, connection, schema = _postgres_conversation_db()
    try:
        now = datetime(2026, 11, 15, 12, tzinfo=UTC)
        window = _temporal_window(
            "What happened in 2025?", now=now, timezone_name="UTC"
        )
        with Session(bind=connection) as db:
            person = Person(id="temporal-scan-person", name="Care recipient")
            db.add(person)
            db.flush()
            caregiver = Caregiver(
                id="temporal-scan-caregiver", name="Caregiver",
                relationship="family", person_id=person.id,
            )
            db.add(caregiver)
            db.flush()
            session = ConversationSession(
                id="temporal-scan-session", person_id=person.id,
                caregiver_id=caregiver.id, status="archived",
            )
            db.add(session)
            db.flush()
            db.add_all([
                ConversationMessage(
                    id=f"temporal-message-{index:02d}", session_id=session.id,
                    role="user", content=f"Care history entry {index}.",
                    evidence_ids_json="[]",
                    created_at=datetime(2025, 1, 1, tzinfo=UTC) + timedelta(days=index * 25),
                )
                for index in range(12)
            ])
            db.add(ConversationMessage(
                id="outside-temporal-window", session_id=session.id,
                role="user", content="This is outside the requested year.",
                evidence_ids_json="[]",
                created_at=datetime(2024, 12, 31, tzinfo=UTC),
            ))
            db.commit()
            result = _conversation_context(
                db, person_id=person.id, caregiver_id=caregiver.id,
                query="What happened in 2025?", limit=8, temporal_window=window,
            )
        assert result["candidate_count"] == 12
        assert result["candidate_scan_complete"] is True
        assert result["has_more"] is True
        assert len(result["items"]) == 8
        assert "outside-temporal-window" not in {item["id"] for item in result["items"]}
    finally:
        _close_postgres_conversation_db(engine, connection, schema)


def test_temporal_retrieval_uses_calendar_months_not_fixed_30_day_approximation():
    # March 31 minus one calendar month clamps to February 28 in 2026.
    window = _temporal_window(
        "What happened in the last 1 month?",
        now=datetime(2026, 3, 31, 12, tzinfo=UTC),
    )
    assert window is not None
    assert window["start"] == "2026-02-28T00:00:00+00:00"
    assert window["end"].startswith("2026-03-31T23:59:59")

    # Leap-year February retains its final valid day.
    leap_window = _temporal_window(
        "What happened in the last 1 month?",
        now=datetime(2024, 3, 31, 12, tzinfo=UTC),
    )
    assert leap_window is not None
    assert leap_window["start"] == "2024-02-29T00:00:00+00:00"

def test_query_retrieval_scans_beyond_250_candidates_and_keeps_old_exact_match():
    engine, connection, schema = _postgres_conversation_db()
    try:
        _load_source_schema.cache_clear()
        now = datetime.now(UTC)
        with Session(bind=connection) as db:
            db.execute(Person.__table__.insert(), {
                "id": "person-wide-history", "name": "Care recipient"
            })
            db.execute(Caregiver.__table__.insert(), {
                "id": "caregiver-wide-history", "name": "Caregiver",
                "relationship": "family", "person_id": "person-wide-history",
            })
            rows = [{
                "id": f"sleep-history-{index:03d}",
                "person_id": "person-wide-history",
                "event_type": "daily_observation",
                "status": "recorded",
                "occurred_at": now - timedelta(days=index),
                "title": "Sleep observation",
                "description": f"Caregiver recorded sleep observation number {index}.",
                "evidence_ids": [],
                "created_by_caregiver_id": "caregiver-wide-history",
            } for index in range(1, 301)]
            rows.append({
                "id": "old-exact-sleep-match",
                "person_id": "person-wide-history",
                "event_type": "daily_observation",
                "status": "recorded",
                "occurred_at": now - timedelta(days=500),
                "title": "Sleep severe worsening",
                "description": "Caregiver recorded severe worsening of sleep.",
                "evidence_ids": [],
                "created_by_caregiver_id": "caregiver-wide-history",
            })
            db.execute(CareEvent.__table__.insert(), rows)
            db.commit()
            context = build_unified_lcr_context(
                db, "person-wide-history", "caregiver-wide-history",
                query="sleep severe worsening", limit_per_source=20,
            )

        events = context["sources"]["events"]
        assert events["candidate_count"] == 301
        assert events["candidate_scan_complete"] is True
        assert events["has_more"] is True
        assert "old-exact-sleep-match" in {
            item["id"] for item in events["items"]
        }
    finally:
        _load_source_schema.cache_clear()
        _close_postgres_conversation_db(engine, connection, schema)


def test_one_failed_care_source_does_not_hide_successful_source_reads():
    from sqlalchemy.exc import SQLAlchemyError

    engine, connection = _sqlite_retrieval_db()
    try:
        with connection.begin():
            connection.execute(Person.__table__.insert(), {"id": "person-source-failure", "name": "Care recipient"})
            connection.execute(Caregiver.__table__.insert(), {
                "id": "caregiver-source-failure",
                "name": "Caregiver",
                "relationship": "family",
                "person_id": "person-source-failure",
            })
        with Session(bind=connection) as db:
            original_execute = db.execute

            def fail_only_events(statement, *args, **kwargs):
                source_names = {
                    getattr(source, "name", None)
                    for source in statement.get_final_froms()
                }
                if "care_events" in source_names:
                    raise SQLAlchemyError("simulated care-events source outage")
                return original_execute(statement, *args, **kwargs)

            from unittest.mock import patch
            with patch.object(db, "execute", side_effect=fail_only_events):
                context = build_lcr_context(
                    db,
                    "person-source-failure",
                    caregiver_id="caregiver-source-failure",
                    include_all_history=True,
                )

        assert context["sources"]["events"]["status"] == "failed"
        assert "events" in context["failed_sources"]
        assert "events" in context["failed_required_sources"]
        assert context["schema_status"] == "partial"
        assert context["history_coverage"] == "partial_source_history"
        assert context["retrieval_scan_complete"] is False
        successful_sources = [
            source for name, source in context["sources"].items()
            if name != "events" and source["status"] in {"available", "empty"}
        ]
        assert successful_sources, "a failed source must not erase successful source results"
    finally:
        connection.close()
        engine.dispose()




def test_postgres_lcr_retrieval_keeps_partial_document_pages_and_discloses_gaps():
    """Companion must see readable pages and explicit page gaps, not an empty document source."""
    from app.services.lcr_context import _load_source_schema

    engine, connection, schema = _postgres_conversation_db()
    try:
        with Session(bind=connection) as db:
            db.add(Person(id="partial-document-person", name="Care recipient"))
            db.flush()
            db.add(Caregiver(
                id="partial-document-caregiver",
                name="Caregiver",
                relationship="family",
                person_id="partial-document-person",
            ))
            db.flush()
            db.add_all([
                Evidence(
                    id="partial-document-evidence",
                    person_id="partial-document-person",
                    type="document",
                    source_text="Saved partial medication document.",
                    uploaded_by_caregiver_id="partial-document-caregiver",
                ),
                Evidence(
                    id="partial-interpretation-evidence",
                    person_id="partial-document-person",
                    type="document",
                    source_text="Saved interpreted medication document.",
                    uploaded_by_caregiver_id="partial-document-caregiver",
                ),
            ])
            db.flush()
            db.add(CaptureAnalysis(
                id="partial-document-analysis",
                person_id="partial-document-person",
                caregiver_id="partial-document-caregiver",
                source_evidence_id="partial-document-evidence",
                source_text=(
                    "[Page 1]\nMedication list: take the listed tablet with breakfast.\n"
                    "[Page 2 OCR]\n[No readable text detected on page 2]"
                ),
                extraction_status="partial",
                candidates={
                    "kind": "document_extraction_v1",
                    "page_count": 2,
                    "processed_page_numbers": [1, 2],
                    "unreadable_page_numbers": [2],
                    "unprocessed_page_numbers": [],
                    "retryable_page_numbers": [],
                    "retry_exhausted_page_numbers": [],
                    "extraction_method": "server_pdf_ocr",
                    "document_intelligence": {
                        "status": "partial",
                        "observations": [{"source_quote": "take the listed tablet with breakfast"}],
                    },
                },
                review_history=[],
            ))
            db.add(CaptureAnalysis(
                id="partial-interpretation-analysis",
                person_id="partial-document-person",
                caregiver_id="partial-document-caregiver",
                source_evidence_id="partial-interpretation-evidence",
                source_text=(
                    "[Page 1 OCR]\nMedication list: the original text was extracted successfully.\n"
                    "[Page 2 OCR]\nThe second page was also extracted successfully."
                ),
                extraction_status="available",
                candidates={
                    "kind": "document_extraction_v1",
                    "page_count": 2,
                    "processed_page_numbers": [1, 2],
                    "unreadable_page_numbers": [],
                    "unprocessed_page_numbers": [],
                    "extraction_method": "server_pdf_text",
                    "document_intelligence": {"status": "partial", "observations": []},
                },
                review_history=[],
            ))
            db.commit()
            _load_source_schema.cache_clear()
            context = build_lcr_context(
                db,
                "partial-document-person",
                caregiver_id="partial-document-caregiver",
                query="medication",
                can_view_documents=True,
            )
            uncertainty_context = build_lcr_context(
                db,
                "partial-document-person",
                caregiver_id="partial-document-caregiver",
                query="What is uncertain or unreadable in the documents?",
                can_view_documents=True,
            )
            passage_context = build_unified_lcr_context(
                db,
                "partial-document-person",
                "partial-document-caregiver",
                query="tablet breakfast",
                can_view_documents=True,
            )
        documents = context["sources"]["document_extractions"]
        assert documents["returned_count"] == 2
        item = next(value for value in documents["items"] if value["id"] == "partial-document-analysis")
        assert item["information_status"] == "document_source_integrity_unverified"
        assert item["extraction_metadata"]["binary_integrity_verified"] is False
        assert item["extraction_metadata"]["unreadable_page_numbers"] == [2]
        assert item["extraction_metadata"]["interpretation_status"] == "partial"
        assert item["extraction_metadata"]["unreviewed_candidate_count"] == 1
        assert "Unreadable pages: 2." in item["interpretation_limit"]
        interpretation_only = next(
            value for value in documents["items"] if value["id"] == "partial-interpretation-analysis"
        )
        assert interpretation_only["information_status"] == "document_source_integrity_unverified"
        assert interpretation_only["extraction_metadata"]["binary_integrity_verified"] is False
        assert interpretation_only["extraction_status"] == "available"
        prompt_context = format_lcr_context_for_prompt(context)
        assert "document_source_integrity_unverified" in prompt_context
        assert "unreadable_page_numbers" in prompt_context
        assert '"source_quote"' not in prompt_context, (
            "unreviewed model candidate objects must not be leaked into the LCR retrieval prompt"
        )
        uncertainty_documents = uncertainty_context["sources"]["document_extractions"]
        assert any(item["id"] == "partial-document-analysis" for item in uncertainty_documents["items"]), (
            "a question about uncertainty must retrieve a partially unreadable document even when its text does not contain the word"
        )
        passage_item = next(
            value for value in passage_context["sources"]["document_extractions"]["items"]
            if value["id"] == "partial-document-analysis"
        )
        retrieved_passages = passage_item["retrieved_source_passages"]
        assert retrieved_passages
        assert any(
            "take the listed tablet with breakfast" in passage["text"]
            and passage["source_character_start"] <= passage_item["source_text"].find("take the listed tablet with breakfast") < passage["source_character_end"]
            and passage["page_number"] == 1
            and passage["page_label"] == "[Page 1]"
            for passage in retrieved_passages
        ), "Companion retrieval must return the exact matching document passage with source offsets"
        passage_prompt = format_lcr_context_for_prompt(passage_context)
        assert '"page_number":1' in passage_prompt
        assert '"page_label":"[Page 1]"' in passage_prompt
    finally:
        _load_source_schema.cache_clear()
        _close_postgres_conversation_db(engine, connection, schema)



def test_postgres_appointment_retrieval_preserves_timezone_and_preparation_context():
    """Companion must retrieve the real appointment questions, documents and time basis."""
    from app.services.lcr_context import _load_source_schema

    engine, connection, schema = _postgres_conversation_db()
    try:
        scheduled_at = datetime(2026, 12, 2, 14, 30, tzinfo=UTC)
        with Session(bind=connection) as db:
            db.add(Person(id="appointment-context-person", name="Care recipient"))
            db.flush()
            db.add(Caregiver(
                id="appointment-context-caregiver",
                name="Family caregiver",
                relationship="family",
                person_id="appointment-context-person",
            ))
            db.flush()
            db.add(Appointment(
                id="appointment-context-record",
                person_id="appointment-context-person",
                title="Memory clinic follow-up",
                status="scheduled",
                scheduled_at=scheduled_at,
                scheduled_at_timezone="Africa/Lagos",
                location="Memory clinic",
                location_type="clinic",
                provider="Dr. Example",
                healthcare_org="Community Health Centre",
                preparation_notes="Ask about the recent sleep change and medication timing.",
                documents_to_bring=["Current medication list", "Recent sleep notes"],
                medication_questions=["Should the evening dose time change?"],
                travel_notes="Family caregiver will accompany the person.",
                time_provenance="caregiver_reported",
                location_provenance="caregiver_reported",
                evidence_ids=[],
                created_by_caregiver_id="appointment-context-caregiver",
            ))
            db.commit()
            _load_source_schema.cache_clear()
            context = build_lcr_context(
                db,
                "appointment-context-person",
                caregiver_id="appointment-context-caregiver",
                query="appointment medication",
            )
        appointments = context["sources"]["appointments"]
        assert appointments["returned_count"] == 1
        item = appointments["items"][0]
        assert item["scheduled_at_timezone"] == "Africa/Lagos"
        assert item["location"] == "Memory clinic"
        assert item["provider"] == "Dr. Example"
        assert item["healthcare_org"] == "Community Health Centre"
        assert item["preparation_notes"] == "Ask about the recent sleep change and medication timing."
        assert item["documents_to_bring"] == ["Current medication list", "Recent sleep notes"]
        assert item["medication_questions"] == ["Should the evening dose time change?"]
        assert item["travel_notes"] == "Family caregiver will accompany the person."
        prompt_context = format_lcr_context_for_prompt(context)
        assert "Africa/Lagos" in prompt_context
        assert "Current medication list" in prompt_context
        assert "Should the evening dose time change?" in prompt_context
    finally:
        _load_source_schema.cache_clear()
        _close_postgres_conversation_db(engine, connection, schema)



def test_postgres_appointment_workspace_notes_are_retrievable_without_becoming_lcr_facts():
    """Companion can retrieve visit outcomes while preserving their caregiver-recorded status."""
    from app.services.lcr_context import _load_source_schema

    engine, connection, schema = _postgres_conversation_db()
    try:
        with Session(bind=connection) as db:
            db.add(Person(id="appointment-workspace-person", name="Care recipient"))
            db.flush()
            db.add(Caregiver(
                id="appointment-workspace-caregiver",
                name="Family caregiver",
                relationship="family",
                person_id="appointment-workspace-person",
            ))
            db.flush()
            workspace_record = AppointmentWorkspaceRecord(
                id="appointment-workspace-record",
                person_id="appointment-workspace-person",
                appointment_id=None,
                created_by_caregiver_id="appointment-workspace-caregiver",
                updated_by_caregiver_id="appointment-workspace-caregiver",
                status="ready_for_review",
                version_number=3,
                last_revision_reason="Caregiver saved the visit outcome",
                payload={
                    "visitPurpose": "Memory clinic follow-up",
                    "clinician": "Dr. Example",
                    "clinicianFindings": "The clinician said the sleep pattern should be tracked for two weeks.",
                    "decisions": "Continue the current routine until the follow-up.",
                    "instructions": "Bring the sleep notes to the next visit.",
                    "medicationQuestions": "Ask whether the evening dose timing should change.",
                    "unanswered": "The family is still waiting for the blood test result.",
                    "followUps": [{
                        "action": "Call the clinic about the blood test result",
                        "owner": "Family caregiver",
                        "due": "2026-12-04",
                        "status": "Open",
                        "open_loop_id": "appointment-follow-up-loop",
                    }],
                    "epistemic_boundary": {
                        "caregiver_report": "caregiver_reported",
                        "clinician_findings": "caregiver_recorded_clinician_statement_not_independently_verified",
                        "ai_suggestions_written_as_clinical_facts": False,
                        "lcr_reconciliation": "not_performed",
                    },
                },
            )
            db.add(workspace_record)
            db.flush()
            db.add(CareStateRevision(
                id="appointment-workspace-later-care-change",
                person_id="appointment-workspace-person",
                target_type="care_event",
                target_id="later-care-event",
                revision_number=1,
                change_kind="updated",
                before_state="{}",
                after_state="{\"status\": \"changed\"}",
                evidence_ids=[],
                changed_by_caregiver_id="appointment-workspace-caregiver",
                changed_at=workspace_record.updated_at + timedelta(seconds=1),
            ))
            db.add(AppointmentWorkspaceRevision(
                id="appointment-workspace-revision-2",
                record_id="appointment-workspace-record",
                person_id="appointment-workspace-person",
                revision_number=2,
                payload={
                    "clinicianFindings": "The clinician previously asked the family to track sleep for one week.",
                    "decisions": "Review the sleep notes at the next visit.",
                    "epistemic_boundary": {
                        "clinician_findings": "caregiver_recorded_clinician_statement_not_independently_verified",
                    },
                },
                change_reason="Updated the tracking period after the visit",
                changed_by_caregiver_id="appointment-workspace-caregiver",
            ))
            db.commit()
            _load_source_schema.cache_clear()
            context = build_lcr_context(
                db,
                "appointment-workspace-person",
                caregiver_id="appointment-workspace-caregiver",
                query="What did the clinician say about sleep and what remains unanswered?",
            )
        workspaces = context["sources"]["appointment_workspaces"]
        assert workspaces["returned_count"] == 1
        item = workspaces["items"][0]
        assert item["information_status"] == "appointment_workspace_stale"
        assert item["source_freshness"]["status"] == "stale"
        assert item["status"] == "ready_for_review"
        assert item["version_number"] == 3
        assert item["payload"]["clinicianFindings"].startswith("The clinician said")
        assert item["payload"]["unanswered"].startswith("The family is still waiting")
        assert item["payload"]["epistemic_boundary"]["clinician_findings"] == (
            "caregiver_recorded_clinician_statement_not_independently_verified"
        )
        assert item["payload"]["followUps"][0]["open_loop_id"] == "appointment-follow-up-loop"
        revisions = context["sources"]["appointment_workspace_revisions"]
        assert revisions["returned_count"] == 1
        prior = revisions["items"][0]
        assert prior["revision_number"] == 2
        assert prior["information_status"] == "appointment_workspace_revision_history"
        assert "one week" in prior["payload"]["clinicianFindings"]
        prompt_context = format_lcr_context_for_prompt(context)
        assert "appointment_workspace_caregiver_notes" in prompt_context
        assert "appointment_workspace_revision_history" in prompt_context
        assert "not independently verified" in prompt_context
        assert "lcr_reconciliation" in prompt_context
        from app.api.collaboration import _context_record_refs
        typed_refs = _context_record_refs([
            json.dumps({"source_type": "appointment_workspaces", "source_id": item["id"], "record": item}),
            json.dumps({"source_type": "appointment_workspace_revisions", "source_id": prior["id"], "record": prior}),
        ])
        assert {"record_type": "appointment_workspace", "record_id": "appointment-workspace-record"} in typed_refs
        assert {"record_type": "appointment_workspace_revision", "record_id": "appointment-workspace-revision-2"} in typed_refs
    finally:
        _load_source_schema.cache_clear()
        _close_postgres_conversation_db(engine, connection, schema)


def test_explicit_multi_year_day_week_and_month_windows_are_not_truncated():
    now = datetime(2026, 11, 15, 12, tzinfo=UTC)

    days = _temporal_window("What changed in the last 800 days?", now=now)
    weeks = _temporal_window("What changed in the past 104 weeks?", now=now)
    months = _temporal_window("What changed in the last 24 months?", now=now)

    assert days is not None and days["start"] == "2024-09-07T00:00:00+00:00"
    assert weeks is not None and weeks["start"] == "2024-11-18T00:00:00+00:00"
    assert months is not None and months["start"] == "2024-11-15T00:00:00+00:00"
    assert days["basis"] == weeks["basis"] == months["basis"] == "explicit_user_temporal_expression"


def test_explicit_temporal_windows_reject_ranges_beyond_supported_bounds():
    now = datetime(2026, 11, 15, 12, tzinfo=UTC)

    with pytest.raises(ValueError, match="between one day and twenty years"):
        _temporal_window("Show the last 7301 days", now=now)
    with pytest.raises(ValueError, match="between one week and twenty years"):
        _temporal_window("Show the last 1041 weeks", now=now)
    with pytest.raises(ValueError, match="between one month and twenty years"):
        _temporal_window("Show the last 241 months", now=now)


def test_written_day_week_and_month_ranges_are_resolved_as_calendar_windows():
    now = datetime(2026, 11, 15, 12, tzinfo=UTC)

    ten_days = _temporal_window("What changed in the past ten days?", now=now)
    four_weeks = _temporal_window("What changed in the last four weeks?", now=now)
    two_months = _temporal_window("What changed in the past two months?", now=now)

    assert ten_days is not None and ten_days["start"] == "2026-11-06T00:00:00+00:00"
    assert four_weeks is not None and four_weeks["start"] == "2026-10-19T00:00:00+00:00"
    assert two_months is not None and two_months["start"] == "2026-09-15T00:00:00+00:00"


def test_oversized_numeric_ranges_fail_closed_instead_of_falling_back_to_recent_history():
    now = datetime(2026, 11, 15, 12, tzinfo=UTC)

    with pytest.raises(ValueError, match="between one and twenty years"):
        _temporal_window("Show the last 1000 years", now=now)
    with pytest.raises(ValueError, match="between one day and twenty years"):
        _temporal_window("Show the last 10000 days", now=now)
    with pytest.raises(ValueError, match="between one week and twenty years"):
        _temporal_window("Show the last 10000 weeks", now=now)
    with pytest.raises(ValueError, match="between one month and twenty years"):
        _temporal_window("Show the last 1000 months", now=now)


def test_retrieval_score_prefers_relevant_narrative_and_full_concept_coverage():
    query = "sleep medication"
    direct = ["sleep", "medication"]
    expanded = ["sleep", "medication", "rest", "medicine"]
    relevant = {
        "id": "relevant",
        "title": "Sleep medication change",
        "description": "Caregiver reported a new medicine affected overnight sleep.",
    }
    incidental = {
        "id": "incidental",
        "title": "Daily check-in",
        "description": "Sleep was mentioned briefly; unrelated appointment details follow.",
    }
    assert _retrieval_score(relevant, query, direct, expanded) > _retrieval_score(
        incidental, query, direct, expanded
    )


def test_retrieval_score_does_not_count_identifiers_or_nested_candidate_payloads():
    query = "sleep medication"
    direct = ["sleep", "medication"]
    expanded = direct[:]
    identifier_only = {
        "id": "sleep-medication-record",
        "candidates": [{"description": "sleep medication changed"}],
    }
    assert _retrieval_score(identifier_only, query, direct, expanded) == 0


def test_curated_sleep_paraphrase_expansion_retrieves_awake_wording():
    direct = ["sleep"]
    expanded = _expanded_search_terms(direct)
    paraphrased_record = {
        "title": "Overnight observation",
        "description": "Caregiver reports the person was awake several times overnight.",
    }
    unrelated_record = {
        "title": "Appointment update",
        "description": "Caregiver recorded a visit with the primary care office.",
    }
    assert "awake" in expanded
    assert _retrieval_score(paraphrased_record, "sleep", direct, expanded) > _retrieval_score(
        unrelated_record, "sleep", direct, expanded
    )


def test_retrieval_score_indexes_nested_descriptive_context_but_not_nested_ids():
    direct = ["overnight", "awake"]
    expanded = ["overnight", "awake", "sleep"]
    contextual = {
        "id": "record-1",
        "context": {
            "caregiver_observation": "Mum was awake repeatedly overnight.",
            "source_event_id": "awake-overnight",
        },
    }
    identifier_only = {
        "id": "awake-overnight",
        "context": {"source_event_id": "awake-overnight"},
    }
    assert _retrieval_score(contextual, "overnight awake", direct, expanded) > 0
    assert _retrieval_score(identifier_only, "overnight awake", direct, expanded) == 0

def test_postgres_query_coverage_is_incomplete_when_a_present_source_is_unsearchable(monkeypatch):
    """A searchable source must not make an incomplete cross-source scan look complete."""
    from app.services.lcr_context import _load_source_schema

    engine, connection, schema = _postgres_conversation_db()
    try:
        connection.exec_driver_sql("""
            CREATE TABLE retrieval_test_events (
                id VARCHAR PRIMARY KEY,
                person_id VARCHAR NOT NULL,
                title VARCHAR,
                created_at TIMESTAMPTZ
            )
        """)
        connection.exec_driver_sql("""
            CREATE TABLE retrieval_test_evidence (
                id VARCHAR PRIMARY KEY,
                person_id VARCHAR NOT NULL,
                created_at TIMESTAMPTZ
            )
        """)
        connection.exec_driver_sql(
            "INSERT INTO retrieval_test_events (id, person_id, title, created_at) "
            "VALUES ('matching-event', 'coverage-person', 'Sleep observation', now())"
        )
        monkeypatch.setattr(
            "app.services.lcr_context.SOURCE_SPECS",
            {
                "events": {
                    "table": "retrieval_test_events",
                    "required": True,
                    "fields": ["id", "person_id", "title", "created_at"],
                    "order": ["created_at"],
                },
                "evidence": {
                    "table": "retrieval_test_evidence",
                    "required": True,
                    "fields": ["id", "person_id", "created_at"],
                    "order": ["created_at"],
                },
                # Event currentness checks must be able to reflect the
                # correction source even when events use a synthetic table.
                "corrections": {
                    "table": "corrections",
                    "required": False,
                    "fields": [
                        "id", "person_id", "target_type", "target_id",
                        "original_text", "corrected_text", "reason",
                        "caregiver_id", "created_at", "processing_status", "processed_at",
                    ],
                    "order": ["created_at"],
                },
            },
        )
        _load_source_schema.cache_clear()
        with Session(bind=connection) as db:
            context = build_lcr_context(
                db, "coverage-person", query="sleep", limit_per_source=10,
            )

        assert context["sources"]["events"]["status"] == "available"
        assert [item["id"] for item in context["sources"]["events"]["items"]] == ["matching-event"]
        assert context["sources"]["evidence"]["status"] == "unsearchable"
        assert context["unsearchable_sources"] == ["evidence"]
        assert context["unsearchable_required_sources"] == ["evidence"]
        assert context["history_coverage"] == "partial_search_coverage"
        assert context["retrieval_scan_complete"] is False
        assert context["retrieval_projection_complete"] is False
        prompt_context = format_lcr_context_for_prompt(context)
        assert "partial_search_coverage" in prompt_context
        assert '"retrieval_scan_complete":false' in prompt_context
        assert "This source is present, but its available fields cannot be searched" in prompt_context
    finally:
        _load_source_schema.cache_clear()
        _close_postgres_conversation_db(engine, connection, schema)

def test_medication_lexical_expansion_retrieves_common_caregiver_paraphrases():
    cases = [
        ("meds", "The caregiver recorded the evening medication dose."),
        ("prescription", "The family reviewed the evening medication schedule."),
        ("prescribed", "The note says the person takes the evening medicine."),
        ("dose", "The caregiver noted the evening medication schedule."),
        ("tablet", "The caregiver recorded the medication schedule."),
    ]
    unrelated = {
        "title": "Clinic transport",
        "description": "The caregiver recorded the trip to the clinic.",
    }

    for query_term, matching_record in cases:
        direct = [query_term]
        expanded = _expanded_search_terms(direct)
        assert "medication" in expanded or "medicine" in expanded
        assert _retrieval_score(
            {"title": "Care update", "description": matching_record},
            query_term,
            direct,
            expanded,
        ) > _retrieval_score(unrelated, query_term, direct, expanded)

def test_curated_breathing_paraphrase_retrieves_differently_worded_symptom_report():
    direct = ["shortness", "breath"]
    expanded = _expanded_search_terms(direct)
    matching = {
        "title": "Overnight observation",
        "description": "Caregiver noticed difficulty breathing during the night.",
    }
    unrelated = {
        "title": "Clinic visit",
        "description": "Caregiver recorded a routine appointment.",
    }

    assert "breathing" in expanded
    assert _retrieval_score(matching, "shortness of breath", direct, expanded) > _retrieval_score(
        unrelated, "shortness of breath", direct, expanded
    )

def test_postgres_source_query_failure_is_distinct_from_an_empty_source(monkeypatch):
    from sqlalchemy import event

    from app.services.lcr_context import _load_source_schema

    engine, connection, schema = _postgres_conversation_db()
    dropped = {"value": False}

    connection.exec_driver_sql("""
        CREATE TABLE retrieval_failure_events (
            id VARCHAR PRIMARY KEY,
            person_id VARCHAR NOT NULL,
            title VARCHAR,
            created_at TIMESTAMPTZ
        )
    """)
    connection.exec_driver_sql("""
        CREATE TABLE retrieval_empty_evidence (
            id VARCHAR PRIMARY KEY,
            person_id VARCHAR NOT NULL,
            source_text TEXT,
            created_at TIMESTAMPTZ
        )
    """)
    connection.commit()

    def drop_events_table_before_query(conn, cursor, statement, parameters, context, executemany):
        if not dropped["value"] and "FROM retrieval_failure_events" in statement:
            dropped["value"] = True
            with engine.connect() as ddl_connection:
                ddl_connection.exec_driver_sql(f'SET search_path TO "{schema}"')
                ddl_connection.exec_driver_sql("DROP TABLE retrieval_failure_events")
                ddl_connection.commit()

    event.listen(engine, "before_cursor_execute", drop_events_table_before_query)
    monkeypatch.setattr(
        "app.services.lcr_context.SOURCE_SPECS",
        {
            "events": {
                "table": "retrieval_failure_events",
                "required": True,
                "fields": ["id", "person_id", "title", "created_at"],
                "order": ["created_at"],
            },
            "evidence": {
                "table": "retrieval_empty_evidence",
                "required": True,
                "fields": ["id", "person_id", "source_text", "created_at"],
                "order": ["created_at"],
            },
        },
    )
    _load_source_schema.cache_clear()
    try:
        with Session(bind=connection) as db:
            context = build_lcr_context(
                db, "failure-versus-empty-person", query="sleep", limit_per_source=10,
            )

        assert dropped["value"] is True
        assert context["sources"]["events"]["status"] == "failed"
        assert context["sources"]["evidence"]["status"] == "empty"
        assert context["failed_sources"] == ["events"]
        assert context["history_coverage"] == "partial_source_history"
        assert context["retrieval_scan_complete"] is False
        assert context["retrieval_projection_complete"] is False
    finally:
        event.remove(engine, "before_cursor_execute", drop_events_table_before_query)
        _load_source_schema.cache_clear()
        _close_postgres_conversation_db(engine, connection, schema)



def test_document_extraction_temporal_search_uses_linked_source_date():
    """A historical document is dated by its source evidence, not its later OCR job."""
    engine, connection, schema = _postgres_conversation_db()
    try:
        _load_source_schema.cache_clear()
        with Session(bind=connection) as db:
            person = Person(id="document-date-person", name="Care recipient")
            db.add(person)
            db.flush()
            caregiver = Caregiver(
                id="document-date-caregiver", name="Caregiver",
                relationship="family", person_id=person.id,
            )
            db.add(caregiver)
            db.flush()
            historical_event_at = datetime(2025, 3, 4, 9, 30, tzinfo=UTC)
            uploaded_at = datetime(2026, 11, 20, 12, 0, tzinfo=UTC)
            historical_document_text = "Discharge summary from March 4, 2025."
            historical_document_bytes = b"Original discharge summary upload"
            historical_document_sha256 = hashlib.sha256(historical_document_bytes).hexdigest()
            evidence = Evidence(
                id="historical-document-evidence", person_id=person.id,
                type="document", source_text=historical_document_text,
                uploaded_by_caregiver_id=caregiver.id,
                occurred_at=historical_event_at,
                uploaded_at=uploaded_at,
                time_provenance="document_date",
            )
            db.add(evidence)
            db.flush()
            db.add(EvidenceUpload(
                evidence_id=evidence.id,
                filename="discharge-summary.txt",
                mime_type="text/plain",
                content=historical_document_bytes,
                size_bytes=len(historical_document_bytes),
                sha256=historical_document_sha256,
            ))
            extraction = CaptureAnalysis(
                id="historical-document-extraction", person_id=person.id,
                caregiver_id=caregiver.id, source_evidence_id=evidence.id,
                source_text=historical_document_text,
                extraction_status="available",
                candidates={
                    "kind": "document_extraction_v1",
                    "filename": "discharge-summary.txt",
                    "mime_type": "text/plain",
                    "binary_sha256": historical_document_sha256,
                    "source_text_sha256": hashlib.sha256(historical_document_text.strip().encode("utf-8")).hexdigest(),
                },
                created_at=uploaded_at,
            )
            db.add(extraction)
            person_id = person.id
            caregiver_id = caregiver.id
            extraction_id = extraction.id
            db.commit()

            historical = build_lcr_context(
                db, person_id, caregiver_id=caregiver_id,
                query="What happened on March 4?",
                temporal_window={
                    "start": "2025-03-04T00:00:00+00:00",
                    "end": "2025-03-04T23:59:59.999999+00:00",
                    "timezone": "UTC",
                    "basis": "explicit_user_temporal_expression",
                },
                limit_per_source=20,
            )

        documents = historical["sources"]["document_extractions"]
        assert [row["id"] for row in documents["items"]] == [extraction_id]
        assert documents["candidate_scan_complete"] is True
        assert documents["status"] == "available"
    finally:
        _load_source_schema.cache_clear()
        _close_postgres_conversation_db(engine, connection, schema)


def test_corrected_care_event_remains_historical_and_links_original_wording():
    engine, connection, schema = _postgres_conversation_db()
    try:
        _load_source_schema.cache_clear()
        with Session(bind=connection) as db:
            person = Person(id="event-correction-person", name="Care recipient")
            db.add(person)
            db.flush()
            caregiver = Caregiver(
                id="event-correction-caregiver", name="Caregiver",
                relationship="family", person_id=person.id,
            )
            db.add(caregiver)
            db.flush()
            event = CareEvent(
                id="event-corrected-history", person_id=person.id,
                event_type="daily_observation", status="recorded",
                occurred_at=datetime(2025, 3, 4, 9, 0, tzinfo=UTC),
                title="Medication was given",
                description="Caregiver originally reported that the medication was given.",
                created_by_caregiver_id=caregiver.id,
            )
            correction = Correction(
                id="event-correction-record", person_id=person.id,
                target_type="care_event", target_id=event.id,
                original_text="Medication was given.",
                corrected_text="Caregiver did not witness the medication being given.",
                reason="The earlier report was based on an assumption.",
                caregiver_id=caregiver.id,
                processing_status="completed",
                processing_attempts=1,
                processed_at=datetime.now(UTC),
            )
            db.add_all([event, correction])
            db.flush()
            db.add(CareRecordRelationship(
                person_id=person.id,
                source_type="correction", source_id=correction.id,
                relationship_type="corrects",
                target_type="care_event", target_id=event.id,
                provenance="Caregiver correction; original event retained unchanged.",
                created_by_caregiver_id=caregiver.id,
            ))
            pending_event = CareEvent(
                id="event-with-pending-correction", person_id=person.id,
                event_type="daily_observation", status="recorded",
                occurred_at=datetime(2025, 3, 5, 9, 0, tzinfo=UTC),
                title="A second medication report",
                description="The caregiver reported that the medication was given.",
                created_by_caregiver_id=caregiver.id,
            )
            pending_correction = Correction(
                id="event-correction-pending", person_id=person.id,
                target_type="care_event", target_id=pending_event.id,
                original_text="Medication was given.",
                corrected_text="The caregiver did not witness it.",
                reason="The earlier report is being corrected.",
                caregiver_id=caregiver.id,
                processing_status="pending",
                processing_attempts=0,
            )
            db.add_all([pending_event, pending_correction])
            db.commit()

            context = build_lcr_context(
                db, person.id, caregiver_id=caregiver.id,
                include_all_history=True, limit_per_source=20,
            )

        projected = next(
            row for row in context["sources"]["events"]["items"]
            if row["id"] == "event-corrected-history"
        )
        assert projected["information_status"] == "historical_event"
        assert projected["superseded_by_corrections"][0]["id"] == "event-correction-record"
        assert projected["superseded_by_corrections"][0]["original_text"] == "Medication was given."
        assert projected["superseded_by_corrections"][0]["corrected_text"] == (
            "Caregiver did not witness the medication being given."
        )
        prompt = format_lcr_context_for_prompt(context)
        assert "historical_event" in prompt
        assert "Caregiver did not witness the medication being given." in prompt
        pending_projected = next(
            row for row in context["sources"]["events"]["items"]
            if row["id"] == "event-with-pending-correction"
        )
        assert pending_projected["information_status"] == "event_correction_pending"
        assert pending_projected["pending_corrections"][0]["id"] == "event-correction-pending"
    finally:
        _load_source_schema.cache_clear()
        _close_postgres_conversation_db(engine, connection, schema)


def test_companion_discloses_incomplete_lcr_retrieval_without_claiming_empty_history():
    complete = {
        "retrieval_scan_complete": True,
        "missing_required_sources": [],
        "page_limit_reached": False,
        "sources": {"events": {"status": "available"}},
    }
    assert _lcr_retrieval_incomplete_notice(complete) is None

    incomplete = {
        "retrieval_scan_complete": False,
        "missing_required_sources": [],
        "page_limit_reached": False,
        "sources": {"events": {"status": "partial"}},
    }
    notice = _lcr_retrieval_incomplete_notice(incomplete)
    assert notice is not None
    assert "Missing details should not be treated as proof" in notice
    assert "complete history" in notice

    truncated_notice = _lcr_retrieval_incomplete_notice(
        complete, prompt_context_truncated=True
    )
    assert truncated_notice is not None


def test_postgres_document_recorded_date_is_distinct_from_assertion_recorded_at(create_cuaf_authorized_assertion):
    engine, connection, schema = _postgres_conversation_db()
    try:
        _load_source_schema.cache_clear()
        now = datetime(2026, 11, 24, 12, 0, tzinfo=UTC)
        with Session(bind=connection) as db:
            person = Person(id="document-date-person", name="Care recipient")
            db.add(person)
            db.flush()
            caregiver = Caregiver(
                id="document-date-caregiver", name="Caregiver",
                relationship="family", person_id=person.id,
            )
            db.add(caregiver)
            db.flush()
            create_cuaf_authorized_assertion(
                db,
                person_id=person.id,
                caregiver_id=caregiver.id,
                assertion_id="assertion-document-date-in-window",
                field="mobility",
                assertion_kind="document_reviewed_observation",
                asserted_value="The report described reduced mobility.",
                source_label="Caregiver-reviewed historical document",
                source_text="Recorded on 2024-04-12: reduced mobility.",
                source_context={"document_candidate": {"recorded_date": "2024-04-12"}},
                assertion_status="accepted",
                recorded_at=now,
                prevalidated_scope=True,
            )
            create_cuaf_authorized_assertion(
                db,
                person_id=person.id,
                caregiver_id=caregiver.id,
                assertion_id="assertion-document-date-outside-window",
                field="mobility",
                assertion_kind="document_reviewed_observation",
                asserted_value="A different report described reduced mobility.",
                source_label="Caregiver-reviewed later document",
                source_text="Recorded on 2025-04-12: reduced mobility.",
                source_context={"document_candidate": {"recorded_date": "2025-04-12"}},
                assertion_status="accepted",
                recorded_at=now,
                prevalidated_scope=True,
            )
            db.commit()
            context = build_lcr_context(
                db,
                person.id,
                caregiver_id=caregiver.id,
                temporal_window={
                    "start": "2024-04-01T00:00:00+00:00",
                    "end": "2024-04-30T23:59:59+00:00",
                    "basis": "explicit_user_temporal_expression",
                },
                limit_per_source=20,
            )
        assertion_ids = {
            item["id"] for item in context["sources"]["assertions"]["items"]
        }
        assert "assertion-document-date-in-window" in assertion_ids
        assert "assertion-document-date-outside-window" not in assertion_ids
    finally:
        _load_source_schema.cache_clear()
        _close_postgres_conversation_db(engine, connection, schema)


def test_postgres_correction_processing_timestamp_is_searched_separately_from_creation():
    engine, connection, schema = _postgres_conversation_db()
    try:
        _load_source_schema.cache_clear()
        created_at = datetime(2024, 2, 1, 9, 0, tzinfo=UTC)
        processed_at = datetime(2026, 11, 24, 9, 0, tzinfo=UTC)
        with Session(bind=connection) as db:
            person = Person(id="correction-clock-person", name="Care recipient")
            db.add(person)
            db.flush()
            caregiver = Caregiver(
                id="correction-clock-caregiver", name="Caregiver",
                relationship="family", person_id=person.id,
            )
            db.add(caregiver)
            db.flush()
            db.add(Correction(
                id="correction-clock-record",
                person_id=person.id,
                target_type="care_event",
                target_id="historical-event-id",
                original_text="The earlier report said the medicine was given.",
                corrected_text="The caregiver did not witness it being given.",
                reason="The original statement was corrected after review.",
                caregiver_id=caregiver.id,
                processing_status="completed",
                processing_attempts=1,
                created_at=created_at,
                processed_at=processed_at,
            ))
            db.commit()
            context = build_lcr_context(
                db,
                person.id,
                caregiver_id=caregiver.id,
                query="What correction was processed on November 24?",
                only_sources={"corrections"},
                temporal_window={
                    "start": "2026-11-24T00:00:00+00:00",
                    "end": "2026-11-24T23:59:59+00:00",
                    "basis": "explicit_user_temporal_expression",
                },
                limit_per_source=20,
            )
        corrections = context["sources"]["corrections"]["items"]
        assert [item["id"] for item in corrections] == ["correction-clock-record"]
        assert corrections[0]["created_at"].startswith("2024-02-01")
        assert corrections[0]["processed_at"].startswith("2026-11-24")
    finally:
        _load_source_schema.cache_clear()
        _close_postgres_conversation_db(engine, connection, schema)


def test_relative_care_history_requires_an_explicit_caregiver_timezone():
    engine, connection = _sqlite_retrieval_db()
    try:
        with connection.begin():
            connection.execute(Person.__table__.insert(), {"id": "person-no-zone", "name": "Care recipient"})
            connection.execute(Caregiver.__table__.insert(), {
                "id": "caregiver-no-zone", "name": "Caregiver",
                "relationship": "family", "person_id": "person-no-zone",
                "timezone": "UTC", "timezone_configured": False,
            })
        with Session(bind=connection) as db:
            with pytest.raises(ValueError, match="Set your time zone in Settings"):
                build_unified_lcr_context(
                    db, "person-no-zone", "caregiver-no-zone", query="What happened yesterday?"
                )
            context = build_unified_lcr_context(
                db, "person-no-zone", "caregiver-no-zone", query="Tell me about sleep"
            )
            assert context["retrieval_contract"]["caregiver_timezone_status"] == "not_configured"
            assert context["retrieval_contract"]["temporal_window"] is None
    finally:
        connection.close()
        engine.dispose()


def test_postgres_temporal_filter_prefers_event_time_over_later_recording_time():
    """A delayed report belongs to its event date, not its later entry date."""
    from sqlalchemy import MetaData, select

    engine, connection, schema = _postgres_conversation_db()
    try:
        metadata = MetaData()
        rows = Table(
            "temporal_precedence_rows",
            metadata,
            Column("id", String, primary_key=True),
            Column("occurred_at", DateTime(timezone=True)),
            Column("recorded_at", DateTime(timezone=True)),
        )
        rows.create(connection)
        connection.commit()
        yesterday = datetime(2026, 11, 26, 10, 0, tzinfo=UTC)
        today = datetime(2026, 11, 27, 10, 0, tzinfo=UTC)
        with connection.begin():
            connection.execute(rows.insert(), [
                {"id": "delayed-report", "occurred_at": yesterday, "recorded_at": today},
                {"id": "today-event", "occurred_at": today, "recorded_at": today},
                {"id": "undated-event", "occurred_at": None, "recorded_at": today},
            ])
        with Session(bind=connection) as db:
            yesterday_ids = db.execute(
                select(rows.c.id).where(_temporal_window_predicate(
                    [rows.c.occurred_at, rows.c.recorded_at],
                    datetime(2026, 11, 26, 0, 0, tzinfo=UTC),
                    datetime(2026, 11, 26, 23, 59, 59, tzinfo=UTC),
                ))
            ).scalars().all()
            today_ids = db.execute(
                select(rows.c.id).where(_temporal_window_predicate(
                    [rows.c.occurred_at, rows.c.recorded_at],
                    datetime(2026, 11, 27, 0, 0, tzinfo=UTC),
                    datetime(2026, 11, 27, 23, 59, 59, tzinfo=UTC),
                ))
            ).scalars().all()
        assert yesterday_ids == ["delayed-report"]
        assert today_ids == ["today-event"]
    finally:
        _load_source_schema.cache_clear()
        _close_postgres_conversation_db(engine, connection, schema)


def test_care_entity_resolution_returns_ambiguous_for_multiple_recipient_scoped_medications():
    result = resolve_care_entity_reference(
        "What medication is she taking?",
        {"assertions": {"items": [
            {
                "id": "assertion-med-a", "subject_type": "medication",
                "subject_id": "med-a", "field": "medication_name",
                "asserted_value": "Medication: donepezil 5 mg",
                "assertion_status": "accepted",
            },
            {
                "id": "assertion-med-b", "subject_type": "medication",
                "subject_id": "med-b", "field": "medication_name",
                "asserted_value": "Medication: memantine 10 mg",
                "assertion_status": "accepted",
            },
        ]}},
    )
    assert result["status"] == "ambiguous"
    assert result["domain"] == "medication"
    assert result["recipient_reference"] == "authenticated_recipient"
    assert result["candidate_count"] == 2
    assert {candidate["source_id"] for candidate in result["candidates"]} == {
        "assertion-med-a", "assertion-med-b",
    }


def test_care_entity_resolution_does_not_invent_a_missing_medication():
    result = resolve_care_entity_reference(
        "What medication is her doctor giving?",
        {"assertions": {"items": []}, "facts": {"items": []}},
    )
    assert result["status"] == "no_match"
    assert result["candidate_count"] == 0
    assert result["candidates"] == []


def test_care_entity_resolution_uses_only_the_requested_entity_domain():
    result = resolve_care_entity_reference(
        "When is her next appointment?",
        {
            "appointments": {"items": [
                {"id": "appointment-a", "title": "Neurology follow-up", "status": "scheduled"},
                {"id": "appointment-b", "title": "Primary care review", "status": "scheduled"},
            ]},
            "events": {"items": [
                {"id": "event-a", "event_type": "fall", "title": "Fall reported"},
            ]},
        },
    )
    assert result["status"] == "ambiguous"
    assert result["domain"] == "appointment"
    assert {candidate["source_id"] for candidate in result["candidates"]} == {
        "appointment-a", "appointment-b",
    }


def test_care_entity_resolution_leaves_unrelated_questions_unresolved():
    result = resolve_care_entity_reference(
        "Can you explain what changed?",
        {"events": {"items": [{"id": "event-a", "title": "Fall"}]}},
    )
    assert result["status"] == "not_requested"
    assert result["candidates"] == []


def test_postgres_entity_resolution_never_reads_another_recipients_medication(create_cuaf_authorized_assertion):
    engine, connection, schema = _postgres_conversation_db()
    try:
        _load_source_schema.cache_clear()
        with Session(bind=connection) as db:
            person_a = Person(id="entity-scope-person-a", name="Care recipient A")
            person_b = Person(id="entity-scope-person-b", name="Care recipient B")
            db.add_all([person_a, person_b])
            db.flush()
            caregiver_a = Caregiver(
                id="entity-scope-caregiver-a", name="Caregiver A",
                relationship="family", person_id=person_a.id,
            )
            caregiver_b = Caregiver(
                id="entity-scope-caregiver-b", name="Caregiver B",
                relationship="family", person_id=person_b.id,
            )
            db.add_all([caregiver_a, caregiver_b])
            db.flush()
            create_cuaf_authorized_assertion(
                db,
                person_id=person_a.id,
                caregiver_id=caregiver_a.id,
                assertion_id="entity-scope-medication-a",
                subject_type="medication",
                subject_id="medication-a",
                field="medication_name",
                asserted_value="Medication: donepezil 5 mg",
                source_label="Caregiver report",
                source_text="Donepezil 5 mg",
                evidence_ids=[],
                assertion_status="accepted",
                prevalidated_scope=True,
            )
            create_cuaf_authorized_assertion(
                db,
                person_id=person_b.id,
                caregiver_id=caregiver_b.id,
                assertion_id="entity-scope-medication-b",
                subject_type="medication",
                subject_id="medication-b",
                field="medication_name",
                asserted_value="Medication: memantine 10 mg",
                source_label="Caregiver report",
                source_text="Memantine 10 mg",
                evidence_ids=[],
                assertion_status="accepted",
                prevalidated_scope=True,
            )
            db.info["scal_person_id"] = person_a.id
            db.info["scal_caregiver_id"] = caregiver_a.id
            from sqlalchemy import text
            db.execute(
                text(
                    "SELECT set_config('app.current_person_id', :person_id, true), "
                    "set_config('app.current_caregiver_id', :caregiver_id, true)"
                ),
                {"person_id": person_a.id, "caregiver_id": caregiver_a.id},
            )
            db.commit()
            context = build_unified_lcr_context(
                db, person_a.id, caregiver_a.id,
                query="What medication is she taking?",
                only_sources={"assertions"},
                limit_per_source=20,
            )
        resolution = context["entity_resolution"]
        assert resolution["status"] == "resolved"
        assert resolution["candidate_count"] == 1
        assert [item["source_id"] for item in resolution["candidates"]] == [
            "entity-scope-medication-a",
        ]
        assert "memantine" not in json.dumps(resolution).casefold()
    finally:
        _load_source_schema.cache_clear()
        _close_postgres_conversation_db(engine, connection, schema)


def test_postgres_lcr_event_window_uses_occurrence_time_before_recording_time():
    engine, connection, schema = _postgres_conversation_db()
    try:
        _load_source_schema.cache_clear()
        yesterday = datetime(2026, 11, 26, 10, 0, tzinfo=UTC)
        today = datetime(2026, 11, 27, 10, 0, tzinfo=UTC)
        with Session(bind=connection) as db:
            person = Person(id="temporal-lcr-person", name="Care recipient")
            db.add(person)
            db.flush()
            caregiver = Caregiver(
                id="temporal-lcr-caregiver", name="Caregiver",
                relationship="family", person_id=person.id,
            )
            db.add(caregiver)
            db.flush()
            db.add_all([
                CareEvent(
                    id="temporal-lcr-delayed", person_id=person.id,
                    event_type="fall", status="recorded",
                    occurred_at=yesterday, recorded_at=today,
                    title="Fall reported late", description="A fall occurred yesterday.",
                    evidence_ids=[], created_by_caregiver_id=caregiver.id,
                ),
                CareEvent(
                    id="temporal-lcr-today", person_id=person.id,
                    event_type="fall", status="recorded",
                    occurred_at=today, recorded_at=today,
                    title="Fall today", description="A fall occurred today.",
                    evidence_ids=[], created_by_caregiver_id=caregiver.id,
                ),
            ])
            db.commit()
            yesterday_context = build_lcr_context(
                db, person.id, caregiver_id=caregiver.id, query="fall",
                temporal_query="What happened yesterday?",
                temporal_window={
                    "start": "2026-11-26T00:00:00+00:00",
                    "end": "2026-11-26T23:59:59+00:00",
                    "basis": "explicit_user_temporal_expression",
                },
                only_sources={"events"}, limit_per_source=20,
            )
            today_context = build_lcr_context(
                db, person.id, caregiver_id=caregiver.id, query="fall",
                temporal_query="What happened today?",
                temporal_window={
                    "start": "2026-11-27T00:00:00+00:00",
                    "end": "2026-11-27T23:59:59+00:00",
                    "basis": "explicit_user_temporal_expression",
                },
                only_sources={"events"}, limit_per_source=20,
            )
        assert [item["id"] for item in yesterday_context["sources"]["events"]["items"]] == [
            "temporal-lcr-delayed",
        ]
        assert [item["id"] for item in today_context["sources"]["events"]["items"]] == [
            "temporal-lcr-today",
        ]
    finally:
        _load_source_schema.cache_clear()
        _close_postgres_conversation_db(engine, connection, schema)


def test_postgres_companion_retrieval_withholds_document_sources_without_document_permission():
    engine, connection, schema = _postgres_conversation_db()
    try:
        _load_source_schema.cache_clear()
        with Session(bind=connection) as db:
            person = Person(id="document-permission-person", name="Care recipient")
            db.add(person)
            db.flush()
            caregiver = Caregiver(
                id="document-permission-caregiver", name="Caregiver",
                relationship="family", person_id=person.id,
            )
            db.add(caregiver)
            db.flush()
            document = Evidence(
                id="document-permission-upload", person_id=person.id,
                type="document", evidence_kind="uploaded_document",
                epistemic_status="unverified",
                source_text="Private discharge document excerpt.",
                uploaded_by_caregiver_id=caregiver.id,
            )
            daily_capture = Evidence(
                id="document-permission-daily", person_id=person.id,
                type="daily_care", evidence_kind="caregiver_report",
                epistemic_status="reported",
                source_text="Caregiver reported reduced appetite today.",
                uploaded_by_caregiver_id=caregiver.id,
            )
            db.add_all([document, daily_capture])
            db.commit()
            restricted = build_unified_lcr_context(
                db, person.id, caregiver.id,
                query="appetite discharge document",
                only_sources={"evidence", "document_extractions"},
                can_view_documents=False,
            )
            default_restricted = build_unified_lcr_context(
                db, person.id, caregiver.id,
                query="appetite discharge document",
                only_sources={"evidence", "document_extractions"},
            )
            permitted = build_unified_lcr_context(
                db, person.id, caregiver.id,
                query="appetite discharge document",
                only_sources={"evidence", "document_extractions"},
                can_view_documents=True,
            )
        restricted_evidence = restricted["sources"]["evidence"]["items"]
        default_restricted_evidence = default_restricted["sources"]["evidence"]["items"]
        permitted_evidence = permitted["sources"]["evidence"]["items"]
        assert [item["id"] for item in default_restricted_evidence] == [
            "document-permission-daily"
        ]
        assert default_restricted["sources"]["document_extractions"]["status"] == "not_authorized"
        assert [item["id"] for item in restricted_evidence] == ["document-permission-daily"]
        assert {item["id"] for item in permitted_evidence} == {
            "document-permission-upload", "document-permission-daily",
        }
        assert restricted["sources"]["document_extractions"]["status"] == "not_authorized"
        assert permitted["sources"]["document_extractions"]["status"] != "not_authorized"
    finally:
        _load_source_schema.cache_clear()
        _close_postgres_conversation_db(engine, connection, schema)


def test_care_entity_resolution_groups_multiple_medication_assertions_by_subject_identity():
    result = resolve_care_entity_reference(
        "What medication is she taking?",
        {
            "assertions": {"items": [
                {
                    "id": "med-a-name", "subject_type": "medication",
                    "subject_id": "stable-medication-a", "field": "medication_name",
                    "asserted_value": "donepezil",
                    "assertion_status": "accepted",
                },
                {
                    "id": "med-a-dose", "subject_type": "medication",
                    "subject_id": "stable-medication-a", "field": "medication_dose",
                    "asserted_value": "5 mg",
                    "assertion_status": "accepted",
                },
            ]},
            "facts": {"items": [
                {
                    "id": "med-a-route", "subject_type": "medication",
                    "subject_id": "stable-medication-a", "fact_type": "medication_route",
                    "fact_value": "oral",
                    "epistemic_status": "verified",
                },
            ]},
        },
    )
    assert result["status"] == "resolved"
    assert result["candidate_count"] == 1
    candidate = result["candidates"][0]
    assert candidate["entity_ref"] == "medication:medication:stable-medication-a"
    assert {item["source_id"] for item in candidate["source_refs"]} == {
        "med-a-name", "med-a-dose", "med-a-route",
    }
    assert len(candidate["labels"]) == 3


def test_care_entity_resolution_deduplicates_appointment_workspace_and_record():
    result = resolve_care_entity_reference(
        "When is her appointment?",
        {
            "appointments": {"items": [{
                "id": "appointment-row-1",
                "appointment_id": "appointment-stable-1",
                "title": "Neurology follow-up",
                "scheduled_at": "2026-12-03T10:00:00Z",
                "status": "scheduled",
            }]},
            "appointment_workspaces": {"items": [{
                "id": "workspace-row-1",
                "appointment_id": "appointment-stable-1",
                "title": "Neurology follow-up",
                "provider": "Neurology clinic",
                "status": "scheduled",
            }]},
        },
    )
    assert result["status"] == "resolved"
    assert result["candidate_count"] == 1
    candidate = result["candidates"][0]
    assert candidate["entity_ref"] == "appointment:appointment-stable-1"
    assert {item["source_id"] for item in candidate["source_refs"]} == {
        "appointment-row-1", "workspace-row-1",
    }


def test_care_entity_resolution_deduplicates_document_and_extraction_by_evidence_id():
    result = resolve_care_entity_reference(
        "What does her document say?",
        {
            "evidence": {"items": [{
                "id": "evidence-1",
                "filename": "discharge-summary.pdf",
                "type": "document",
                "source_text": "Discharge summary",
                "epistemic_status": "verified",
            }]},
            "document_extractions": {"items": [{
                "id": "extraction-1",
                "source_evidence_id": "evidence-1",
                "filename": "discharge-summary.pdf",
                "source_text": "Discharge summary",
                "extraction_status": "completed",
            }]},
        },
    )
    assert result["status"] == "resolved"
    assert result["candidate_count"] == 1
    candidate = result["candidates"][0]
    assert candidate["entity_ref"] == "document:evidence-1"
    assert {item["source_id"] for item in candidate["source_refs"]} == {
        "evidence-1", "extraction-1",
    }
    source_statuses = {
        item["source_id"]: item["information_status"]
        for item in candidate["source_refs"]
    }
    assert source_statuses == {
        "evidence-1": "verified",
        "extraction-1": "completed",
    }
    assert candidate["state"] == "source_specific_statuses"
    assert candidate["status_families"] == [
        "care_record_state", "processing_lifecycle",
    ]
    assert candidate["status_by_family"] == {
        "care_record_state": ["verified"],
        "processing_lifecycle": ["completed"],
    }
    assert {
        item["source_id"]: item["status_family"]
        for item in candidate["source_refs"]
    } == {
        "evidence-1": "care_record_state",
        "extraction-1": "processing_lifecycle",
    }


def test_care_entity_resolution_marks_disagreement_within_same_status_family():
    result = resolve_care_entity_reference(
        "What medication is she taking?",
        {
            "assertions": {"items": [
                {
                    "id": "medication-reported",
                    "subject_type": "medication",
                    "subject_id": "stable-medication",
                    "field": "medication_name",
                    "asserted_value": "Medication: donepezil",
                    "epistemic_status": "reported",
                },
                {
                    "id": "medication-verified",
                    "subject_type": "medication",
                    "subject_id": "stable-medication",
                    "field": "medication_dose",
                    "asserted_value": "5 mg",
                    "assertion_status": "accepted",
                    "epistemic_status": "verified",
                },
            ]},
        },
    )

    assert result["status"] == "resolved"
    candidate = result["candidates"][0]
    assert candidate["state"] == "source_specific_statuses"
    assert candidate["status_families"] == ["care_record_state"]
    assert candidate["status_by_family"] == {
        "care_record_state": ["reported", "verified"],
    }
    assert candidate["status_by_field"] == {
        "care_record_state:medication_name": ["reported"],
        "care_record_state:medication_dose": ["verified"],
    }


def test_assertion_conflicts_are_grouped_by_subject_field_and_preserve_source_lineage():
    sources = {
        "assertions": {
            "items": [
                {
                    "id": "assertion-a", "subject_type": "medication",
                    "subject_id": "med-1", "field": "dose",
                    "assertion_kind": "current_state", "asserted_value": "5 mg",
                    "assertion_status": "reported", "epistemic_state": "reported",
                    "event_time_text": "Monday morning", "source_event_id": "event-a",
                    "evidence_ids": ["evidence-a"], "source_label": "Caregiver note",
                },
                {
                    "id": "assertion-b", "subject_type": "medication",
                    "subject_id": "med-1", "field": "dose",
                    "assertion_kind": "current_state", "asserted_value": "10 mg",
                    "assertion_status": "reported", "epistemic_state": "reported",
                    "event_time_text": "Monday morning", "source_event_id": "event-b",
                    "evidence_ids": ["evidence-b"], "source_label": "Discharge summary",
                },
                {
                    # Superseded history remains available but is not treated
                    # as a live disagreement against the current assertions.
                    "id": "assertion-old", "subject_type": "medication",
                    "subject_id": "med-1", "field": "dose",
                    "assertion_kind": "current_state", "asserted_value": "2.5 mg",
                    "assertion_status": "superseded",
                    "evidence_ids": ["evidence-old"],
                },
                {
                    # Same field on a different subject is a separate entity.
                    "id": "assertion-other", "subject_type": "medication",
                    "subject_id": "med-2", "field": "dose",
                    "assertion_kind": "current_state", "asserted_value": "20 mg",
                    "assertion_status": "reported",
                },
                {
                    # Different fields are not contradictions.
                    "id": "assertion-frequency", "subject_type": "medication",
                    "subject_id": "med-1", "field": "frequency",
                    "assertion_kind": "current_state", "asserted_value": "daily",
                    "assertion_status": "reported",
                },
            ],
        },
    }

    conflicts = _assertion_conflict_groups(sources)

    assert len(conflicts) == 1
    conflict = conflicts[0]
    assert conflict["conflict_type"] == "assertion_value_disagreement"
    assert (conflict["subject_type"], conflict["subject_id"], conflict["field"]) == (
        "medication", "med-1", "dose",
    )
    assert {item["value"] for item in conflict["values"]} == {"5 mg", "10 mg"}
    by_value = {item["value"]: item["assertions"][0] for item in conflict["values"]}
    assert by_value["5 mg"]["evidence_ids"] == ["evidence-a"]
    assert by_value["10 mg"]["source_event_id"] == "event-b"
    assert by_value["5 mg"]["event_time_text"] == "Monday morning"
    assert conflict["event_time_text"] == "monday morning"


def test_entity_resolution_exposes_assertion_conflicts_even_without_entity_category():
    result = resolve_care_entity_reference(
        "Can you summarize the saved care information?",
        {"assertions": {"items": [
            {
                "id": "a1", "subject_type": "person", "subject_id": "person-1",
                "field": "mobility", "asserted_value": "Walks independently",
                "assertion_status": "reported",
            },
            {
                "id": "a2", "subject_type": "person", "subject_id": "person-1",
                "field": "mobility", "asserted_value": "Needs a walker",
                "assertion_status": "reported",
            },
        ]}},
    )

    assert result["status"] == "not_requested"
    assert len(result["assertion_conflicts"]) == 1
    assert result["assertion_conflicts"][0]["field"] == "mobility"


def test_medication_entity_exposes_only_matching_unresolved_assertion_conflicts():
    result = resolve_care_entity_reference(
        "What medication is she taking?",
        {
            "assertions": {"items": [
                {
                    "id": "assertion-med-name",
                    "subject_type": "medication", "subject_id": "medication-1",
                    "field": "medication_name", "asserted_value": "donepezil",
                    "epistemic_status": "verified",
                },
                {
                    "id": "assertion-med-dose",
                    "subject_type": "medication", "subject_id": "medication-1",
                    "field": "medication_dose", "asserted_value": "5 mg",
                    "epistemic_status": "verified",
                },
            ]},
            "contradictions": {"items": [
                {
                    "id": "conflict-name", "subject_type": "medication",
                    "subject_id": "medication-1", "field": "medication_name",
                    "source_assertion_ids": ["assertion-med-name"],
                    "resolution_status": "unresolved",
                    "description": "Medication name disagreement.",
                    "evidence_ids": ["evidence-1", "evidence-2"],
                },
                {
                    "id": "conflict-resolved", "subject_type": "medication",
                    "subject_id": "medication-1", "field": "medication_name",
                    "source_assertion_ids": ["assertion-med-name"],
                    "resolution_status": "resolved",
                    "description": "Resolved disagreement.",
                },
                {
                    "id": "conflict-other-field", "subject_type": "medication",
                    "subject_id": "medication-1", "field": "allergy",
                    "source_assertion_ids": ["assertion-med-name"],
                    "resolution_status": "unresolved",
                    "description": "Unrelated field disagreement.",
                },
                {
                    "id": "conflict-other-subject", "subject_type": "medication",
                    "subject_id": "medication-elsewhere", "field": "medication_name",
                    "source_assertion_ids": ["assertion-med-name"],
                    "resolution_status": "unresolved",
                    "description": "Unrelated subject disagreement.",
                },
            ]},
        },
    )

    candidate = result["candidates"][0]
    assert candidate["has_unresolved_conflict"] is True
    assert candidate["state"] == "conflicting_assertions"
    assert [item["source_id"] for item in candidate["conflicts"]] == ["conflict-name"]
    assert candidate["conflicts"][0]["evidence_ids"] == ["evidence-1", "evidence-2"]


def test_care_entity_resolution_marks_status_disagreement_on_same_field_only():
    result = resolve_care_entity_reference(
        "What medication is she taking?",
        {
            "assertions": {"items": [
                {
                    "id": "assertion-name-reported",
                    "subject_type": "medication", "subject_id": "medication-2",
                    "field": "medication_name", "asserted_value": "donepezil",
                    "epistemic_status": "reported",
                },
                {
                    "id": "assertion-name-verified",
                    "subject_type": "medication", "subject_id": "medication-2",
                    "field": "medication_name", "asserted_value": "donepezil",
                    "epistemic_status": "verified",
                },
            ]},
        },
    )

    candidate = result["candidates"][0]
    assert candidate["state"] == "mixed_source_status"
    assert candidate["status_by_field"] == {
        "care_record_state:medication_name": ["reported", "verified"],
    }


def test_assertion_values_at_different_reported_times_are_not_classified_as_contradictions():
    conflicts = _assertion_conflict_groups({
        "assertions": {"items": [
            {
                "id": "dose-monday", "subject_type": "medication",
                "subject_id": "med-1", "field": "dose",
                "assertion_kind": "current_state", "asserted_value": "5 mg",
                "event_time_text": "Monday",
            },
            {
                "id": "dose-tuesday", "subject_type": "medication",
                "subject_id": "med-1", "field": "dose",
                "assertion_kind": "current_state", "asserted_value": "10 mg",
                "event_time_text": "Tuesday",
            },
        ]},
    })

    assert conflicts == []


def test_postgres_lcr_marks_transitive_dependent_assertions_and_assessments_non_current(create_cuaf_authorized_assertion, withdraw_cuaf_authorized_assertion):
    engine, connection, schema = _postgres_conversation_db()
    try:
        with Session(bind=connection) as db:
            person = Person(id="claim-dependency-person", name="Care recipient")
            db.add(person)
            db.flush()
            caregiver = Caregiver(
                id="claim-dependency-caregiver", name="Caregiver",
                relationship="family", person_id=person.id,
            )
            db.add(caregiver)
            db.flush()
            replacement_evidence = Evidence(
                id="claim-replacement-evidence",
                person_id=person.id,
                type="note",
                evidence_kind="caregiver_report",
                epistemic_status="caregiver_reported",
                evidence_status="active",
                source_text="Caregiver reports that the person now uses a walking frame.",
                uploaded_by_caregiver_id=caregiver.id,
                reported_by_caregiver_id=caregiver.id,
            )
            db.add(replacement_evidence)
            db.flush()

            def assertion(identifier, field, value, status="accepted", evidence_ids=None):
                item = create_cuaf_authorized_assertion(
                    db,
                    person_id=person.id,
                    caregiver_id=caregiver.id,
                    assertion_id=identifier,
                    field=field,
                    assertion_kind="current_state",
                    asserted_value=value,
                    source_label="Caregiver report",
                    source_text=f"Caregiver report: {value}.",
                    assertion_status="accepted",
                    epistemic_state="reported",
                    evidence_ids=evidence_ids or [],
                    prevalidated_scope=True,
                )
                if status == "withdrawn":
                    withdraw_cuaf_authorized_assertion(
                        db, item, person_id=person.id, caregiver_id=caregiver.id,
                        prevalidated_scope=True,
                    )
                return item

            db.add_all([
                assertion("claim-source", "mobility", "Walks independently", "withdrawn"),
                assertion("claim-derived", "mobility_summary", "Can walk independently"),
                assertion("claim-summary", "care_summary", "Independent mobility"),
                assertion(
                    "claim-replacement", "mobility", "Uses a walking frame",
                    evidence_ids=[replacement_evidence.id],
                ),
            ])
            db.flush()
            db.add_all([
                EvidenceClaimDependency(
                    person_id=person.id, claim_id="claim-derived",
                    depends_on_claim_id="claim-source", dependency_type="derived_from",
                    rationale="The summary was derived from the original mobility report.",
                    created_by_caregiver_id=caregiver.id,
                ),
                EvidenceClaimDependency(
                    person_id=person.id, claim_id="claim-summary",
                    depends_on_claim_id="claim-derived", dependency_type="requires",
                    rationale="The care summary requires the mobility interpretation.",
                    created_by_caregiver_id=caregiver.id,
                ),
                EvidenceClaimDependency(
                    person_id=person.id, claim_id="claim-replacement",
                    depends_on_claim_id="claim-source", dependency_type="supersedes",
                    rationale="This is the replacement report, not a dependent inference.",
                    created_by_caregiver_id=caregiver.id,
                ),
            ])
            db.add_all([
                EvidenceClaimAssessment(
                    person_id=person.id, claim_id="claim-derived", claim_version=1,
                    status="supported", rationale="Earlier source assessment.",
                    policy_version="claim-assessment-v1", evidence_links=[],
                    reviewed_by_caregiver_id=caregiver.id,
                ),
                EvidenceClaimAssessment(
                    person_id=person.id, claim_id="claim-replacement", claim_version=1,
                    status="unverified", rationale="Replacement remains a caregiver report.",
                    policy_version="claim-assessment-v1", evidence_links=[],
                    reviewed_by_caregiver_id=caregiver.id,
                ),
            ])
            db.flush()
            context = build_lcr_context(
                db, person.id, caregiver_id=caregiver.id, include_all_history=True,
            )

        claims = {
            item["id"]: item
            for item in context["sources"]["assertions"]["items"]
        }
        assert claims["claim-derived"]["dependency_currentness"] == "blocked"
        assert claims["claim-derived"]["information_status"] == "dependent_assertion_not_current"
        assert claims["claim-summary"]["dependency_currentness"] == "blocked"
        assert claims["claim-replacement"]["dependency_currentness"] == "current"

        assessments = {
            item["claim_id"]: item
            for item in context["sources"]["claim_assessments"]["items"]
        }
        assert assessments["claim-derived"]["dependency_currentness"] == "blocked"
        assert assessments["claim-derived"]["information_status"] == "claim_assessment_dependency_blocked"
        assert assessments["claim-replacement"]["dependency_currentness"] == "current"
    finally:
        _close_postgres_conversation_db(engine, connection, schema)


def test_downstream_correction_impact_builds_review_queue_and_excludes_cross_person_edges(monkeypatch, create_cuaf_authorized_assertion):
    engine, connection, schema = _postgres_conversation_db()
    try:
        with Session(bind=connection) as db:
            base = datetime(2026, 12, 1, 8, 0, tzinfo=UTC)
            person = Person(id="impact-person", name="Impact person")
            foreign_person = Person(id="impact-foreign-person", name="Foreign person")
            db.add_all([person, foreign_person])
            db.flush()
            caregiver = Caregiver(
                id="impact-caregiver", name="Reviewer",
                relationship="family", person_id=person.id,
            )
            foreign_caregiver = Caregiver(
                id="impact-foreign-caregiver", name="Foreign reviewer",
                relationship="family", person_id=foreign_person.id,
            )
            db.add_all([caregiver, foreign_caregiver])
            db.flush()

            def assertion(identifier, owner_id):
                owner_caregiver = caregiver if owner_id == person.id else foreign_caregiver
                return create_cuaf_authorized_assertion(
                    db,
                    person_id=owner_id,
                    caregiver_id=owner_caregiver.id,
                    assertion_id=identifier,
                    field=identifier,
                    assertion_kind="current_state",
                    asserted_value="synthetic",
                    source_label="Synthetic test",
                    source_text=f"Synthetic source for {identifier}.",
                    assertion_status="accepted",
                    evidence_ids=[],
                    recorded_at=base,
                    prevalidated_scope=True,
                )

            assertion("impact-root", person.id)
            assertion("impact-dependent-before", person.id)
            assertion("impact-dependent-after", person.id)
            assertion("impact-foreign-dependent", foreign_person.id)
            db.info["scal_person_id"] = person.id
            db.info["scal_caregiver_id"] = caregiver.id
            from sqlalchemy import text
            db.execute(
                text(
                    "SELECT set_config('app.current_person_id', :person_id, true), "
                    "set_config('app.current_caregiver_id', :caregiver_id, true)"
                ),
                {"person_id": person.id, "caregiver_id": caregiver.id},
            )
            db.add(AppointmentWorkspaceRecord(
                id="impact-workspace", person_id=person.id,
                created_by_caregiver_id=caregiver.id,
                status="preparation", version_number=1,
                payload={"summary": "Synthetic appointment preparation"},
            ))
            db.add(CareRecordRelationship(
                id="impact-typed-workspace-edge", person_id=person.id,
                source_type="appointment_workspace_record",
                source_id="impact-workspace",
                relationship_type="prepared_from",
                target_type="care_assertion",
                target_id="impact-root",
                provenance="Synthetic explicit dependency for PostgreSQL integration test",
                created_by_caregiver_id=caregiver.id,
            ))
            db.add_all([
                EvidenceClaimDependency(
                    id="impact-edge-before", person_id=person.id,
                    claim_id="impact-dependent-before", depends_on_claim_id="impact-root",
                    dependency_type="derived_from", rationale="Synthetic dependent",
                    created_by_caregiver_id=caregiver.id,
                ),
                EvidenceClaimDependency(
                    id="impact-edge-after", person_id=person.id,
                    claim_id="impact-dependent-after", depends_on_claim_id="impact-dependent-before",
                    dependency_type="requires", rationale="Synthetic transitive dependent",
                    created_by_caregiver_id=caregiver.id,
                ),
                EvidenceClaimDependency(
                    id="impact-edge-cross-person", person_id=person.id,
                    claim_id="impact-foreign-dependent", depends_on_claim_id="impact-root",
                    dependency_type="derived_from", rationale="Must be excluded",
                    created_by_caregiver_id=caregiver.id,
                ),
            ])
            db.add(CareStateRevision(
                id="impact-root-revision", person_id=person.id,
                target_type="care_assertions", target_id="impact-root",
                revision_number=2, change_kind="updated",
                before_state='{"asserted_value":"before"}',
                after_state='{"asserted_value":"corrected"}',
                changed_at=base + timedelta(hours=4),
                changed_by_caregiver_id=caregiver.id,
            ))
            db.add_all([
                EvidenceClaimAssessment(
                    id="impact-assessment-before", person_id=person.id,
                    claim_id="impact-dependent-before", claim_version=1,
                    status="supported", rationale="Predates source correction",
                    policy_version="test-v1", evidence_links=[],
                    reviewed_by_caregiver_id=caregiver.id,
                    created_at=base + timedelta(hours=3),
                ),
                EvidenceClaimAssessment(
                    id="impact-assessment-after", person_id=person.id,
                    claim_id="impact-dependent-after", claim_version=1,
                    status="supported", rationale="Postdates source correction",
                    policy_version="test-v1", evidence_links=[],
                    reviewed_by_caregiver_id=caregiver.id,
                    created_at=base + timedelta(hours=5),
                ),
            ])
            db.commit()
            monkeypatch.setattr(
                care_continuity_api,
                "_scoped_identity",
                lambda request, session: (person.id, caregiver.id),
            )
            monkeypatch.setattr(
                care_continuity_api,
                "require_caregiver_permission",
                lambda *args, **kwargs: None,
            )

            result = care_continuity_api.get_claim_downstream_impact(
                "impact-root", None, db,
            )
            queue = {item["claim_id"]: item for item in result["review_queue"]}
            assert result["impact_complete"] is False
            assert result["invalid_or_cross_person_edge_count"] == 1
            assert "impact-foreign-dependent" not in str(result)
            assert set(queue) == {"impact-dependent-before", "impact-dependent-after"}
            assert queue["impact-dependent-before"]["review_required"] is True
            assert queue["impact-dependent-before"]["review_reason"] == "impact_projection_incomplete"
            assert queue["impact-dependent-after"]["review_required"] is True
            assert queue["impact-dependent-after"]["review_reason"] == "impact_projection_incomplete"
            assert queue["impact-dependent-after"]["assessment_after_source_change"] is True
            assert result["review_required_count"] == 2
            typed = result["typed_record_impact"]
            assert typed["impact_complete"] is True
            assert typed["impacted_record_count"] == 1
            assert typed["impacted_records"][0]["record_type"] == "appointment_workspace_record"
            assert typed["impacted_records"][0]["record_id"] == "impact-workspace"
            assert typed["review_queue"][0]["review_required"] is True

            db.add(AppointmentWorkspaceRecord(
                id="impact-foreign-workspace", person_id=foreign_person.id,
                created_by_caregiver_id=foreign_caregiver.id,
                status="preparation", version_number=1,
                payload={"summary": "Must never leak"},
            ))
            db.add(CareRecordRelationship(
                id="impact-cross-person-typed-edge", person_id=person.id,
                source_type="appointment_workspace_record",
                source_id="impact-foreign-workspace",
                relationship_type="prepared_from",
                target_type="care_assertion",
                target_id="impact-root",
                provenance="Synthetic cross-person typed dependency",
                created_by_caregiver_id=caregiver.id,
            ))
            db.commit()
            typed_after_foreign_edge = care_continuity_api.get_claim_downstream_impact(
                "impact-root", None, db,
            )["typed_record_impact"]
            assert typed_after_foreign_edge["impact_complete"] is False
            assert typed_after_foreign_edge["invalid_or_cross_person_edge_count"] == 1
            assert "impact-foreign-workspace" not in str(typed_after_foreign_edge)
            assert typed_after_foreign_edge["impacted_record_count"] == 1

            # A later assessment timestamp alone is still insufficient to
            # prove the changed prerequisite was considered. Verify this on a
            # separate clean person graph with no invalid edges.
            second_person = Person(id="impact-second-person", name="Second impact person")
            db.add(second_person)
            db.flush()
            second_caregiver = Caregiver(
                id="impact-second-caregiver", name="Second reviewer",
                relationship="family", person_id=second_person.id,
            )
            db.add(second_caregiver)
            db.flush()
            create_cuaf_authorized_assertion(
                db,
                person_id=second_person.id,
                caregiver_id=second_caregiver.id,
                assertion_id="impact-second-root",
                field="source",
                asserted_value="corrected source",
                source_label="Synthetic test",
                source_text="Synthetic second graph root.",
                assertion_status="accepted",
                evidence_ids=[],
                recorded_at=base,
                prevalidated_scope=True,
            )
            create_cuaf_authorized_assertion(
                db,
                person_id=second_person.id,
                caregiver_id=second_caregiver.id,
                assertion_id="impact-second-dependent",
                field="derived",
                asserted_value="derived result",
                source_label="Synthetic test",
                source_text="Synthetic second graph dependent.",
                assertion_status="accepted",
                epistemic_state="reported",
                evidence_ids=[],
                recorded_at=base,
                prevalidated_scope=True,
            )
            db.info["scal_person_id"] = second_person.id
            db.info["scal_caregiver_id"] = second_caregiver.id
            from sqlalchemy import text
            db.execute(
                text(
                    "SELECT set_config('app.current_person_id', :person_id, true), "
                    "set_config('app.current_caregiver_id', :caregiver_id, true)"
                ),
                {"person_id": second_person.id, "caregiver_id": second_caregiver.id},
            )
            db.add(EvidenceClaimDependency(
                id="impact-second-edge", person_id=second_person.id,
                claim_id="impact-second-dependent",
                depends_on_claim_id="impact-second-root",
                dependency_type="derived_from", rationale="Synthetic prerequisite",
                created_by_caregiver_id=second_caregiver.id,
            ))
            db.add(CareStateRevision(
                id="impact-second-root-revision", person_id=second_person.id,
                target_type="care_assertions", target_id="impact-second-root",
                revision_number=2, change_kind="updated",
                before_state='{"asserted_value":"before"}',
                after_state='{"asserted_value":"after"}',
                changed_at=base + timedelta(hours=4),
                changed_by_caregiver_id=second_caregiver.id,
            ))
            db.add(EvidenceClaimAssessment(
                id="impact-second-assessment", person_id=second_person.id,
                claim_id="impact-second-dependent", claim_version=1,
                status="supported", rationale="Timestamp is after source change only",
                policy_version="test-v1", evidence_links=[],
                reviewed_by_caregiver_id=second_caregiver.id,
                created_at=base + timedelta(hours=5),
            ))
            db.commit()
            monkeypatch.setattr(
                care_continuity_api,
                "_scoped_identity",
                lambda request, session: (second_person.id, second_caregiver.id),
            )
            complete_projection = care_continuity_api.get_claim_downstream_impact(
                "impact-second-root", None, db,
            )
            second_item = complete_projection["review_queue"][0]
            assert complete_projection["impact_complete"] is True
            assert second_item["assessment_after_source_change"] is True
            assert second_item["review_required"] is True
            assert second_item["review_reason"] == "dependency_review_not_proven_by_timestamp"
    finally:
        _close_postgres_conversation_db(engine, connection, schema)


def test_claim_assessment_dependency_snapshot_tracks_transitive_source_versions(monkeypatch, create_cuaf_authorized_assertion):
    engine, connection, schema = _postgres_conversation_db()
    try:
        with Session(bind=connection) as db:
            base = datetime(2026, 12, 1, 8, 0, tzinfo=UTC)
            person = Person(id="snapshot-person", name="Snapshot person")
            foreign_person = Person(id="snapshot-foreign-person", name="Foreign snapshot person")
            db.add_all([person, foreign_person])
            db.flush()
            caregiver = Caregiver(
                id="snapshot-caregiver", name="Snapshot reviewer",
                relationship="family", person_id=person.id,
            )
            db.add(caregiver)
            db.flush()
            root = create_cuaf_authorized_assertion(
                db,
                person_id=person.id,
                caregiver_id=caregiver.id,
                assertion_id="snapshot-root",
                field="source",
                asserted_value="initial",
                source_label="Synthetic",
                source_text="Synthetic root source.",
                assertion_status="accepted",
                evidence_ids=[],
                recorded_at=base,
                prevalidated_scope=True,
            )
            dependent = create_cuaf_authorized_assertion(
                db,
                person_id=person.id,
                caregiver_id=caregiver.id,
                assertion_id="snapshot-dependent",
                field="derived",
                asserted_value="derived",
                source_label="Synthetic",
                source_text="Synthetic dependent source.",
                assertion_status="accepted",
                epistemic_state="reported",
                evidence_ids=[],
                recorded_at=base,
                prevalidated_scope=True,
            )
            foreign = create_cuaf_authorized_assertion(
                db,
                person_id=foreign_person.id,
                caregiver_id="snapshot-foreign-caregiver",
                assertion_id="snapshot-foreign-dependent",
                field="foreign",
                asserted_value="foreign",
                source_label="Synthetic",
                source_text="Synthetic foreign source.",
                assertion_status="accepted",
                evidence_ids=[],
                recorded_at=base,
                prevalidated_scope=True,
            )
            db.info["scal_person_id"] = person.id
            db.info["scal_caregiver_id"] = caregiver.id
            from sqlalchemy import text
            db.execute(
                text(
                    "SELECT set_config('app.current_person_id', :person_id, true), "
                    "set_config('app.current_caregiver_id', :caregiver_id, true)"
                ),
                {"person_id": person.id, "caregiver_id": caregiver.id},
            )
            db.add(EvidenceClaimDependency(
                id="snapshot-edge", person_id=person.id,
                claim_id=dependent.id, depends_on_claim_id=root.id,
                dependency_type="derived_from", rationale="Synthetic dependency",
                created_by_caregiver_id=caregiver.id,
            ))
            db.flush()
            monkeypatch.setattr(
                care_continuity_api, "_scoped_identity",
                lambda request, session: (person.id, caregiver.id),
            )
            monkeypatch.setattr(
                care_continuity_api, "require_caregiver_permission",
                lambda *args, **kwargs: None,
            )
            first_assessment = care_continuity_api.create_claim_assessment(
                dependent.id,
                EvidenceClaimAssessmentCreate(
                    status="unverified",
                    rationale="Reviewed against the currently declared prerequisites.",
                    policy_version="claim-assessment-v1",
                    evidence_links=[],
                ),
                None,
                db,
            )
            first = first_assessment.dependency_snapshot
            assert first["complete"] is True
            assert first["dependency_count"] == 1
            assert first["dependencies"][0]["claim_id"] == root.id
            root_revision = first["dependencies"][0]["revision_number"]
            assert dependency_snapshot_covers_source(
                first, root.id, root_revision, root.assertion_status,
            ) is True

            db.add(CareStateRevision(
                id="snapshot-root-revision-2", person_id=person.id,
                target_type="care_assertions", target_id=root.id,
                revision_number=root_revision + 1, change_kind="updated",
                before_state='{"asserted_value":"initial"}',
                after_state='{"asserted_value":"corrected"}',
                changed_at=base + timedelta(hours=4),
                changed_by_caregiver_id=caregiver.id,
            ))
            db.flush()
            assert dependency_snapshot_covers_source(
                first, root.id, root_revision + 1, root.assertion_status,
            ) is False
            stale_impact = care_continuity_api.get_claim_downstream_impact(
                root.id, None, db,
            )
            assert stale_impact["review_queue"][0]["review_required"] is True
            second_assessment = care_continuity_api.create_claim_assessment(
                dependent.id,
                EvidenceClaimAssessmentCreate(
                    status="unverified",
                    rationale="Reassessed after the prerequisite revision changed.",
                    policy_version="claim-assessment-v1",
                    evidence_links=[],
                ),
                None,
                db,
            )
            second = second_assessment.dependency_snapshot
            assert second["complete"] is True
            assert dependency_snapshot_covers_source(
                second, root.id, root_revision + 1, root.assertion_status,
            ) is True
            current_impact = care_continuity_api.get_claim_downstream_impact(
                root.id, None, db,
            )
            assert current_impact["review_queue"][0]["review_required"] is False
            assert current_impact["review_queue"][0]["review_reason"] == "dependency_snapshot_matches_current_source"

            db.add(EvidenceClaimDependency(
                id="snapshot-unrelated-cross-person-edge", person_id=person.id,
                claim_id=foreign.id, depends_on_claim_id=foreign.id,
                dependency_type="derived_from", rationale="Unrelated integrity defect",
                created_by_caregiver_id=caregiver.id,
            ))
            db.flush()
            unrelated = build_claim_dependency_snapshot(db, person.id, dependent.id)
            assert unrelated["complete"] is True
            assert unrelated["invalid_or_cross_person_edge_count"] == 0

            db.add(EvidenceClaimDependency(
                id="snapshot-cross-person-edge", person_id=person.id,
                claim_id=dependent.id, depends_on_claim_id=foreign.id,
                dependency_type="derived_from", rationale="Must invalidate reachable snapshot",
                created_by_caregiver_id=caregiver.id,
            ))
            db.flush()
            invalid = build_claim_dependency_snapshot(db, person.id, dependent.id)
            assert invalid["complete"] is False
            assert invalid["invalid_or_cross_person_edge_count"] == 1
            assert dependency_snapshot_covers_source(
                invalid, root.id, root_revision + 1, root.assertion_status,
            ) is False
    finally:
        _close_postgres_conversation_db(engine, connection, schema)


def test_care_entity_resolution_retrieves_investigation_status_from_caregiver_workspace():
    result = resolve_care_entity_reference(
        "What happened to the blood test?",
        {"appointment_workspaces": {"items": [{
            "id": "workspace-health-1",
            "appointment_id": "appointment-1",
            "version_number": 4,
            "information_status": "appointment_workspace_caregiver_notes",
            "source_freshness": {"status": "current"},
            "payload": {"healthcareInteraction": {
                "type": "consultation",
                "investigations": [{
                    "id": "blood-test-1",
                    "name": "Blood test",
                    "status": "result_available",
                    "result_summary": "Result received; not yet reviewed",
                }],
            }},
        }]}},
    )
    assert result["status"] == "resolved"
    assert result["domain"] == "investigation"
    candidate = result["candidates"][0]
    assert "Blood test" in candidate["label"]
    assert "result_available" in candidate["label"]
    source = candidate["source_refs"][0]
    assert source["source_type"] == "appointment_workspaces"
    assert source["source_id"] == "workspace-health-1"
    assert source["healthcare_item_id"] == "blood-test-1"
    assert source["healthcare_item_type"] == "investigations"
    assert source["epistemic_status"] == "caregiver_reported"


def test_care_entity_resolution_preserves_stale_status_for_old_referral_notes():
    result = resolve_care_entity_reference(
        "Was the memory clinic referral sent?",
        {"appointment_workspaces": {"items": [{
            "id": "workspace-referral-old",
            "version_number": 2,
            "information_status": "appointment_workspace_stale",
            "source_freshness": {"status": "stale"},
            "payload": {"healthcareInteraction": {
                "type": "consultation",
                "referrals": [{
                    "id": "referral-memory-1",
                    "specialty_or_provider": "Memory clinic",
                    "status": "sent",
                }],
            }},
        }]}},
    )
    assert result["status"] == "resolved"
    assert result["domain"] == "referral"
    source = result["candidates"][0]["source_refs"][0]
    assert source["information_status"] == "historical_workspace_sent"
    assert source["workspace_information_status"] == "appointment_workspace_stale"
    assert source["workspace_freshness_status"] == "stale"


def test_care_entity_resolution_retrieves_hospital_discharge_and_discharge_instructions_separately():
    sources = {"appointment_workspaces": {"items": [{
        "id": "workspace-discharge-1",
        "version_number": 1,
        "information_status": "appointment_workspace_caregiver_notes",
        "source_freshness": {"status": "current"},
        "payload": {"healthcareInteraction": {
            "type": "hospital_discharge",
            "occurred_at": "2026-12-06T09:00:00+01:00",
            "facility": "Community hospital",
            "provider": "Hospital discharge team",
            "source_document_id": "discharge-summary-evidence",
            "admission_reason": "A sudden change in mobility was assessed",
            "admitted_at": "2026-12-04T08:00:00+00:00",
            "discharged_at": "2026-12-06T08:00:00+00:00",
            "discharge_destination": "Home with family support",
            "summary": "Discharge discussion recorded by caregiver",
            "discharge_instructions": [{
                "id": "discharge-instruction-1",
                "text": "Arrange a follow-up with the clinic",
            }],
        }},
    }]}}
    transition = resolve_care_entity_reference("When was the hospital discharge?", sources)
    instructions = resolve_care_entity_reference("What were the discharge instructions?", sources)
    assert transition["status"] == "resolved"
    assert transition["domain"] == "hospital_transition"
    assert "Community hospital" in transition["candidates"][0]["label"]
    assert "A sudden change in mobility was assessed" in transition["candidates"][0]["label"]
    assert "Home with family support" in transition["candidates"][0]["label"]
    transition_source = transition["candidates"][0]["source_refs"][0]
    assert transition_source["healthcare_admitted_at"] == "2026-12-04T08:00:00+00:00"
    assert transition_source["healthcare_discharged_at"] == "2026-12-06T08:00:00+00:00"
    assert transition_source["healthcare_discharge_destination"] == "Home with family support"
    assert transition_source["healthcare_provider"] == "Hospital discharge team"
    assert transition_source["healthcare_source_document_id"] == "discharge-summary-evidence"
    assert instructions["status"] == "resolved"
    assert instructions["domain"] == "clinical_instruction"
    assert "Arrange a follow-up" in instructions["candidates"][0]["label"]
    assert instructions["candidates"][0]["source_refs"][0]["healthcare_item_id"] == "discharge-instruction-1"


def test_care_entity_resolution_does_not_invent_missing_investigation_or_referral_records():
    sources = {"appointment_workspaces": {"items": [{
        "id": "workspace-empty-healthcare",
        "payload": {"healthcareInteraction": {"type": "consultation"}},
    }]}}
    investigation = resolve_care_entity_reference("What happened to her blood test?", sources)
    referral = resolve_care_entity_reference("What happened to her specialist referral?", sources)
    assert investigation["status"] == "no_match"
    assert referral["status"] == "no_match"
    assert investigation["candidates"] == []
    assert referral["candidates"] == []


def test_care_entity_resolution_retrieves_unanswered_healthcare_questions_with_answerer_context():
    result = resolve_care_entity_reference(
        "What unanswered questions remain from the consultation?",
        {"appointment_workspaces": {"items": [{
            "id": "workspace-questions-1",
            "version_number": 3,
            "information_status": "appointment_workspace_caregiver_notes",
            "source_freshness": {"status": "current"},
            "payload": {"healthcareInteraction": {
                "type": "consultation",
                "provider": "Prescribing clinician",
                "facility": "Northside clinic",
                "occurred_at": "2026-12-06T09:00:00+00:00",
                "questions": [{
                "id": "question-dose-timing",
                "question": "Should the evening dose timing change?",
                "status": "awaiting_response",
                "owner": "Family caregiver",
                "owner_role": "caregiver",
                "intended_answerer_role": "professional",
                "intended_answerer_label": "Prescribing clinician",
                "due_at": "2026-12-10T12:00:00+00:00",
                "evidence_ids": ["evidence-question-source"],
            }, {
                "id": "question-answered",
                "question": "Was the referral received?",
                "status": "answered",
            }, {
                "id": "question-withdrawn",
                "question": "Does the old appointment still need confirmation?",
                "status": "withdrawn",
            }]}},
        }]}},
    )
    assert result["status"] == "resolved"
    assert result["domain"] == "clinical_question"
    assert len(result["candidates"]) == 1, "answered and withdrawn questions must not appear as unresolved"
    candidate = result["candidates"][0]
    assert "Should the evening dose timing change?" in candidate["label"]
    assert "Provider: Prescribing clinician" in candidate["label"]
    assert "Facility: Northside clinic" in candidate["label"]
    assert "Visit: 2026-12-06T09:00:00+00:00" in candidate["label"]
    assert "Follow-up owner: Family caregiver" in candidate["label"]
    assert "Expected answer from: Prescribing clinician" in candidate["label"]
    assert "Target date: 2026-12-10T12:00:00+00:00" in candidate["label"]
    source = candidate["source_refs"][0]
    assert source["healthcare_item_id"] == "question-dose-timing"
    assert source["healthcare_item_type"] == "questions"
    assert source["healthcare_item_owner"] == "Family caregiver"
    assert source["healthcare_provider"] == "Prescribing clinician"
    assert source["healthcare_facility"] == "Northside clinic"
    assert source["healthcare_intended_answerer_label"] == "Prescribing clinician"
    assert source["healthcare_item_due_at"] == "2026-12-10T12:00:00+00:00"
    assert source["healthcare_item_evidence_ids"] == ["evidence-question-source"]
    assert source["epistemic_status"] == "caregiver_reported"


def test_care_entity_resolution_recognizes_plain_language_questions_from_a_visit():
    sources = {"appointment_workspaces": {"items": [{
        "id": "workspace-visit-questions",
        "version_number": 1,
        "information_status": "appointment_workspace_caregiver_notes",
        "source_freshness": {"status": "current"},
        "payload": {"healthcareInteraction": {"questions": [{
            "id": "question-clinic",
            "question": "Who should call us about the scan result?",
            "status": "open",
        }]}},
    }]}}
    for query in (
        "What did we still need to ask the doctor after the appointment?",
        "Which questions from the consultation are still outstanding?",
        "What questions are unresolved from the visit?",
    ):
        result = resolve_care_entity_reference(query, sources)
        assert result["status"] == "resolved", query
        assert result["domain"] == "clinical_question", query


def test_eleanor_cross_caregiver_lcr_history_is_shared_but_conversation_memory_is_private(create_cuaf_authorized_assertion):
    engine, connection, schema = _postgres_conversation_db()
    try:
        with Session(bind=connection) as db:
            person_id = "eleanor-cross-care-person"
            daughter_id = "eleanor-daughter"
            son_id = "eleanor-son"
            db.add(Person(id=person_id, name="Eleanor synthetic retrieval subject"))
            db.flush()
            db.add_all([
                Caregiver(id=daughter_id, name="Daughter", relationship="family", person_id=person_id),
                Caregiver(id=son_id, name="Son", relationship="family", person_id=person_id),
            ])
            db.flush()
            daughter_session = ConversationSession(
                id="eleanor-daughter-session", person_id=person_id,
                caregiver_id=daughter_id, status="active",
            )
            son_session = ConversationSession(
                id="eleanor-son-session", person_id=person_id,
                caregiver_id=son_id, status="active",
            )
            db.add_all([daughter_session, son_session])
            db.flush()
            discharge_text = (
                b"Discharge summary dated 2026-10-01. This is a historical medication schedule; "
                b"confirm current instructions with the prescribing clinician."
            )
            db.execute(text("""
                INSERT INTO evidence (id, person_id, evidence_status, epistemic_status)
                VALUES (:id, :person_id, :status, :epistemic_status)
            """), {
                "id": "eleanor-discharge-document",
                "person_id": person_id,
                "status": "available",
                "epistemic_status": "reported",
            })
            db.add(EvidenceUpload(
                evidence_id="eleanor-discharge-document",
                filename="October discharge summary.txt",
                mime_type="text/plain",
                content=discharge_text,
                storage_backend="postgres",
                size_bytes=len(discharge_text),
                sha256=hashlib.sha256(discharge_text).hexdigest(),
                created_at=datetime(2026, 10, 1, 12, 0, tzinfo=UTC),
            ))
            db.add_all([
                ConversationMessage(
                    id="eleanor-daughter-message", session_id=daughter_session.id,
                    role="user", content="I saw Eleanor fall in the bathroom last Sunday.",
                    evidence_ids_json="[]",
                ),
                ConversationMessage(
                    id="eleanor-son-message", session_id=son_session.id,
                    role="user", content="SON PRIVATE CONTEXT: Eleanor nearly fell by the stairs.",
                    evidence_ids_json="[]",
                ),
                CareEvent(
                    id="eleanor-fall-event", person_id=person_id,
                    event_type="daily_observation", status="recorded",
                    occurred_at=datetime(2026, 11, 1, 9, 15, tzinfo=UTC),
                    occurred_at_precision="exact",
                    occurred_at_timezone="UTC",
                    time_provenance="caregiver_reported_event_time",
                    recorded_at=datetime(2026, 12, 10, 9, 0, tzinfo=UTC),
                    title="Eleanor fell in the bathroom",
                    description="Daughter reported a fall in the bathroom; she did not witness it and cannot confirm the exact time.",
                    evidence_ids=[], created_by_caregiver_id=daughter_id,
                ),
                AppointmentWorkspaceRecord(
                    id="eleanor-open-appointment-followup",
                    person_id=person_id,
                    appointment_id=None,
                    created_by_caregiver_id=daughter_id,
                    status="preparation",
                    version_number=1,
                    payload={
                        "healthcareInteraction": {
                            "questions": [{
                                "id": "eleanor-scan-result-call",
                                "question": "Who will call the family about the scan result?",
                                "status": "open",
                            }]
                        }
                    },
                    idempotency_key="eleanor-appointment-followup-v1",
                ),
                CareEvent(
                    id="eleanor-near-fall-event", person_id=person_id,
                    event_type="daily_observation", status="recorded",
                    occurred_at=datetime(2026, 11, 18, 19, 30, tzinfo=UTC),
                    occurred_at_precision="approximate",
                    occurred_at_timezone="UTC",
                    time_provenance="caregiver_reported_approximate",
                    recorded_at=datetime(2026, 11, 19, 8, 0, tzinfo=UTC),
                    title="Eleanor nearly fell by the stairs",
                    description="Son reported that Eleanor lost balance but did not fall.",
                    evidence_ids=[], created_by_caregiver_id=son_id,
                ),
            ])
            create_cuaf_authorized_assertion(
                db,
                person_id=person_id,
                caregiver_id=daughter_id,
                assertion_id="eleanor-daughter-fall-date-report",
                field="fall_occurred_at",
                assertion_kind="historical_report",
                asserted_value="2026-11-01",
                source_event_id="eleanor-fall-event",
                source_label="Daughter",
                source_text="I believe the fall happened on November 1.",
                source_context={"reporter_role": "daughter", "date_precision": "reported_date"},
                event_time_text="November 1",
                evidence_ids=[],
                prevalidated_scope=True,
            )
            create_cuaf_authorized_assertion(
                db,
                person_id=person_id,
                caregiver_id=son_id,
                assertion_id="eleanor-son-fall-date-report",
                field="fall_occurred_at",
                assertion_kind="historical_report",
                asserted_value="2026-11-02",
                source_event_id="eleanor-fall-event",
                source_label="Son",
                source_text="I remember the fall being on November 2.",
                source_context={"reporter_role": "son", "date_precision": "reported_date"},
                event_time_text="November 2",
                evidence_ids=[],
                prevalidated_scope=True,
            )
            create_cuaf_authorized_assertion(
                db,
                person_id=person_id,
                caregiver_id=daughter_id,
                assertion_id="eleanor-historical-medication",
                field="medication_regimen",
                assertion_kind="historical_state",
                asserted_value="October discharge summary listed a prior medication schedule.",
                source_label="October discharge summary",
                source_text="Historical medication schedule from 2026-10-01.",
                source_context={
                    "source_document_date": "2026-10-01",
                    "freshness_status": "historical",
                    "currentness_warning": "must_not_be_assumed_current",
                },
                event_time_text="2026-10-01",
                evidence_ids=["eleanor-discharge-document"],
                observed_at=datetime(2026, 10, 1, 12, 0, tzinfo=UTC),
                prevalidated_scope=True,
            )
            create_cuaf_authorized_assertion(
                db,
                person_id=person_id,
                caregiver_id=daughter_id,
                assertion_id="eleanor-person-preference",
                field="person_preference",
                assertion_kind="preference",
                asserted_value="Prefers tea and a quiet room.",
                source_label="Eleanor directly expressed",
                source_text="I prefer tea and a quiet room.",
                source_context={"expressed_by": "person", "directly_expressed": True},
                evidence_ids=[],
                prevalidated_scope=True,
            )
            db.flush()
            db.commit()

        # Reopen through a new PostgreSQL connection and Session. This proves
        # the retrieval projection is reconstructed from persisted rows rather
        # than surviving only in the writer's identity map or transaction.
        reader_connection = engine.connect()
        reader_connection.exec_driver_sql(f'SET search_path TO "{schema}"')
        try:
            with Session(bind=reader_connection) as reader_db:
                from app.services.lcr_context import _load_source_schema
                _load_source_schema.cache_clear()
                context = build_unified_lcr_context(
                    reader_db, person_id, daughter_id,
                    query="Show the saved fall and near-fall history, historical medication, Eleanor's preferences and unresolved scan-result follow-up.",
                    limit_per_source=200,
                    include_all_history=True,
                )

                appointment_rows = context["sources"]["appointment_workspaces"]["items"]
                assert any(
                    row["id"] == "eleanor-open-appointment-followup"
                    and any(
                        question.get("id") == "eleanor-scan-result-call"
                        and question.get("status") == "open"
                        for question in (row.get("payload", {}).get("healthcareInteraction", {}).get("questions", []))
                    )
                    for row in appointment_rows
                )
                event_rows = context["sources"]["events"]["items"]
                event_ids = {str(row["id"]) for row in event_rows}
                conversation_rows = context["sources"]["companion_conversation"]["items"]
                conversation_text = " ".join(str(row.get("content") or "") for row in conversation_rows)

                assert {"eleanor-fall-event", "eleanor-near-fall-event"}.issubset(event_ids)
                events_by_id = {str(row["id"]): row for row in event_rows}
                assert events_by_id["eleanor-fall-event"]["recorded_at"] > events_by_id["eleanor-fall-event"]["occurred_at"]
                assert events_by_id["eleanor-fall-event"]["occurred_at_precision"] == "exact"
                assert events_by_id["eleanor-near-fall-event"]["occurred_at_precision"] == "approximate"
                assert "did not witness it" in events_by_id["eleanor-fall-event"]["description"]
                assertion_rows = context["sources"]["assertions"]["items"]
                assertions_by_id = {str(row["id"]): row for row in assertion_rows}
                discharge_upload = reader_db.query(EvidenceUpload).filter_by(
                    evidence_id="eleanor-discharge-document"
                ).one()
                assert discharge_upload.filename == "October discharge summary.txt"
                assert discharge_upload.sha256 == hashlib.sha256(discharge_upload.content).hexdigest()
                assert {"eleanor-daughter-fall-date-report", "eleanor-son-fall-date-report"}.issubset(assertions_by_id)
                assert assertions_by_id["eleanor-daughter-fall-date-report"]["asserted_value"] == "2026-11-01"
                assert assertions_by_id["eleanor-son-fall-date-report"]["asserted_value"] == "2026-11-02"
                assert assertions_by_id["eleanor-daughter-fall-date-report"]["source_label"] == "Daughter"
                assert assertions_by_id["eleanor-son-fall-date-report"]["source_label"] == "Son"
                assert "eleanor-historical-medication" in assertions_by_id
                assert assertions_by_id["eleanor-historical-medication"]["epistemic_state"] == "reported"
                assert assertions_by_id["eleanor-historical-medication"]["source_context"]["freshness_status"] == "historical"
                assert assertions_by_id["eleanor-historical-medication"]["evidence_ids"] == ["eleanor-discharge-document"]
                assert "eleanor-person-preference" in assertions_by_id
                assert assertions_by_id["eleanor-person-preference"]["source_context"]["directly_expressed"] is True
                assert "I saw Eleanor fall in the bathroom last Sunday." in conversation_text
                assert "SON PRIVATE CONTEXT" not in conversation_text
                assert context["retrieval_contract"]["conversation_is_evidence"] is False
                assert context["retrieval_contract"]["caregiver_scope_applied"] is True
        finally:
            reader_connection.close()

    finally:
        _close_postgres_conversation_db(engine, connection, schema)



def test_postgres_lcr_prompt_metadata_includes_multi_day_trajectory_candidates():
    engine, connection, schema = _postgres_conversation_db()
    try:
        now = datetime(2026, 12, 17, 12, tzinfo=UTC)
        with Session(bind=connection) as db:
            person = Person(id="trajectory-person", name="Care recipient")
            caregiver = Caregiver(
                id="trajectory-caregiver", name="Caregiver",
                relationship="family", person_id=person.id,
            )
            db.add_all([person, caregiver])
            db.flush()
            db.add_all([
                CareEvent(
                    id="trajectory-sleep", person_id=person.id, event_type="sleep",
                    status="recorded", occurred_at=now - timedelta(days=2),
                    occurred_at_precision="exact", occurred_at_timezone="UTC",
                    title="Sleeping much more", description="Caregiver recorded unusual tiredness.",
                    evidence_ids=[], created_by_caregiver_id=caregiver.id,
                ),
                CareEvent(
                    id="trajectory-appetite", person_id=person.id, event_type="appetite",
                    status="recorded", occurred_at=now - timedelta(days=1),
                    occurred_at_precision="exact", occurred_at_timezone="UTC",
                    title="Ate very little", description="Caregiver recorded reduced food intake.",
                    evidence_ids=[], created_by_caregiver_id=caregiver.id,
                ),
            ])
            db.commit()
            context = build_unified_lcr_context(
                db, person.id, caregiver.id, include_all_history=True,
            )
        trajectories = context["historical_understanding"]["trajectory_candidates"]
        assert len(trajectories) == 1
        assert trajectories[0]["subject_id"] == "trajectory-person"
        assert set(trajectories[0]["supporting_record_ids"]) == {
            "trajectory-sleep", "trajectory-appetite",
        }
        assert trajectories[0]["direction_sequence"] == []
        assert trajectories[0]["direction_sequence_count"] == 0
        assert trajectories[0]["direction_sequence_truncated"] is False
        first_trajectory_source = trajectories[0]["supporting_records"][0]
        assert first_trajectory_source["event_time"] is not None
        assert first_trajectory_source["recorded_at"] is not None
        assert first_trajectory_source["event_time"] != first_trajectory_source["recorded_at"]
        prompt = format_lcr_context_for_prompt(context, max_chars=20000)
        assert "trajectory_candidates" in prompt
        assert '"trajectory_candidate_count":1' in prompt
        assert '"trajectory_candidates_truncated":false' in prompt
        assert "trajectory-sleep" in prompt
        assert "trajectory-appetite" in prompt
        assert '"direction_sequence":[]' in prompt
        assert '"direction_sequence_count":0' in prompt
        assert '"direction_sequence_truncated":false' in prompt

        from app.services.companion_phase4 import build_longitudinal_care_context_line
        import json
        companion_line = build_longitudinal_care_context_line(
            person_id=person.id,
            shared_lcr_context=context,
        )
        assert companion_line is not None
        companion_payload = json.loads(companion_line[companion_line.index("{"):])
        trajectory_candidates = companion_payload["record"]["multi_day_trajectory_candidates"]
        assert len(trajectory_candidates) == 1
        assert set(trajectory_candidates[0]["supporting_record_ids"]) == {
            "trajectory-sleep", "trajectory-appetite",
        }
        assert trajectory_candidates[0]["relationship_established"] is False
        assert trajectory_candidates[0]["causation_established"] is False
        assert trajectory_candidates[0]["direction_sequence"] == []
        assert trajectory_candidates[0]["direction_sequence_count"] == 0
        assert trajectory_candidates[0]["direction_sequence_truncated"] is False
    finally:
        _close_postgres_conversation_db(engine, connection, schema)

def test_cross_session_dialogue_search_excludes_active_session_but_keeps_other_sessions():
    engine, connection, schema = _postgres_conversation_db()
    try:
        with Session(bind=connection) as db:
            db.add(Person(id="exclude-session-person", name="Care recipient"))
            db.flush()
            db.add_all([
                Caregiver(
                    id="exclude-session-caregiver", name="Caregiver", relationship="family",
                    person_id="exclude-session-person",
                ),
                Caregiver(
                    id="exclude-session-peer-caregiver", name="Other caregiver", relationship="family",
                    person_id="exclude-session-person",
                ),
            ])
            db.add(Person(id="exclude-session-other-person", name="Other recipient"))
            db.flush()
            db.add(Caregiver(
                id="exclude-session-other-person-caregiver", name="Other person caregiver",
                relationship="family", person_id="exclude-session-other-person",
            ))
            db.flush()
            active = ConversationSession(
                id="exclude-session-active", person_id="exclude-session-person",
                caregiver_id="exclude-session-caregiver", status="active",
            )
            archived = ConversationSession(
                id="exclude-session-archived", person_id="exclude-session-person",
                caregiver_id="exclude-session-caregiver", status="archived",
            )
            peer_session = ConversationSession(
                id="exclude-session-peer", person_id="exclude-session-person",
                caregiver_id="exclude-session-peer-caregiver", status="archived",
            )
            other_person_session = ConversationSession(
                id="exclude-session-other-person", person_id="exclude-session-other-person",
                caregiver_id="exclude-session-other-person-caregiver", status="archived",
            )
            db.add_all([active, archived, peer_session, other_person_session])
            db.flush()
            db.add_all([
                ConversationMessage(
                    id="active-session-appetite", session_id=active.id,
                    role="user", content="The appetite discussion in this same session.",
                    evidence_ids_json="[]",
                ),
                ConversationMessage(
                    id="archived-session-appetite", session_id=archived.id,
                    role="user", content="The caregiver previously described appetite changes.",
                    evidence_ids_json="[]",
                ),
                ConversationMessage(
                    id="peer-caregiver-appetite", session_id=peer_session.id,
                    role="user", content="A different caregiver described appetite changes.",
                    evidence_ids_json="[]",
                ),
                ConversationMessage(
                    id="other-person-appetite", session_id=other_person_session.id,
                    role="user", content="A different recipient's appetite changes.",
                    evidence_ids_json="[]",
                ),
            ])
            db.commit()
            result = _conversation_context(
                db,
                person_id="exclude-session-person",
                caregiver_id="exclude-session-caregiver",
                query="appetite",
                limit=10,
                exclude_session_id=active.id,
            )
        result_ids = {item["id"] for item in result["caregiver_items"]}
        assert "archived-session-appetite" in result_ids
        assert "active-session-appetite" not in result_ids
        assert "peer-caregiver-appetite" not in result_ids
        assert "other-person-appetite" not in result_ids
        assert result["search_mode"] == "postgres_full_text"
        assert result["candidate_scan_complete"] is True
    finally:
        _close_postgres_conversation_db(engine, connection, schema)


def test_postgres_full_text_dialogue_search_matches_inflected_care_language():
    engine, connection, schema = _postgres_conversation_db()
    try:
        with Session(bind=connection) as db:
            db.add(Person(id="fts-person", name="Care recipient"))
            db.flush()
            db.add(Caregiver(
                id="fts-caregiver", name="Caregiver", relationship="family",
                person_id="fts-person",
            ))
            db.flush()
            session = ConversationSession(
                id="fts-session", person_id="fts-person",
                caregiver_id="fts-caregiver", status="archived",
            )
            db.add(session)
            db.flush()
            db.add(ConversationMessage(
                id="fts-walked-message", session_id=session.id, role="user",
                content="She walked slowly between the bedroom and kitchen.",
                evidence_ids_json="[]",
            ))
            db.commit()
            result = _conversation_context(
                db, person_id="fts-person", caregiver_id="fts-caregiver",
                query="walking", limit=8,
            )
        assert "fts-walked-message" in {
            item["id"] for item in result["caregiver_items"]
        }
        assert result["search_mode"] == "postgres_full_text"
    finally:
        _close_postgres_conversation_db(engine, connection, schema)

def test_postgres_full_text_dialogue_search_expands_appetite_to_meal_language():
    engine, connection, schema = _postgres_conversation_db()
    try:
        with Session(bind=connection) as db:
            db.add(Person(id="appetite-fts-person", name="Care recipient"))
            db.flush()
            db.add(Caregiver(
                id="appetite-fts-caregiver", name="Caregiver", relationship="family",
                person_id="appetite-fts-person",
            ))
            db.flush()
            session = ConversationSession(
                id="appetite-fts-session", person_id="appetite-fts-person",
                caregiver_id="appetite-fts-caregiver", status="archived",
            )
            db.add(session)
            db.flush()
            db.add(ConversationMessage(
                id="appetite-lunch-message", session_id=session.id, role="user",
                content="She barely touched lunch and left most of breakfast.",
                evidence_ids_json="[]",
            ))
            db.commit()
            result = _conversation_context(
                db, person_id="appetite-fts-person",
                caregiver_id="appetite-fts-caregiver", query="appetite", limit=8,
            )
        assert "appetite-lunch-message" in {
            item["id"] for item in result["caregiver_items"]
        }
        assert result["search_mode"] == "postgres_full_text"
    finally:
        _close_postgres_conversation_db(engine, connection, schema)


def test_postgres_lcr_withholds_care_facts_with_pending_correction_reassessment():
    """Canonical facts must not look current while a source correction is unreviewed."""
    engine, connection, schema = _postgres_conversation_db()
    person_id = "fact-reassessment-person-" + uuid.uuid4().hex
    caregiver_id = "fact-reassessment-caregiver-" + uuid.uuid4().hex
    pending_fact_id = "fact-pending-" + uuid.uuid4().hex
    reviewed_fact_id = "fact-reviewed-" + uuid.uuid4().hex
    assertion_id = "assertion-pending-" + uuid.uuid4().hex
    appointment_id = "appointment-pending-" + uuid.uuid4().hex
    action_outcome_id = "action-outcome-pending-" + uuid.uuid4().hex
    decision_id = "decision-pending-" + uuid.uuid4().hex
    decision_outcome_id = "decision-outcome-pending-" + uuid.uuid4().hex
    event_id = "event-pending-" + uuid.uuid4().hex
    evidence_id = "evidence-pending-" + uuid.uuid4().hex
    observation_id = "observation-pending-" + uuid.uuid4().hex
    evidence_review_id = "evidence-review-pending-" + uuid.uuid4().hex
    try:
        connection.exec_driver_sql("""
            CREATE TABLE care_dependency_reassessments (
                id VARCHAR PRIMARY KEY,
                person_id VARCHAR NOT NULL,
                dependent_type VARCHAR NOT NULL,
                dependent_id VARCHAR NOT NULL,
                outcome_status VARCHAR NOT NULL,
                supersedes_id VARCHAR
            )
        """)
        with Session(bind=connection) as db:
            db.add(Person(id=person_id, name="Synthetic correction recipient"))
            db.flush()
            db.add(Caregiver(
                id=caregiver_id, name="Synthetic correction caregiver",
                relationship="family", person_id=person_id,
            ))
            db.flush()
            now = datetime.now(UTC)
            db.add(CareAssertion(
                id=assertion_id, person_id=person_id,
                subject_type="person", subject_id=person_id,
                field="mobility.assistance", asserted_value="Uses walking support",
                source_label="Caregiver report", source_text="Caregiver reported walking support.",
                source_context={}, evidence_ids=[], assertion_status="reported",
                epistemic_state="reported", created_by_caregiver_id=caregiver_id,
                recorded_at=now,
            ))
            db.add(Appointment(
                id=appointment_id, person_id=person_id,
                title="Synthetic follow-up appointment",
                scheduled_at=now + timedelta(days=3), status="scheduled",
                created_by_caregiver_id=caregiver_id,
            ))
            db.add(CareActionOutcome(
                id=action_outcome_id, person_id=person_id,
                action_id="mobility-follow-up", action_type="follow_up",
                outcome_status="completed", notes="Caregiver recorded completion.",
                correction_text=None, evidence_ids=[],
                created_by_caregiver_id=caregiver_id,
            ))
            db.flush()
            db.execute(ConversationSession.metadata.tables["care_decisions"].insert(), {
                "id": decision_id, "person_id": person_id,
                "title": "Mobility support decision",
                "decision_text": "Arrange support for transfers.",
                "decision_status": "recorded", "decided_at": now,
                "recorded_at": now, "context": "Synthetic test decision.",
                "evidence_ids": [], "created_by_caregiver_id": caregiver_id,
                "created_at": now,
            })
            db.execute(ConversationSession.metadata.tables["decision_outcomes"].insert(), {
                "id": decision_outcome_id, "person_id": person_id,
                "decision_id": decision_id, "outcome_status": "achieved",
                "observed_at": now, "description": "Support was arranged.",
                "evidence_ids": [], "is_intended_outcome": True,
                "created_by_caregiver_id": caregiver_id, "created_at": now,
            })
            fact_table = ConversationSession.metadata.tables["care_facts"]
            db.execute(fact_table.insert(), [
                {
                    "id": pending_fact_id, "person_id": person_id,
                    "subject_type": "person", "subject_id": person_id,
                    "fact_type": "mobility", "fact_value": "uses walking support",
                    "epistemic_status": "reported", "recorded_at": now, "created_at": now,
                },
                {
                    "id": reviewed_fact_id, "person_id": person_id,
                    "subject_type": "person", "subject_id": person_id,
                    "fact_type": "mobility", "fact_value": "uses a cane outdoors",
                    "epistemic_status": "reported", "recorded_at": now, "created_at": now,
                },
            ])
            db.execute(text("""
                INSERT INTO care_dependency_reassessments
                    (id, person_id, dependent_type, dependent_id, outcome_status, supersedes_id)
                VALUES
                    (:pending_id, :person_id, 'care_fact', :pending_fact_id, 'review_required', NULL),
                    (:review_required_id, :person_id, 'care_fact', :reviewed_fact_id, 'review_required', NULL),
                    (:reviewed_id, :person_id, 'care_fact', :reviewed_fact_id, 'reviewed_current', :review_required_id),
                    (:assertion_pending_id, :person_id, 'care_assertion', :assertion_id, 'review_required', NULL),
                    (:appointment_pending_id, :person_id, 'appointment', :appointment_id, 'review_required', NULL),
                    (:action_outcome_pending_id, :person_id, 'care_action_outcome', :action_outcome_id, 'review_required', NULL),
                    (:decision_outcome_pending_id, :person_id, 'decision_outcome', :decision_outcome_id, 'review_required', NULL),
                    (:event_pending_id, :person_id, 'care_event', :event_id, 'review_required', NULL),
                    (:evidence_pending_id, :person_id, 'evidence', :evidence_id, 'review_required', NULL),
                    (:observation_pending_id, :person_id, 'evidence_observation', :observation_id, 'review_required', NULL),
                    (:evidence_review_pending_id, :person_id, 'evidence_review_record', :evidence_review_id, 'review_required', NULL)
            """), {
                "pending_id": "pending-" + uuid.uuid4().hex,
                "review_required_id": "review-required-" + uuid.uuid4().hex,
                "reviewed_id": "reviewed-" + uuid.uuid4().hex,
                "person_id": person_id,
                "pending_fact_id": pending_fact_id,
                "reviewed_fact_id": reviewed_fact_id,
                "assertion_pending_id": "pending-" + uuid.uuid4().hex,
                "appointment_pending_id": "pending-" + uuid.uuid4().hex,
                "action_outcome_pending_id": "pending-" + uuid.uuid4().hex,
                "assertion_id": assertion_id,
                "appointment_id": appointment_id,
                "action_outcome_id": action_outcome_id,
                "decision_outcome_pending_id": "pending-" + uuid.uuid4().hex,
                "decision_outcome_id": decision_outcome_id,
                "event_pending_id": "pending-" + uuid.uuid4().hex,
                "evidence_pending_id": "pending-" + uuid.uuid4().hex,
                "observation_pending_id": "pending-" + uuid.uuid4().hex,
                "observation_id": observation_id,
                "evidence_review_pending_id": "pending-" + uuid.uuid4().hex,
                "evidence_review_id": evidence_review_id,
                "event_id": event_id,
                "evidence_id": evidence_id,
            })
            db.add(CareEvent(
                id=event_id, person_id=person_id, event_type="fall_report",
                status="recorded", occurred_at=now, title="Synthetic reported fall",
                description="Synthetic event withheld during correction review.",
                created_by_caregiver_id=caregiver_id,
            ))
            db.execute(ConversationSession.metadata.tables["evidence"].insert(), {
                "id": evidence_id, "person_id": person_id,
                "evidence_status": "active", "epistemic_status": "reported",
            })
            db.flush()
            db.add(EvidenceObservation(
                id=observation_id, person_id=person_id, evidence_id=evidence_id,
                observation_kind="functional_ability", epistemic_status="reported",
                subject_label="Person receiving care", attribute="mobility.assistance",
                value_text="Needs help with transfers",
                source_passage="Needs help with transfers.",
                source_span_start=0, source_span_end=27,
                extraction_method="caregiver_entered", extraction_version="test-v1",
                created_by_caregiver_id=caregiver_id,
            ))
            db.add(EvidenceReviewRecord(
                id=evidence_review_id, person_id=person_id, evidence_id=evidence_id,
                review_type="source_integrity", outcome="accepted",
                rationale="Synthetic test review.",
                criteria=["source_attribution"], policy_version="test-v1",
                source_attribution_snapshot="{}",
                reviewed_by_caregiver_id=caregiver_id,
            ))
            db.flush()
            context = build_lcr_context(db, person_id, limit_per_source=20)
            visible_ids = {
                str(item["id"]) for item in context["sources"]["facts"]["items"]
            }
            assert pending_fact_id not in visible_ids
            assert reviewed_fact_id in visible_ids
            assertion_ids = {
                str(item["id"]) for item in context["sources"]["assertions"]["items"]
            }
            appointment_ids = {
                str(item["id"]) for item in context["sources"]["appointments"]["items"]
            }
            assert assertion_id not in assertion_ids
            assert appointment_id not in appointment_ids
            assert context["sources"]["assertions"]["dependency_review"]["status"] == "review_required"
            assert context["sources"]["appointments"]["dependency_review"]["status"] == "review_required"
            action_outcome_ids = {
                str(item["id"]) for item in context["sources"]["action_outcomes"]["items"]
            }
            assert action_outcome_id not in action_outcome_ids
            assert context["sources"]["action_outcomes"]["dependency_review"]["status"] == "review_required"
            decision_outcome_ids = {
                str(item["id"]) for item in context["sources"]["decision_outcomes"]["items"]
            }
            assert decision_outcome_id not in decision_outcome_ids
            assert context["sources"]["decision_outcomes"]["dependency_review"]["status"] == "review_required"
            event_ids = {str(item["id"]) for item in context["sources"]["events"]["items"]}
            evidence_ids = {str(item["id"]) for item in context["sources"]["evidence"]["items"]}
            assert event_id not in event_ids
            assert evidence_id not in evidence_ids
            assert context["sources"]["events"]["dependency_review"]["status"] == "review_required"
            assert context["sources"]["evidence"]["dependency_review"]["status"] == "review_required"
            observation_ids = {
                str(item["id"]) for item in context["sources"]["evidence_observations"]["items"]
            }
            assert observation_id not in observation_ids
            assert context["sources"]["evidence_observations"]["dependency_review"]["status"] == "review_required"
            evidence_review_ids = {
                str(item["id"]) for item in context["sources"]["evidence_reviews"]["items"]
            }
            assert evidence_review_id not in evidence_review_ids
            assert context["sources"]["evidence_reviews"]["dependency_review"]["status"] == "review_required"
    finally:
        _close_postgres_conversation_db(engine, connection, schema)


def test_unified_lcr_retrieval_surfaces_conflicting_source_independence_reviews(monkeypatch):
    class _NoDependencyReviewQuery:
        def filter(self, *args):
            return self

        def order_by(self, *args):
            return self

        def limit(self, *args):
            return self

        def all(self):
            return []

    class _NoDependencyReviewDb:
        def begin_nested(self):
            return nullcontext()

        def query(self, *args):
            return _NoDependencyReviewQuery()

    event = {"id": "event-conflicted-lineage", "evidence_ids": ["evidence-conflict-a", "evidence-conflict-b"]}
    independent = SimpleNamespace(
        id="relationship-independent",
        source_evidence_id="evidence-conflict-a",
        related_evidence_id="evidence-conflict-b",
        relationship_type="corroborates",
        source_independence_status="independent",
        origin_group_key=None,
    )
    shared = SimpleNamespace(
        id="relationship-shared",
        source_evidence_id="evidence-conflict-b",
        related_evidence_id="evidence-conflict-a",
        relationship_type="forwarded_from",
        source_independence_status="shared_origin",
        origin_group_key="same-forwarded-source",
    )
    monkeypatch.setattr(
        "app.services.lcr_context.load_evidence_lineage_scope",
        lambda *args, **kwargs: {
            "evidence_rows": [
                SimpleNamespace(id="evidence-conflict-a", type="note", parent_evidence_id=None, original_source_reference=None),
                SimpleNamespace(id="evidence-conflict-b", type="note", parent_evidence_id=None, original_source_reference=None),
            ],
            "relationships": [independent, shared],
            "has_more": False,
            "truncated": False,
        },
    )
    context = {"sources": {"events": {"items": [event]}}}

    _attach_lcr_source_lineage(_NoDependencyReviewDb(), context, "person-1")

    lineage = context["evidence_lineage"]
    assert lineage["status"] == "review_required"
    assert lineage["review_required"] is True
    assert lineage["independence_conflict_evidence_ids"] == [
        "evidence-conflict-a", "evidence-conflict-b",
    ]
    assert {
        item["independence_status"] for item in event["source_lineage"]
    } == {"independence_conflict"}
    assert not any(
        group["source_independence_status"] == "independent"
        for group in lineage["groups"]
    )
