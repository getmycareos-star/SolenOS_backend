"""Permission-scoped, bounded retrieval shared by LCR-facing workflows.

This module is read-only. It projects existing canonical care-domain tables into a
single response contract; it does not promote assertions, create facts, or mutate
the Living Care Record.
"""
from __future__ import annotations

import hashlib
import logging
import json
import re
from enum import Enum as PyEnum
from datetime import date, datetime, timezone
from functools import lru_cache
from typing import Any
from uuid import UUID

from sqlalchemy import Enum as SAEnum
from sqlalchemy import MetaData, String, Table, and_, case, cast, desc, exists, false, func, inspect, or_, select
from sqlalchemy.orm import Session
from sqlalchemy.exc import SQLAlchemyError

from app.models.care_continuity import CareStateRevision, EvidenceReviewRecord, CareDependencyReassessment
from app.models.care import Evidence
from app.core.evidence_status import RETIRED_EVIDENCE_STATUSES, blocked_by_latest_source_reviews
from app.services.epistemic_contract import assertion_information_status, assertion_is_current_for_intelligence
from app.services.semantic_relationship_evaluation import evaluate_semantic_relationship_candidates
from app.services.evidence_lineage import (
    build_evidence_lineage,
    find_exact_content_duplicate_candidates,
    load_evidence_lineage_scope,
    summarize_evidence_lineage,
)
from app.core.personal_baseline_taxonomy import MONITORING_DIMENSIONS

logger = logging.getLogger(__name__)

# Only caregiver-relevant fields are exposed. Internal storage paths, raw tokens,
# and operational secrets are deliberately excluded.
_LCR_SOURCE_DEPENDENCY_TYPES = {
    "events": "care_event",
    "evidence": "evidence",
    "document_extractions": "document_extraction",
    "evidence_observations": "evidence_observation",
    "evidence_reviews": "evidence_review_record",
    "appointments": "appointment",
    "assertions": "care_assertion",
    "appointment_workspaces": "appointment_workspace_record",
    "decisions": "care_decision",
    "decision_outcomes": "decision_outcome",
    "action_outcomes": "care_action_outcome",
    "claim_assessments": "evidence_claim_assessment",
    "significance_assessments": "significance_assessment",
    "open_loop_records": "open_loop_record",
    "open_loop_intelligence": "open_loop_intelligence",
    "handoffs": "caregiver_handoff",
    "timeline": "care_timeline_entry",
    "daily_intelligence": "daily_intelligence",
    "baselines": "baseline",
    "appointment_workspace_revisions": "appointment_workspace_revision",
    "change_analyses": "care_delta_run",
    "evidence_freshness_assessments": "evidence_freshness_assessment",
    "evidence_completeness_assessments": "evidence_completeness_assessment",
    "contradictions": "contradiction",
    "uncertainty_assessments": "uncertainty_assessment",
    "information_gaps": "information_gap",
    "open_questions": "open_question",
    "facts": "care_fact",
}


SOURCE_SPECS: dict[str, dict[str, Any]] = {
    "living_record": {
        "table": "living_care_records",
        "required": True,
        "fields": ["id", "record_status", "schema_version", "created_at", "updated_at", "created_by_caregiver_id"],
        "order": ["updated_at", "created_at"],
    },
    "events": {
        "table": "care_events",
        "required": True,
        "fields": ["id", "event_type", "status", "occurred_at", "occurred_at_precision", "occurred_at_timezone", "recorded_at",
                   "title", "description", "location", "evidence_ids", "time_provenance",
                   "location_provenance", "created_by_caregiver_id", "significance_verdict",
                   "attention_candidate", "follow_up_candidate", "situation_id"],
        "order": ["occurred_at", "recorded_at", "created_at"],
    },
    "evidence": {
        "table": "evidence",
        "required": True,
        "fields": [
            "id", "type", "evidence_kind", "epistemic_status", "source_text", "uploaded_at",
            "uploaded_by_caregiver_id", "time_provenance", "location", "evidence_status",
            "source_type", "source_span_start", "source_span_end", "original_author",
            "reported_by_label", "reported_by_caregiver_id", "collected_by_caregiver_id",
            "collected_at", "occurred_at", "occurred_at_precision", "occurred_at_timezone", "origin_channel",
            "original_source_reference", "parent_evidence_id", "source_text_sha256",
            "ingested_at", "reported_at", "collection_method", "origin_device_ref",
            "transfer_source", "transfer_reference",
        ],
        "order": ["uploaded_at", "created_at"],
    },
    "evidence_reviews": {
        "table": "evidence_review_records",
        "required": False,
        "fields": [
            "id", "evidence_id", "review_type", "outcome", "rationale", "criteria",
            "policy_version", "source_attribution_snapshot", "reviewed_by_caregiver_id", "created_at",
        ],
        "order": ["created_at"],
    },
    "claim_assessments": {
        "table": "evidence_claim_assessments",
        "required": False,
        "fields": [
            "id", "claim_id", "claim_version", "status", "rationale", "policy_version",
            "evidence_links", "dependency_snapshot", "reviewed_by_caregiver_id", "supersedes_assessment_id",
            "superseded_by_claim_id", "created_at",
        ],
        "order": ["created_at"],
    },
    "significance_assessments": {
        "table": "significance_assessments",
        "required": False,
        "fields": [
            "id", "subject_type", "subject_id", "target_type", "target_id",
            "verdict", "evidence_status", "significance_confidence", "evidence_confidence",
            "dimensions", "possible_context", "reporters", "attention_candidate",
            "follow_up_candidate", "explanation", "evidence_ids", "created_at",
            "is_active", "version", "algorithm_version", "evidence_fingerprint",
            "source_snapshot", "reassessment_reason",
        ],
        "order": ["created_at"],
    },
    "dependency_reassessments": {
        "table": "care_dependency_reassessments",
        "required": False,
        "fields": [
            "id", "correction_id", "changed_record_type", "changed_record_id",
            "dependent_type", "dependent_id", "consumer_kind", "outcome_status",
            "supersedes_id", "review_rationale", "reason_code", "created_at",
        ],
        "order": ["created_at"],
    },
    "evidence_freshness_assessments": {
        "table": "evidence_freshness_assessments",
        "required": False,
        "fields": [
            "id", "evidence_id", "policy_id", "policy_version", "freshness_status",
            "source_time", "source_time_kind", "assessed_at", "age_days", "rationale",
            "assessed_by_caregiver_id",
        ],
        "order": ["assessed_at"],
    },
    "evidence_freshness_policies": {
        "table": "evidence_freshness_policies",
        "required": False,
        "fields": [
            "id", "domain_key", "policy_version", "max_age_days", "historical_after_days",
            "rationale", "created_by_caregiver_id", "created_at",
        ],
        "order": ["created_at"],
    },
    "evidence_completeness_policies": {
        "table": "evidence_completeness_policies",
        "required": False,
        "fields": [
            "id", "domain_key", "purpose_key", "policy_version", "required_fields",
            "rationale", "created_by_caregiver_id", "created_at",
        ],
        "order": ["created_at"],
    },
    "evidence_completeness_assessments": {
        "table": "evidence_completeness_assessments",
        "required": False,
        "fields": [
            "id", "policy_id", "policy_version", "subject_type", "subject_id",
            "assessment_status", "required_fields", "satisfied_fields", "missing_fields",
            "field_evidence_json", "evidence_ids", "rationale", "assessment_basis",
            "semantic_sufficiency", "assessed_by_caregiver_id", "assessed_at",
        ],
        "order": ["assessed_at"],
    },
    "evidence_observations": {
        "table": "evidence_observations",
        "required": False,
        "fields": ["id", "person_id", "evidence_id", "supersedes_observation_id", "correction_rationale",
                   "observation_kind", "epistemic_status", "subject_label", "attribute", "value_text",
                   "normalized_value", "units", "context", "occurred_at", "occurred_at_precision", "occurred_at_timezone", "observed_at", "reported_at",
                   "observer_label", "observer_caregiver_id", "observation_method", "source_passage",
                   "source_span_start", "source_span_end", "negated", "hedge_marker", "ambiguity_note",
                   "extraction_method", "extraction_version", "extraction_run_id",
                   "created_by_caregiver_id", "recorded_at"],
        # Prefer recording order so a recent correction is not hidden behind
        # an older event-time value in a bounded source projection.
        "order": ["recorded_at", "created_at", "occurred_at"],
    },
    "facts": {
        "table": "care_facts",
        "required": True,
        "fields": ["id", "subject_type", "subject_id", "fact_type", "fact_value", "epistemic_status",
                   "effective_at", "recorded_at", "created_at", "superseded_by_fact_id",
                   "created_by_caregiver_id", "review_notes"],
        "order": ["recorded_at", "created_at", "effective_at"],
    },
    "document_extractions": {
        "table": "capture_analyses",
        "required": False,
        "fields": ["id", "source_evidence_id", "source_event_id", "source_text", "extraction_status", "created_at", "caregiver_id", "candidates"],
        "order": ["created_at"],
    },
    "assertions": {
        "table": "care_assertions",
        "required": True,
        "fields": ["id", "subject_type", "subject_id", "field", "assertion_kind", "asserted_value",
                   "source_event_id", "source_label", "source_text", "source_context", "source_conversation_id",
                   "source_message_id", "source_proposal_id", "event_time_text", "evidence_ids",
                   "epistemic_state", "assertion_status", "observed_at", "review_after_days",
                   "created_by_caregiver_id", "updated_by_caregiver_id", "recorded_at"],
        "order": ["recorded_at", "created_at"],
    },
    "decisions": {
        "table": "care_decisions",
        "required": True,
        "fields": ["id", "title", "decision_text", "decision_status", "decided_at", "context",
                   "evidence_ids", "created_at", "created_by_caregiver_id"],
        "order": ["decided_at", "created_at"],
    },
    "decision_outcomes": {
        "table": "decision_outcomes",
        "required": False,
        "fields": ["id", "decision_id", "outcome_status", "observed_at", "description",
                   "evidence_ids", "source_event_ids", "is_intended_outcome", "created_at"],
        "order": ["observed_at", "created_at"],
    },
    "action_outcomes": {
        "table": "care_action_outcomes",
        "required": False,
        "fields": ["id", "action_id", "action_type", "outcome_status", "notes",
                   "correction_text", "evidence_ids", "created_by_caregiver_id", "created_at"],
        "order": ["created_at"],
    },
    "care_state_revisions": {
        "table": "care_state_revisions",
        "required": False,
        "fields": ["id", "target_type", "target_id", "revision_number", "change_kind",
                   "before_state", "after_state", "evidence_ids",
                   "changed_by_caregiver_id", "changed_at"],
        "order": ["changed_at"],
    },
    "baselines": {
        "table": "baselines",
        "required": False,
        "fields": [
            "id", "subject_type", "subject_id", "baseline_type",
            "window_start", "window_end", "event_count", "frequency_per_period",
            "state_value", "confidence", "is_stable", "observation_density",
            "coverage_status", "history_completeness", "analysis_version",
            "documentation_bias_flag", "evidence_ids", "superseded_by_baseline_id",
            "is_active", "created_at", "updated_at",
        ],
        "order": ["created_at"],
    },
    "change_analyses": {
        "table": "care_delta_runs",
        "required": False,
        "fields": ["id", "source", "event_date", "source_event_id", "evidence_ids",
                   "delta_json", "model_name", "created_by_caregiver_id", "created_at"],
        "order": ["created_at"],
    },
    "open_loop_events": {
        "table": "open_loop_events",
        "required": False,
        "fields": ["id", "loop_id", "event_type", "before_state",
                   "after_state", "evidence", "actor", "created_at"],
        "order": ["created_at"],
    },
    "open_loop_occurrences": {
        "table": "open_loop_occurrences",
        "required": False,
        "fields": ["id", "loop_id", "source_type", "source_id",
                   "evidence", "occurred_at", "created_at"],
        "order": ["occurred_at", "created_at"],
    },
    "open_loop_dependencies": {
        "table": "open_loop_dependencies",
        "required": False,
        "fields": ["id", "prerequisite_id", "dependent_id", "mandatory", "created_at", "removed_at"],
        "order": ["created_at"],
    },
    "handoffs": {
        "table": "caregiver_handoffs",
        "required": False,
        "fields": [
            "id", "from_caregiver_id", "to_caregiver_id", "person_id",
            "responsibility_type", "scope", "timestamp", "effective_time",
            "context", "acceptance_status", "acceptance_evidence",
            "accepted_by_caregiver_id", "accepted_at", "rejection_reason",
            "failure_reason", "failed_by_caregiver_id", "failed_at",
            "rejected_by_caregiver_id", "rejected_at", "completion_evidence",
            "completed_by_caregiver_id", "completed_at", "is_completed",
            "provenance", "created_at",
        ],
        "order": ["timestamp", "effective_time", "created_at"],
    },
    "daily_intelligence": {
        "table": "daily_intelligence",
        "required": False,
        "fields": [
            "id", "intelligence_date", "overdue_items", "upcoming_items",
            "active_windows", "expired_windows", "daily_summary",
            "source_event_ids", "source_appointment_ids", "source_care_window_ids",
            "source_revision_vector", "generated_at",
        ],
        "order": ["intelligence_date", "generated_at"],
    },
    "timeline": {
        "table": "care_timeline_entries",
        "required": False,
        "fields": ["id", "source_type", "source_id", "entry_type", "title", "summary",
                   "occurred_at", "evidence_ids", "epistemic_status", "is_projection", "created_at"],
        "order": ["occurred_at", "created_at"],
    },
    "contradictions": {
        "table": "contradictions",
        "required": False,
        "fields": [
            "id", "person_id", "subject_type", "subject_id", "field", "description",
            "event_id", "context_key", "effective_from", "effective_to",
            "matching_candidate_ids", "evidence_ids", "source_assertion_ids",
            "resolution_status", "resolution_notes", "resolution_scope",
            "unresolved_remainder", "resolved_at", "resolved_by_caregiver_id",
            "created_at", "updated_at",
        ],
        "order": ["updated_at", "created_at"],
    },
    "contradiction_resolution_events": {
        "table": "contradiction_resolution_events",
        "required": False,
        "fields": [
            "id", "contradiction_id", "person_id", "actor_caregiver_id",
            "previous_status", "new_status", "rationale", "resolution_scope",
            "unresolved_remainder", "evidence_ids", "created_at",
        ],
        "order": ["created_at"],
    },
    "uncertainties": {
        "table": "care_uncertainties",
        "required": False,
        "fields": ["id", "care_record_id", "target_type", "target_id", "question", "uncertainty_type",
                   "status", "source_ids", "created_by_caregiver_id", "created_at", "resolved_at"],
        "order": ["created_at"],
    },
    "uncertainty_assessments": {
        "table": "uncertainty_assessments",
        "required": False,
        "fields": ["id", "subject_type", "subject_id", "field", "epistemic_state", "confidence",
                   "known_value", "gap_reason", "context", "evidence_ids", "temporal_precision",
                   "assessed_at", "assessed_by_caregiver_id", "superseded_by_assessment_id", "is_active"],
        "order": ["assessed_at"],
    },
    "missing_information": {
        "table": "care_missing_information",
        "required": False,
        "fields": ["id", "care_record_id", "topic", "description", "priority", "status", "created_at", "resolved_at"],
        "order": ["created_at"],
    },
    "open_questions": {
        "table": "open_questions",
        "required": False,
        "fields": [
            "id", "question", "subject_type", "subject_id", "claim_id",
            "intended_answerer_role", "intended_answerer_label", "necessity",
            "necessity_rationale", "status", "priority", "evidence_ids", "context",
            "asked_at", "answered_at", "answer", "answer_provenance",
            "answered_by_caregiver_id", "closed_at", "closed_reason",
            "created_by_caregiver_id", "updated_at",
        ],
        "order": ["asked_at"],
    },
    "open_question_answer_events": {
        "table": "open_question_answer_events",
        "required": False,
        "fields": [
            "id", "question_id", "answer", "answer_provenance", "evidence_ids",
            "answer_version", "answered_by_caregiver_id", "created_at",
        ],
        "order": ["created_at"],
    },
    "open_question_review_events": {
        "table": "open_question_review_events",
        "required": False,
        "fields": [
            "id", "question_id", "answer_event_id", "answer_version",
            "decision", "rationale", "reviewer_caregiver_id",
            "claim_assessment_id", "resulting_claim_id", "created_at",
        ],
        "order": ["created_at"],
    },
    "open_loop_records": {
        "table": "open_loop_records",
        "required": False,
        "fields": [
            "id", "loop_type", "title", "description", "status", "outcome_status", "source_type", "source_id",
            "assigned_caregiver_id", "owner_role", "owner_label", "uncertainty", "missing_information", "options",
            "dependency_blocked", "dependency_review_required",
            "request_text", "recipient_label", "requested_at", "last_contact_at",
            "verification_rule", "deadline_at", "deadline_source", "deadline_timezone",
            "consequence_of_delay", "priority", "priority_reasons", "deferred_reason",
            "review_at", "inactive_since", "closure_result", "closed_at",
            "cancellation_reason", "recurrence_of_id", "created_at", "updated_at", "version",
        ],
        "order": ["updated_at", "created_at"],
    },
    "open_loop_intelligence": {
        "table": "open_loop_intelligence",
        "required": False,
        "fields": [
            "id", "loop_id", "task_statement", "context_note", "context_refs",
            "expectations", "owner_caregiver_id", "due_at", "revision",
            "created_at", "updated_at",
        ],
        "order": ["updated_at", "created_at"],
    },
    "information_gaps": {
        "table": "information_gaps",
        "required": False,
        "fields": ["id", "subject_type", "subject_id", "field", "epistemic_state", "gap_reason", "priority", "lifecycle_status", "description", "expected_by", "resolution_date", "resolution_notes", "evidence_ids", "created_at", "updated_at", "created_by_caregiver_id"],
        "order": ["created_at"],
    },
    "follow_up_links": {
        "table": "care_follow_up_links",
        "required": False,
        "fields": ["id", "source_type", "source_id", "target_type", "target_id", "follow_up_kind", "status", "due_at", "completed_at", "notes", "evidence_ids", "owner_caregiver_id", "created_by_caregiver_id", "created_at"],
        "order": ["created_at"],
    },
    "reconciliations": {
        "table": "care_reconciliation_records",
        "required": False,
        "fields": ["id", "target_type", "target_id", "reconciliation_status", "competing_claim_ids", "evidence_ids", "decision_notes", "reviewed_by_caregiver_id", "reviewed_at", "created_at"],
        "order": ["created_at"],
    },
    "conflicts": {
        "table": "care_conflicts",
        "required": False,
        "fields": ["id", "care_record_id", "conflict_type", "status", "claim_refs", "description",
                   "resolution", "resolved_by_caregiver_id", "created_at", "resolved_at"],
        "order": ["created_at"],
    },
    "provenance": {
        "table": "record_provenance",
        "required": False,
        "fields": ["id", "care_record_id", "source_type", "source_id", "author_caregiver_id",
                   "author_label", "method", "recorded_at", "occurred_at", "effective_from",
                   "effective_to", "reason", "metadata", "created_at"],
        "order": ["recorded_at", "created_at"],
    },
    "caregiver_observations": {
        "table": "caregiver_observations",
        "required": False,
        "fields": ["id", "person_id", "caregiver_id", "observation_content", "observation_type",
                   "event_time", "event_time_precision", "report_time", "observation_context",
                   "location_context", "duration_context", "evidence_ref", "information_visibility",
                   "is_promoted_to_shared", "promoted_at", "promoted_by_caregiver_id", "created_at"],
        "order": ["event_time", "report_time", "created_at"],
    },
    "caregiver_contexts": {
        "table": "caregiver_contexts",
        "required": False,
        "fields": ["id", "person_id", "caregiver_id", "reported_by_caregiver_id",
                   "proximity_category", "observation_window_start", "observation_window_end",
                   "availability_notes", "context_metadata", "effective_start", "effective_end",
                   "created_at"],
        "order": ["created_at"],
    },
    "caregiver_perspectives": {
        "table": "caregiver_perspectives",
        "required": False,
        "fields": ["id", "person_id", "caregiver_id", "claim_type", "claim_content", "context",
                   "timestamp", "evidence_ref", "information_visibility", "is_promoted_to_shared",
                   "promoted_at", "promoted_by_caregiver_id", "created_at"],
        "order": ["timestamp", "created_at"],
    },
    "corrections": {
        "table": "corrections",
        "required": False,
        "fields": ["id", "target_type", "target_id", "original_text", "corrected_text", "reason",
                   "caregiver_id", "created_at", "processing_status", "processing_attempts",
                   "processing_error", "processed_at"],
        "order": ["created_at"],
    },
    "appointments": {
        "table": "appointments",
        "required": False,
        "fields": [
            "id", "title", "status", "scheduled_at", "scheduled_at_timezone",
            "location", "location_type", "provider", "healthcare_org",
            "preparation_notes", "documents_to_bring", "medication_questions",
            "travel_notes", "time_provenance", "location_provenance", "evidence_ids",
            "created_by_caregiver_id", "created_at", "updated_at", "completed_at", "resolved_at",
        ],
        "order": ["scheduled_at", "created_at"],
    },
    "appointment_workspaces": {
        "table": "appointment_workspace_records",
        "required": False,
        "fields": [
            "id", "appointment_id", "status", "version_number", "payload",
            "last_revision_reason", "created_by_caregiver_id", "updated_by_caregiver_id",
            "created_at", "updated_at",
        ],
        "order": ["updated_at", "created_at"],
    },
    "appointment_workspace_revisions": {
        "table": "appointment_workspace_revisions",
        "required": False,
        "fields": [
            "id", "record_id", "revision_number", "payload", "change_reason",
            "changed_by_caregiver_id", "changed_at",
        ],
        "order": ["changed_at"],
    },
}

SEARCH_FIELDS = {
    "living_record": ["record_status"],
    "events": ["event_type", "title", "description"],
    "evidence": ["type", "source_text", "source_type"],
    "evidence_observations": ["observation_kind", "epistemic_status", "subject_label", "attribute", "value_text", "context", "source_passage", "ambiguity_note"],
    "facts": ["subject_type", "fact_type", "fact_value", "review_notes"],
    "assertions": ["subject_type", "field", "asserted_value", "source_label", "source_text", "event_time_text", "assertion_status"],
    "document_extractions": ["source_text", "extraction_status"],
    "decisions": ["title", "decision_text", "context", "decision_status"],
    "decision_outcomes": ["outcome_status", "description"],
    "action_outcomes": ["action_type", "outcome_status", "notes", "correction_text"],
    "care_state_revisions": ["target_type", "change_kind", "before_state", "after_state"],
    "change_analyses": ["source", "delta_json", "model_name"],
    "open_loop_events": ["event_type", "actor"],
    "open_loop_occurrences": ["source_type", "source_id"],
    "handoffs": ["responsibility_type", "scope", "context", "acceptance_status", "acceptance_evidence", "completion_evidence", "failure_reason", "failed_by_caregiver_id", "failed_at", "provenance"],
    "daily_intelligence": ["daily_summary", "overdue_items", "upcoming_items"],
    "timeline": ["entry_type", "title", "summary", "epistemic_status"],
    "uncertainties": ["question", "uncertainty_type", "status"],
    "uncertainty_assessments": ["subject_type", "subject_id", "field", "epistemic_state", "gap_reason", "known_value"],
    "missing_information": ["topic", "description", "priority", "status"],
    "information_gaps": ["subject_type", "field", "description", "epistemic_state", "gap_reason", "priority", "lifecycle_status"],
    "open_questions": ["question", "subject_type", "answer", "answer_provenance", "closed_reason", "intended_answerer_label", "necessity_rationale", "status"],
    "open_question_answer_events": ["answer", "answer_provenance"],
    "open_question_review_events": ["decision", "rationale"],
    "conflicts": ["conflict_type", "description", "resolution", "status"],
    "provenance": ["source_type", "author_label", "method", "reason"],
    "caregiver_observations": ["observation_content", "observation_type", "observation_context", "location_context", "duration_context"],
    "caregiver_contexts": ["availability_notes", "proximity_category", "observation_window_start", "observation_window_end"],
    "caregiver_perspectives": ["claim_type", "claim_content", "context"],
    "corrections": ["target_type", "original_text", "corrected_text", "reason"],
    "open_loop_records": ["loop_type", "title", "description", "status", "request_text", "recipient_label"],
    "open_loop_intelligence": ["task_statement", "context_note", "context_refs", "expectations", "owner_caregiver_id", "due_at", "revision"],
    "appointments": [
        "title", "status", "location", "location_type", "provider", "healthcare_org",
        "preparation_notes", "travel_notes", "time_provenance", "location_provenance",
    ],
    "appointment_workspaces": ["status", "last_revision_reason", "payload"],
    "appointment_workspace_revisions": ["change_reason", "payload"],
}

def _text_search_predicates(table: Table, source_name: str, terms: list[str]):
    """Build safe lexical predicates for reflected text and enum columns.

    PostgreSQL ENUM values do not support ILIKE directly. Cast enum labels to
    VARCHAR before applying the same bounded, parameterized lexical search.
    Non-text, non-enum fields are deliberately excluded.
    """
    predicates = []
    for name in SEARCH_FIELDS.get(source_name, []):
        if name not in table.c:
            continue
        column = table.c[name]
        if isinstance(column.type, SAEnum):
            searchable_column = cast(column, String)
        elif isinstance(column.type, String):
            searchable_column = column
        elif source_name in {"appointment_workspaces", "appointment_workspace_revisions"} and name == "payload":
            searchable_column = cast(column, String)
        else:
            continue
        predicates.extend(
            searchable_column.ilike(f"%{term}%")
            for term in terms
        )
    return predicates


def _apply_text_search_filter(statement, table: Table, source_name: str, terms: list[str], *, include_all_history: bool = False) -> tuple[Any, bool]:
    """Apply lexical search and report whether the source can answer that search.

    Older or partially migrated source tables may not expose any configured
    searchable text columns. Returning every row from such a table for a
    topic-specific question creates unrelated care context and can mislead the
    Companion. Fail closed and disclose the source limitation; explicit
    full-history requests keep their separate, intentional behaviour.
    """
    if not terms or include_all_history:
        return statement, True
    predicates = _text_search_predicates(table, source_name, terms)
    if source_name == "document_extractions" and "extraction_status" in table.c:
        # A failed or still-running scan cannot match the caregiver's topic
        # because its extracted text may be empty. Keep that document visible
        # as an explicit evidence gap instead of making it disappear from LCR.
        predicates.append(
            table.c.extraction_status.in_(
                ("partial", "failed", "pending", "processing", "queued", "running", "unavailable")
            )
        )
    if not predicates:
        return statement.where(false()), False
    return statement.where(or_(*predicates)), True


TEXT_FIELDS = {
    "source_text", "fact_value", "asserted_value", "source_label", "source_span", "description",
    "decision_text", "context", "summary", "title", "question", "answer", "answer_provenance",
    "notes", "correction_text", "original_text", "corrected_text", "before_state", "after_state", "delta_json",
    "closed_reason", "necessity_rationale", "intended_answerer_label", "rationale", "topic", "perspective_text",
    "preparation_notes", "travel_notes",
    "notes", "reason", "review_notes", "resolution",
}
MAX_TEXT_CHARS = 2400
JSON_TEXT_FIELDS = {
    "evidence_ids", "source_ids", "claim_refs", "competing_claim_ids",
    "before_state", "after_state", "delta_json",
    "source_assertion_ids", "matching_candidate_ids", "documents_to_bring", "medication_questions",
    "context", "metadata", "context_payload", "missing_information", "options", "priority_reasons",
}


def _safe_value(value: Any, key: str | None = None) -> Any:
    # SQLAlchemy returns native Python Enum instances for persisted enum
    # columns. Serialize their stable values, not "EnumClass.MEMBER", so
    # status and gap-reason contracts remain consistent across the API.
    if isinstance(value, PyEnum):
        return value.value
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, UUID):
        return str(value)
    if isinstance(value, dict):
        return {str(k): _safe_value(v, str(k)) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_safe_value(v, key) for v in value]
    if isinstance(value, str) and key in JSON_TEXT_FIELDS and len(value) <= MAX_TEXT_CHARS and value.lstrip().startswith(("[", "{")):
        try:
            parsed = json.loads(value)
            if isinstance(parsed, (list, dict)):
                return _safe_value(parsed, key)
        except (TypeError, json.JSONDecodeError):
            pass
    if isinstance(value, str) and key in TEXT_FIELDS:
        # Preserve longer verbatim source quotations for the prompt serializer.
        # The final prompt budget, not an early generic 2,400-character field
        # cap, decides how much of an exact source passage can be carried.
        field_limit = 8000 if key == "source_text" else MAX_TEXT_CHARS
        if len(value) > field_limit:
            return value[:field_limit] + "… [truncated]"
    return value


_CURATED_TERM_EXPANSIONS: dict[str, tuple[str, ...]] = {
    # Preference and wishes are often phrased differently in the question and
    # in the saved assertion. Expand intent terms without dropping topic words.
    "want": ("wants", "wish", "wishes", "preference", "preferences", "prefer", "likes", "values", "goals"),
    "wants": ("want", "wish", "wishes", "preference", "preferences", "prefer", "likes", "values", "goals"),
    "wish": ("wishes", "want", "wants", "preference", "values", "goals"),
    "wishes": ("wish", "want", "wants", "preference", "values", "goals"),
    "prefer": ("preference", "preferences", "like", "likes", "comfort", "routine", "communication"),
    "preference": ("prefer", "likes", "enjoys", "comfort", "routine", "communication"),
    "like": ("likes", "enjoy", "enjoys", "prefer", "preference", "dislike"),
    "likes": ("like", "enjoy", "enjoys", "prefer", "preference", "dislike"),
    "comfortable": ("comfort", "preference", "calm", "routine"),
    "comfort": ("comfortable", "calm", "routine", "preference"),
    "matters": ("value", "values", "important", "wish", "goal", "preference"),
    "important": ("matters", "value", "values", "wish", "goal"),
    "values": ("value", "important", "matters", "wish", "goal"),
    "communicate": ("communication", "communication_preference", "preferences", "routine"),
    "uncertain": ("uncertainty", "unknown", "partial", "unreadable", "missing"),
    "unreadable": ("partial", "ocr", "not_readable"),
    "incomplete": ("partial", "unreadable", "not_processed"),
    "sleep": ("slept", "sleeping", "waking", "awake", "night", "rest"),
    "waking": ("awake", "sleep", "night"),
    "wandering": ("pacing", "walking", "roaming", "leaving"),
    # Preserve common mobility inflections so "walking" retrieves a source
    # sentence that says "walked" (and vice versa).
    "walking": ("walk", "walked"),
    "walked": ("walk", "walking"),
    "walk": ("walking", "walked"),
    "agitation": ("agitated", "distressed", "restless", "upset"),
    # Caregivers commonly say "meds" or "prescription" where a saved
    # report uses "medication". Keep this as explicit lexical expansion;
    # it is not a claim of general semantic understanding.
    "medication": ("medicine", "meds", "prescription", "prescribed", "dose", "tablet", "pill"),
    "medicine": ("medication", "meds", "prescription", "prescribed", "dose", "tablet", "pill"),
    "meds": ("medication", "medicine", "prescription", "prescribed", "dose", "tablet", "pill"),
    "prescription": ("medication", "medicine", "meds", "prescribed", "dose", "tablet", "pill"),
    "prescribed": ("medication", "medicine", "meds", "prescription", "dose", "tablet", "pill"),
    "dose": ("medication", "medicine", "meds", "prescription", "tablet", "pill"),
    "tablet": ("medication", "medicine", "meds", "prescription", "dose", "pill"),
    "pill": ("medication", "medicine", "meds", "prescription", "dose", "tablet"),
    "fall": ("fell", "slipped", "injury"),
    "fell": ("fall", "slipped", "injury"),
    "eating": ("food", "meal", "appetite", "intake"),
    "appetite": ("eating", "food", "meal", "meals", "intake", "breakfast", "lunch", "dinner", "supper"),
    "food": ("eating", "appetite", "meal", "meals", "intake"),
    "meal": ("meals", "food", "eating", "appetite", "intake"),
    "meals": ("meal", "food", "eating", "appetite", "intake"),
    "intake": ("eating", "food", "meal", "appetite", "drinking", "hydration"),
    "drinking": ("fluid", "water", "hydration", "intake"),
    "hydration": ("drinking", "water", "fluid", "fluids"),
    "water": ("drinking", "hydration", "fluid", "fluids"),
    "mobility": ("walking", "walk", "balance", "unsteady", "transfer"),
    "unsteady": ("balance", "walking", "walk", "mobility"),
    "balance": ("unsteady", "walking", "mobility"),
    "falls": ("fall", "fell", "slipped", "stumble"),
    "stumble": ("stumbling", "fall", "fell", "unsteady"),
    "mood": ("upset", "distressed", "anxious", "agitated"),
    "wandering": ("pacing", "roaming", "leaving"),
    "pain": ("hurt", "sore", "discomfort"),
    "breath": ("breathing", "breathless", "dyspnea"),
    "breathing": ("breath", "breathless", "dyspnea"),
    "breathless": ("breath", "breathing", "dyspnea"),
    "dyspnea": ("breath", "breathing", "breathless"),
    "confusion": ("confused", "disoriented", "memory"),
    "confused": ("confusion", "disoriented", "memory"),
    "worse": ("worsening", "deteriorated", "declined"),
    "rest": ("sleep", "waking", "night"),
    "restless": ("sleep", "waking", "night", "agitation"),
}


_SEARCH_STOPWORDS = {
    "what", "when", "where", "which", "who", "why", "how", "did", "does", "was", "were",
    "the", "and", "for", "with", "from", "about", "that", "this", "have", "has", "had",
    "last", "past", "week", "month", "year", "today", "yesterday", "days", "day",
    "since", "before", "after", "between", "then", "there", "their", "them", "please",
    "her", "his", "our", "your", "been", "getting", "over", "into",
    "journey", "complete", "full", "whole", "timeline", "overview", "everything",
    "give", "tell", "show", "summarize", "summary", "history", "care",
    # Generic temporal-question verbs describe the requested operation, not a
    # care topic. Keeping them as lexical predicates makes questions such as
    # "What happened last week?" miss every record unless its text literally
    # contains "happened".
    "happened", "happen", "occurred", "occur", "event", "events",
    "changed", "change", "changes", "anything",
    # Generic requests to understand or inspect the saved record are intent
    # framing, not topic terms. Treat them as broad retrieval so they do not
    # suppress historical records whose source text uses different wording.
    "understand", "understanding", "information", "saved", "save", "record", "recorded",
    "records", "reported", "reporting", "help", "me", "you",
    # Phase 4 intent words should not become false lexical requirements.
    "recent", "recently", "often", "frequency", "pattern", "patterns",
    "recurring", "repeated", "repeatedly", "trend", "trends", "different",
    "new", "unclear", "uncertainty", "sure", "remains", "else", "need", "know",
    "ask", "check", "clarify", "clarification", "family", "caregiver", "carer",
    "carers", "doctor", "nurse", "clinician", "professional", "appointment",
    "visit", "discuss", "make", "keep", "keeps", "happening",
    "should", "would", "could", "might", "must", "shall",
}


_TEMPORAL_RANGE_TOKENS = {
    "year", "years", "month", "months", "week", "weeks", "day", "days",
    "one", "two", "three", "four", "five", "six", "seven", "eight",
    "nine", "ten", "eleven", "twelve", "thirteen", "fourteen", "fifteen",
    "sixteen", "seventeen", "eighteen", "nineteen", "twenty",
    # Calendar words and operation verbs express the time filter, not a care
    # topic. Keep them out of lexical predicates once a temporal window exists.
    "jan", "january", "feb", "february", "mar", "march", "apr", "april",
    "may", "jun", "june", "jul", "july", "aug", "august", "sep", "sept",
    "september", "oct", "october", "nov", "november", "dec", "december",
    "correction", "corrections", "processed", "processing",
    "what", "when", "happened", "occurred", "recorded", "reported", "logged",
}


def _query_search_terms(
    query: str | None,
    *,
    temporal_window: dict[str, str] | None = None,
) -> list[str]:
    """Keep date-range words out of lexical matching once a time filter is resolved."""
    direct_terms = list(dict.fromkeys(
        term for term in re.findall(r"[A-Za-z0-9_-]{3,}", (query or "").casefold())
        if term not in _SEARCH_STOPWORDS
    ))[:8]
    if temporal_window:
        direct_terms = [
            term for term in direct_terms
            if term not in _TEMPORAL_RANGE_TOKENS
            and not re.fullmatch(r"20\d{2}(?:-\d{2}-\d{2})?", term)
        ]
    return direct_terms


def _expanded_search_terms(terms: list[str]) -> list[str]:
    terms = [term for term in terms if term not in _SEARCH_STOPWORDS]
    expanded = list(terms)
    for term in terms:
        expanded.extend(_CURATED_TERM_EXPANSIONS.get(term, ()))
        if len(term) > 4 and term.endswith("ies"):
            expanded.append(term[:-3] + "y")
        elif len(term) > 4 and term.endswith("s"):
            expanded.append(term[:-1])
    return list(dict.fromkeys(expanded))[:24]


def _claim_dependency_blockers(
    assertion_statuses: dict[str, str],
    dependency_rows: list[dict[str, Any]],
) -> dict[str, list[str]]:
    """Return terminal source claims that invalidate required dependent claims.

    A dependency edge is stored as dependent claim -> source claim. Explicit
    derivation/requirement edges are conjunctive. Support edges are alternatives:
    a dependent remains supported while at least one declared support source
    remains current. Qualification and supersession edges preserve context or
    replacement lineage; they do not make the newer report depend on the old
    report remaining current.
    """
    terminal = {"rejected", "superseded", "retracted", "withdrawn"}
    required_by_source: dict[str, set[str]] = {}
    support_sources_by_dependent: dict[str, set[str]] = {}
    for row in dependency_rows:
        dependent = str(row.get("claim_id") or "")
        source = str(row.get("depends_on_claim_id") or "")
        relationship = str(row.get("dependency_type") or "").strip().casefold()
        if not dependent or not source or dependent == source:
            continue
        if relationship in {"derived_from", "requires"}:
            required_by_source.setdefault(source, set()).add(dependent)
        elif relationship == "supports":
            support_sources_by_dependent.setdefault(dependent, set()).add(source)

    blockers: dict[str, set[str]] = {
        claim_id: {claim_id}
        for claim_id, status in assertion_statuses.items()
        if str(status or "").strip().casefold() in terminal
    }
    changed = True
    while changed:
        changed = False
        # Any invalid required source invalidates the dependent interpretation.
        for source_id, dependent_ids in required_by_source.items():
            source_blockers = blockers.get(source_id)
            if not source_blockers:
                continue
            for dependent_id in dependent_ids:
                current = blockers.setdefault(dependent_id, set())
                before = len(current)
                current.update(source_blockers)
                changed = changed or len(current) != before

        # Support sources are alternatives, not a requirement that every
        # corroborating source remain live. Block only when all declared
        # support sources have themselves become terminal/non-current.
        for dependent_id, source_ids in support_sources_by_dependent.items():
            if not source_ids or not all(source_id in blockers for source_id in source_ids):
                continue
            current = blockers.setdefault(dependent_id, set())
            before = len(current)
            for source_id in source_ids:
                current.update(blockers[source_id])
            changed = changed or len(current) != before

    return {
        claim_id: sorted(source_ids)
        for claim_id, source_ids in blockers.items()
        if claim_id not in assertion_statuses
        or str(assertion_statuses.get(claim_id) or "").strip().casefold() not in terminal
    }




def _claim_dependency_temporal_staleness(
    assertion_times: dict[str, Any],
    dependency_rows: list[dict[str, Any]],
    revision_times: dict[str, Any] | None = None,
) -> set[str]:
    """Identify claims whose declared upstream lineage changed after the claim."""
    def as_utc(value: Any) -> datetime | None:
        if isinstance(value, str):
            try:
                value = datetime.fromisoformat(value.replace("Z", "+00:00"))
            except ValueError:
                return None
        if not isinstance(value, datetime):
            return None
        return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)

    revision_times = revision_times or {}
    changed_at = {
        str(claim_id): as_utc(revision_times.get(str(claim_id)) or assertion_times.get(str(claim_id)))
        for claim_id in set(assertion_times) | set(revision_times)
    }
    required_edges: list[tuple[str, str]] = []
    support_sources: dict[str, set[str]] = {}
    stale_support_sources: dict[str, set[str]] = {}
    stale: set[str] = set()
    for row in dependency_rows:
        dependent = str(row.get("claim_id") or "")
        upstream = str(row.get("depends_on_claim_id") or "")
        relationship = str(row.get("dependency_type") or "").strip().casefold()
        if not dependent or not upstream or dependent == upstream:
            continue
        if relationship not in {"derived_from", "requires", "supports"}:
            continue
        upstream_time = changed_at.get(upstream)
        dependent_time = changed_at.get(dependent)
        if relationship in {"derived_from", "requires"}:
            required_edges.append((dependent, upstream))
            if upstream_time is not None and dependent_time is not None and upstream_time > dependent_time:
                stale.add(dependent)
        else:
            support_sources.setdefault(dependent, set()).add(upstream)
            if upstream_time is not None and dependent_time is not None and upstream_time > dependent_time:
                stale_support_sources.setdefault(dependent, set()).add(upstream)

    changed = True
    while changed:
        changed = False
        for dependent, upstream in required_edges:
            if upstream in stale and dependent not in stale:
                stale.add(dependent)
                changed = True
        for dependent, sources in support_sources.items():
            if sources and sources.issubset(stale | stale_support_sources.get(dependent, set())) and dependent not in stale:
                stale.add(dependent)
                changed = True
    return stale



def _claim_source_lifecycle(
    assertion_rows: list[dict[str, Any]],
    evidence_rows: list[dict[str, Any]] | None,
    event_rows: list[dict[str, Any]] | None,
    *,
    evidence_schema_ready: bool,
    event_schema_ready: bool,
    message_rows: list[dict[str, Any]] | None = None,
    message_schema_ready: bool = False,
    proposal_rows: list[dict[str, Any]] | None = None,
    proposal_schema_ready: bool = False,
) -> tuple[dict[str, str], dict[str, list[str]]]:
    """Resolve claim source liveness without confusing missing data with invalid data.

    A claim is blocked only when every declared independent source is known
    terminal. Any live source preserves support; missing/unreadable references
    make the result unknown unless another declared source is live.
    """
    def ids(value: Any) -> list[str]:
        if isinstance(value, str):
            try:
                value = json.loads(value)
            except (TypeError, ValueError):
                return []
        if not isinstance(value, (list, tuple, set)):
            return []
        return list(dict.fromkeys(str(v) for v in value if v))

    evidence_by_id = {str(row["id"]): row for row in (evidence_rows or []) if row.get("id") is not None}
    events_by_id = {str(row["id"]): row for row in (event_rows or []) if row.get("id") is not None}
    messages_by_id = {str(row["id"]): row for row in (message_rows or []) if row.get("id") is not None}
    proposals_by_id = {str(row["id"]): row for row in (proposal_rows or []) if row.get("id") is not None}
    terminal_evidence = {"deleted_by_caregiver", "withdrawn", "superseded", "retracted", "archived", "historical", "historical_only"}
    terminal_epistemic = {"withdrawn", "superseded", "retracted"}
    terminal_events = {"invalidated", "superseded", "retracted", "withdrawn", "deleted", "rejected", "unparsed_raw"}
    terminal_assertion_statuses = {"rejected", "superseded", "retracted", "withdrawn"}
    states: dict[str, str] = {}
    blockers: dict[str, list[str]] = {}
    for claim in assertion_rows:
        claim_id = str(claim.get("id") or "")
        if not claim_id:
            continue
        if str(claim.get("assertion_status") or "").casefold() in terminal_assertion_statuses:
            # The claim is historical by its own lifecycle. Missing dependencies
            # must not downgrade it to unknown or make the whole scan partial.
            continue
        evidence_ids = ids(claim.get("evidence_ids"))
        event_id = str(claim.get("source_event_id") or "")
        message_id = str(claim.get("source_message_id") or "")
        conversation_id = str(claim.get("source_conversation_id") or "")
        creator_id = str(claim.get("created_by_caregiver_id") or "")
        proposal_id = str(claim.get("source_proposal_id") or "")
        proposal = proposals_by_id.get(proposal_id) if proposal_id else None
        proposal_evidence_ids = ids(proposal.get("source_evidence_ids_json")) if proposal else []
        proposal_event_ids = ids(proposal.get("source_event_ids_json")) if proposal else []
        proposal_message_id = str(proposal.get("source_message_id") or "") if proposal else ""
        proposal_conversation_id = str(proposal.get("source_conversation_id") or "") if proposal else ""
        if proposal_id and proposal:
            if proposal_evidence_ids:
                evidence_ids = list(dict.fromkeys(evidence_ids + proposal_evidence_ids))
            if proposal_event_ids:
                # Multiple proposal events remain explicit dependencies even
                # when the assertion's singular source_event_id is unset.
                event_id = event_id or ""
            if proposal_message_id:
                if message_id and message_id != proposal_message_id:
                    states[claim_id] = "blocked"
                    blockers[claim_id] = [proposal_id, message_id, proposal_message_id]
                    continue
                message_id = message_id or proposal_message_id
                if conversation_id and conversation_id != proposal_conversation_id:
                    states[claim_id] = "blocked"
                    blockers[claim_id] = [proposal_id, message_id]
                    continue
                conversation_id = conversation_id or proposal_conversation_id
        declared = bool(evidence_ids or event_id or message_id or proposal_id)
        if not declared:
            # A caregiver-authored, accepted report is itself a source record.
            # It can remain a reported claim without a second linked event or
            # document. AI/inferred claims and unattributed claims still need
            # checkable dependencies before they can be considered current.
            self_contained_caregiver_report = (
                str(claim.get("assertion_status") or "").casefold() in {"accepted", "caregiver_reviewed"}
                and str(claim.get("epistemic_state") or "reported").casefold() == "reported"
                and bool(creator_id)
                and bool(str(claim.get("source_label") or "").strip())
                and bool(str(claim.get("source_text") or "").strip())
            )
            states[claim_id] = "current" if self_contained_caregiver_report else "unknown"
            continue
        source_states: list[tuple[str, str]] = []
        if proposal_id:
            proposal_state = "unknown"
            if proposal_schema_ready:
                proposal_state = (
                    "blocked" if proposal is None
                    else "current" if str(proposal.get("status") or "").casefold() == "accepted"
                    else "blocked"
                )
            if proposal is not None:
                proposal_type = str(proposal.get("proposal_type") or "").casefold()
                claim_evidence_ids = ids(claim.get("evidence_ids"))
                if (
                    proposal_type != "appointment_workspace_outcome"
                    and set(proposal_evidence_ids) != set(claim_evidence_ids)
                ):
                    proposal_state = "blocked"
                if event_id and proposal_event_ids and event_id not in proposal_event_ids:
                    proposal_state = "blocked"
            # Proposal acceptance is a required authorization edge, not an
            # alternative source. A still-live original message must not mask
            # a rejected, withdrawn, or missing accepted-proposal record.
            if proposal_state != "current":
                states[claim_id] = proposal_state
                blockers[claim_id] = [proposal_id]
                continue
        if evidence_ids:
            if not evidence_schema_ready:
                source_states.extend((source_id, "unknown") for source_id in evidence_ids)
            else:
                for source_id in evidence_ids:
                    row = evidence_by_id.get(source_id)
                    if row is None:
                        source_states.append((source_id, "unknown"))
                        continue
                    status = str(row.get("evidence_status") or "").casefold()
                    epistemic = str(row.get("epistemic_status") or "").casefold()
                    source_states.append((source_id, "blocked" if status in terminal_evidence or epistemic in terminal_epistemic else "current"))
        if event_id:
            if not event_schema_ready:
                source_states.append((event_id, "unknown"))
            else:
                row = events_by_id.get(event_id)
                if row is None:
                    source_states.append((event_id, "unknown"))
                else:
                    status = str(row.get("status") or "").casefold()
                    source_states.append((event_id, "blocked" if status in terminal_events else "current"))
        for proposal_event_id in proposal_event_ids:
            if proposal_event_id == event_id:
                continue
            if not event_schema_ready:
                source_states.append((proposal_event_id, "unknown"))
            else:
                row = events_by_id.get(proposal_event_id)
                if row is None:
                    source_states.append((proposal_event_id, "unknown"))
                else:
                    status = str(row.get("status") or "").casefold()
                    source_states.append((
                        proposal_event_id,
                        "blocked" if status in terminal_events else "current",
                    ))
        if message_id:
            if not message_schema_ready:
                source_states.append((message_id, "unknown"))
            else:
                row = messages_by_id.get(message_id)
                expected_caregiver_id = (
                    str(proposal.get("caregiver_id") or "")
                    if proposal is not None else creator_id
                )
                if row is None:
                    source_states.append((message_id, "blocked"))
                elif (
                    not conversation_id
                    or str(row.get("session_id") or "") != conversation_id
                    or str(row.get("role") or "").casefold() != "user"
                ):
                    source_states.append((message_id, "blocked"))
                elif not expected_caregiver_id or not str(row.get("caregiver_id") or ""):
                    # A user message without a verifiable caregiver attribution is
                    # not invalid, but it cannot substantiate who reported the claim.
                    # Treat this as unknown rather than silently accepting it.
                    source_states.append((message_id, "unknown"))
                elif str(row.get("caregiver_id")) != expected_caregiver_id:
                    source_states.append((message_id, "blocked"))
                else:
                    source_states.append((message_id, "current"))
        live = [source_id for source_id, state in source_states if state == "current"]
        unknown = [source_id for source_id, state in source_states if state == "unknown"]
        dead = [source_id for source_id, state in source_states if state == "blocked"]
        if unknown:
            # Do not let one surviving source silently mask another declared
            # source whose identity/status could not be verified.
            states[claim_id] = "unknown"
            blockers[claim_id] = unknown
        elif live:
            states[claim_id] = "current"
        else:
            states[claim_id] = "blocked"
            blockers[claim_id] = dead
    return states, blockers


def _claim_dependency_unknowns(
    unknown_source_ids: set[str],
    dependency_rows: list[dict[str, Any]],
    assertion_statuses: dict[str, str],
    blocked_source_ids: set[str] | None = None,
) -> dict[str, list[str]]:
    """Propagate uncheckable required lineage without mislabeling it as invalid."""
    required_by_source: dict[str, set[str]] = {}
    supports_by_dependent: dict[str, set[str]] = {}
    for row in dependency_rows:
        dependent = str(row.get("claim_id") or "")
        source = str(row.get("depends_on_claim_id") or "")
        kind = str(row.get("dependency_type") or "").casefold()
        if not dependent or not source or dependent == source:
            continue
        if kind in {"derived_from", "requires"}:
            required_by_source.setdefault(source, set()).add(dependent)
        elif kind == "supports":
            supports_by_dependent.setdefault(dependent, set()).add(source)
    unknown = {key: {key} for key in unknown_source_ids}
    blocked_source_ids = blocked_source_ids or set()
    changed = True
    while changed:
        changed = False
        for source, dependents in required_by_source.items():
            if source not in unknown:
                continue
            for dependent in dependents:
                if dependent in assertion_statuses and str(assertion_statuses[dependent]).casefold() in {"rejected", "superseded", "retracted", "withdrawn"}:
                    continue
                before = len(unknown.setdefault(dependent, set()))
                unknown[dependent].update(unknown[source])
                changed = changed or len(unknown[dependent]) != before
        for dependent, sources in supports_by_dependent.items():
            # A support set is unresolved when every alternative is either
            # known blocked or unknown, and at least one remains unknown.
            # A blocked + unknown pair is not evidence that the dependent is
            # current merely because the alternatives are not all blocked.
            if (
                not sources
                or not any(source in unknown for source in sources)
                or not all(source in unknown or source in blocked_source_ids for source in sources)
            ):
                continue
            if dependent in assertion_statuses and str(assertion_statuses[dependent]).casefold() in {"rejected", "superseded", "retracted", "withdrawn"}:
                continue
            before = len(unknown.setdefault(dependent, set()))
            for source in sources:
                unknown[dependent].update(unknown[source])
            changed = changed or len(unknown[dependent]) != before
    return {key: sorted(value) for key, value in unknown.items() if key in assertion_statuses and str(assertion_statuses[key]).casefold() not in {"rejected", "superseded", "retracted", "withdrawn"}}

def _information_status(source_name: str, item: dict[str, Any]) -> tuple[str, str]:
    if source_name == "events":
        event_status = str(item.get("status") or "").casefold()
        if item.get("correction_lineage_status") in {"unavailable_schema", "failed"}:
            return (
                "event_currentness_unknown",
                "The correction history for this event could not be checked. Preserve the original report, but do not assume it is the latest account.",
            )
        pending_corrections = item.get("pending_corrections") or []
        linked_corrections = item.get("superseded_by_corrections") or []
        if pending_corrections:
            has_completed_linked_correction = any(
                str(correction.get("processing_status") or "").casefold() == "completed"
                for correction in linked_corrections if isinstance(correction, dict)
            )
            if has_completed_linked_correction:
                return (
                    "historical_event",
                    "A completed correction is linked to this earlier report, and a newer correction is still being processed. Keep the original and both corrections together as history; the latest account is not yet confirmed.",
                )
            return (
                "event_correction_pending",
                "A correction is linked to this report but has not finished processing. The original report remains available; do not treat the correction as the final account yet.",
            )
        if linked_corrections:
            return (
                "historical_event",
                "A caregiver correction is linked to this original event. Keep the original report and correction together as history; do not present the original wording as the current account.",
            )
        if event_status in {"invalidated", "superseded", "retracted", "withdrawn", "deleted"}:
            return (
                "historical_event",
                "This care entry was invalidated, superseded, or withdrawn. Keep it in the history, but do not present it as current care information.",
            )
        if event_status == "unparsed_raw":
            return (
                "unprocessed_capture",
                "This is an unprocessed capture, not an accepted care event. Do not present it as an established event.",
            )
    if source_name == "evidence":
        evidence_status = str(item.get("evidence_status") or "").casefold()
        epistemic_status = str(item.get("epistemic_status") or "").casefold()
        if evidence_status in {"withdrawn", "superseded", "retracted", "archived", "historical", "historical_only"} or epistemic_status in {"retracted", "withdrawn", "superseded"}:
            return (
                "historical_evidence",
                "This source was withdrawn, superseded, or archived. Keep it only to explain the record history; do not treat it as current evidence.",
            )
    if source_name == "evidence_observations":
        evidence_status = str(item.get("evidence_status") or "").casefold()
        review_status = str(item.get("source_status") or "").casefold()
        if review_status == "source_review_blocked":
            return (
                "observation_source_review_blocked",
                "A source review found this document insufficient or contested. Keep the observation for context, but do not use it to support a current wellbeing pattern.",
            )
        if evidence_status in RETIRED_EVIDENCE_STATUSES or review_status in RETIRED_EVIDENCE_STATUSES:
            return (
                "historical_observation_source_retired",
                "The document or source behind this observation has been withdrawn, superseded, or retired. Keep the observation only as history; do not use it as current care evidence.",
            )
        if evidence_status in {"missing_source", "source_status_unknown"} or review_status in {"missing_source", "source_status_unknown"}:
            return (
                "observation_source_currentness_unknown",
                "The original source could not be confirmed. Do not rely on this structured observation as current evidence until its source is checked.",
            )
        if item.get("superseded_by_observation_ids"):
            return (
                "historical_observation",
                "A later structured observation superseded this version. Preserve the original wording and correction link, but do not present this version as current.",
            )
        if str(item.get("epistemic_status") or "").casefold() in {"retracted", "withdrawn", "superseded"}:
            return (
                "historical_observation",
                "This structured observation was withdrawn or superseded. Keep it only as part of the source history.",
            )
    if source_name == "corrections":
        processing_status = str(item.get("processing_status") or "legacy_unverified").casefold()
        correction_status = (
            "caregiver_correction_applied" if processing_status == "completed"
            else "caregiver_correction_processing_failed" if processing_status == "failed"
            else "caregiver_correction_pending"
        )
        return (
            correction_status,
            "This is a caregiver-submitted correction. Preserve the original wording, corrected wording, reason, and target record together. A correction records what the caregiver is correcting; it is not independent verification of the corrected statement.",
        )
    if source_name == "evidence_reviews":
        review_type = str(item.get("review_type") or "unknown").casefold()
        outcome = str(item.get("outcome") or "undetermined").casefold()
        return (
            f"evidence_review_{review_type}_{outcome}",
            "This is a caregiver-authored review of source quality or context. It does not independently verify a care fact or clinical instruction.",
        )
    if source_name == "assertions":
        assertion_status = str(item.get("assertion_status") or "").casefold()
        if assertion_status in {"rejected", "superseded", "retracted", "withdrawn"}:
            return assertion_information_status(item.get("epistemic_state"), item.get("assertion_status"))
        dependency_state = str(item.get("dependency_currentness") or "").casefold()
        if dependency_state == "blocked":
            return ("dependent_assertion_not_current", "This claim relies on source material that has been withdrawn, superseded, or invalidated. Preserve it as history; do not use it as a current-care statement.")
        if dependency_state == "unknown":
            return ("assertion_dependency_currentness_unknown", "The claim's source records or dependency lineage could not be fully checked. Preserve it, but do not present it as current until its sources are reviewed.")
    if source_name == "claim_assessments":
        dependency_state = str(item.get("dependency_currentness") or "").casefold()
        if dependency_state == "blocked":
            return (
                "claim_assessment_dependency_blocked",
                "This assessment belongs to a care statement that relies on a source later withdrawn, rejected, or replaced. The assessment is preserved as history, but it must not be treated as a current support decision until the dependency is reviewed.",
            )
        if dependency_state == "unknown":
            return (
                "claim_assessment_dependency_unknown",
                "The source relationships for this assessed care statement could not be checked. Preserve the assessment, but do not treat it as current.",
            )
        status = str(item.get("status") or "unassessed").casefold()
        return (
            f"claim_assessment_{status}",
            "This is the latest retrieved human claim-assessment status, not an independent clinical verification. Preserve its rationale, evidence links, and version.",
        )
    if source_name == "evidence_freshness_policies":
        return (
            "evidence_freshness_policy_defined",
            "This is an explicitly recorded caregiver-selected freshness policy. Its thresholds are policy boundaries, not clinical guidance or proof that a source is accurate.",
        )
    if source_name == "evidence_completeness_policies":
        return (
            "evidence_completeness_policy_defined",
            "This is a purpose-specific checklist for linked-source coverage. It does not establish semantic sufficiency or clinical completeness.",
        )
    if source_name == "evidence_freshness_assessments":
        status = str(item.get("freshness_status") or "undetermined").casefold()
        return (
            f"evidence_freshness_{status}",
            "Freshness is assessed only against the explicitly named policy and source-time basis; it does not establish factual accuracy.",
        )
    if source_name == "evidence_completeness_assessments":
        status = str(item.get("assessment_status") or "undetermined").casefold()
        sufficiency = str(item.get("semantic_sufficiency") or "not_automatically_verified").casefold()
        return (
            f"evidence_completeness_{status}",
            f"Completeness describes linked-field coverage only; semantic sufficiency is {sufficiency}. Do not treat linked-field coverage as proof that a care decision is adequately supported.",
        )
    if source_name == "care_state_revisions":
        return (
            "care_state_revision_history",
            "This is a saved change to a care-record entry. It shows how the record changed, not that the person's real-world condition changed. Preserve the before-and-after details, change time, and linked evidence.",
        )
    if source_name == "change_analyses":
        return (
            "recorded_change_analysis",
            "This is a previously saved analysis of care information, not an independently verified fact or diagnosis. Preserve its source event, supporting evidence, and model label; do not treat it as proof that a real-world change occurred.",
        )
    if source_name == "facts" and (
        item.get("superseded_by_fact_id")
        or str(item.get("epistemic_status") or "").casefold() in {"retracted", "withdrawn", "superseded"}
    ):
        return (
            "historical_fact",
            "This fact was replaced or withdrawn. Keep it in the history, but do not present it as current.",
        )
    if source_name == "assertions":
        dependency_state = str(item.get("dependency_currentness") or "").casefold()
        if dependency_state == "blocked":
            return (
                "dependent_assertion_not_current",
                "A care statement this report relies on was later withdrawn, rejected, or replaced. Keep this statement in the history, but do not present it as current until its source relationship is reviewed.",
            )
        if dependency_state == "unknown":
            return (
                "assertion_dependency_currentness_unknown",
                "The source relationships for this care statement could not be checked. Preserve the report, but do not assume it is current.",
            )
        return assertion_information_status(item.get("epistemic_state"), item.get("assertion_status"))
    if source_name == "appointment_workspaces":
        freshness = item.get("source_freshness") if isinstance(item.get("source_freshness"), dict) else {}
        freshness_status = str(freshness.get("status") or "unknown")
        if freshness_status == "stale":
            return (
                "appointment_workspace_stale",
                "This caregiver-authored appointment workspace was saved before a later care-record change. Keep it as historical context, but do not present it as the current appointment plan without review. Notes about what a clinician said are caregiver-recorded and not independently verified.",
            )
        if freshness_status != "current":
            return (
                "appointment_workspace_currentness_unknown",
                "This caregiver-authored appointment workspace is saved separately from the Living Care Record, and its currentness could not be confirmed. Treat it as historical context until reviewed.",
            )
        return (
            "appointment_workspace_caregiver_notes",
            "This is a caregiver-authored appointment workspace, saved separately from the Living Care Record. It may contain caregiver reports and notes about what a healthcare professional said; those statements are not independently verified. Preserve the saved status, version, and the payload's epistemic boundary.",
        )
    if source_name == "appointment_workspace_revisions":
        return (
            "appointment_workspace_revision_history",
            "This is a prior saved version of caregiver-authored appointment notes. It is historical context, not the current appointment plan or a verified care fact. Compare it with the latest workspace version before describing what is current.",
        )
    if source_name == "document_extractions":
        extraction_status = str(item.get("extraction_status") or "unknown").casefold()
        metadata = item.get("extraction_metadata") if isinstance(item.get("extraction_metadata"), dict) else {}
        if extraction_status == "failed":
            return (
                "document_extraction_failed",
                "The document is saved, but text extraction failed. No care details can be established from this extraction.",
            )
        if extraction_status in {"pending", "processing", "queued", "running"}:
            return (
                "document_extraction_pending",
                "The document is saved, but text extraction has not finished. Its care details are not yet available; do not treat the missing text as an empty document.",
            )
        if extraction_status in {"unavailable", "unknown", "not_started"}:
            return (
                "document_extraction_unavailable",
                "The document is saved, but an extraction result is not available. Do not treat the missing text as evidence that the document contains no care information.",
            )
        if metadata.get("binary_integrity_verified") is False:
            integrity_limit = (
                "The saved original file could not be matched to the extracted text. "
                "Treat this text as unverified and do not rely on it as a complete source."
            )
            unreadable_pages = metadata.get("unreadable_page_numbers") or []
            unprocessed_pages = metadata.get("unprocessed_page_numbers") or []
            if unreadable_pages:
                integrity_limit += " Unreadable pages: " + ", ".join(
                    str(page) for page in unreadable_pages
                ) + "."
            if unprocessed_pages:
                integrity_limit += " Unprocessed pages: " + ", ".join(
                    str(page) for page in unprocessed_pages
                ) + "."
            if metadata.get("page_count_verified") is False:
                integrity_limit += " The original PDF page total is also unverified."
            return ("document_source_integrity_unverified", integrity_limit)
        if metadata.get("source_text_integrity_verified") is False:
            return (
                "document_extraction_text_integrity_unverified",
                "The saved extracted text does not match its recorded checksum. Do not rely on this text until it is checked again against the original file.",
            )
        if metadata.get("page_count_verified") is False:
            return (
                "document_page_count_unverified",
                "The original PDF page total has not been verified against the saved file. Treat its extracted text as incomplete and unreviewed; do not assume every page was read.",
            )
        unreadable = metadata.get("unreadable_page_numbers") or []
        unprocessed = metadata.get("unprocessed_page_numbers") or []
        # Older persisted rows may retain an "available" status even though
        # page-level metadata proves that one or more pages were never read.
        # The explicit page evidence takes precedence over the aggregate status.
        if extraction_status == "partial" or unreadable or unprocessed:
            page_gaps = []
            if unreadable:
                page_gaps.append("Unreadable pages: " + ", ".join(str(page) for page in unreadable) + ".")
            if unprocessed:
                page_gaps.append("Pages not yet processed: " + ", ".join(str(page) for page in unprocessed) + ".")
            detail = "Only part of this document could be read. Unreadable or unprocessed pages remain unknown; do not treat this extraction as the complete document."
            if page_gaps:
                detail += " " + " ".join(page_gaps)
            return ("document_extraction_partial", detail)
        interpretation_status = str(metadata.get("interpretation_status") or "").casefold()
        if interpretation_status == "partial":
            return (
                "document_interpretation_partial",
                "The document text is available, but automated review did not finish across the full document. Treat any suggested details as incomplete and unreviewed.",
            )
        if interpretation_status == "failed":
            return (
                "document_interpretation_failed",
                "The document text is available, but automated interpretation failed. The original text remains source material and no AI interpretation should be treated as established.",
            )
        return (
            "document_extracted_unreviewed",
            "Extracted document text is source material, not a verified care fact or accepted LCR assertion.",
        )
    epistemic = item.get("epistemic_status") or item.get("epistemic_state")
    if epistemic:
        status = str(epistemic).casefold()
        if status in {"unknown", "uncertain", "unresolved", "needs_clarification", "missing"}:
            return status, "This record explicitly carries uncertainty; do not promote it to an established fact."
        return f"epistemic_{status}", "Preserve the recorded epistemic status; it is not upgraded by retrieval."
    for key in ("evidence_status", "record_status", "decision_status", "status"):
        if item.get(key) is not None:
            return f"recorded_{str(item[key]).casefold()}", "This is the stored workflow status, not an independent truth judgment."
    return "recorded_status_unspecified", "No explicit epistemic status was stored for this record."


def _exact_source_passages(
    source_text: str,
    terms: list[str],
    *,
    max_passages: int = 3,
    passage_chars: int = 1600,
) -> list[dict[str, Any]]:
    """Return verbatim source windows around query matches, never model rewrites."""
    if not source_text or not terms:
        return []
    # casefold() can expand one source character into multiple matching
    # characters (for example, German ß -> ss). Keep an index map so offsets
    # always address the original, caregiver-supplied text rather than the
    # expanded search representation.
    folded_parts: list[str] = []
    folded_to_source: list[int] = []
    for source_index, character in enumerate(source_text):
        folded_character = character.casefold()
        folded_parts.append(folded_character)
        folded_to_source.extend([source_index] * len(folded_character))
    folded = "".join(folded_parts)
    hits: list[tuple[int, int, str]] = []
    for term in dict.fromkeys(terms):
        needle = str(term or "").strip().casefold()
        if len(needle) < 3:
            continue
        cursor = 0
        while cursor < len(folded):
            position = folded.find(needle, cursor)
            if position < 0:
                break
            source_start = folded_to_source[position]
            source_end = folded_to_source[position + len(needle) - 1] + 1
            hits.append((source_start, source_end, needle))
            cursor = position + max(1, len(needle))
    if not hits:
        return []

    clusters: list[dict[str, Any]] = []
    for start, end, term in sorted(hits):
        if clusters and start <= clusters[-1]["end"] + 350:
            clusters[-1]["end"] = max(clusters[-1]["end"], end)
            clusters[-1]["terms"].add(term)
        else:
            clusters.append({"start": start, "end": end, "terms": {term}})

    ranked = sorted(
        clusters,
        key=lambda item: (-len(item["terms"]), item["start"]),
    )[:max(1, max_passages)]
    page_markers = [
        (match.start(), int(match.group(1)), match.group(0))
        for match in re.finditer(
            r"\[\s*Page\s+(\d+)(?:\s+[^\]]*)?\s*\]",
            source_text,
            re.IGNORECASE,
        )
    ]
    passages = []
    for cluster in ranked:
        start = max(0, cluster["start"] - passage_chars // 3)
        end = min(len(source_text), start + passage_chars)
        if end < cluster["end"]:
            end = cluster["end"]
            start = max(0, end - passage_chars)
        passage = {
            "text": source_text[start:end],
            "source_character_start": start,
            "source_character_end": end,
            "matched_terms": sorted(cluster["terms"]),
        }
        source_page = next(
            (marker for marker in reversed(page_markers) if marker[0] <= cluster["start"]),
            None,
        )
        if source_page is not None:
            passage["page_number"] = source_page[1]
            passage["page_label"] = source_page[2]
        passages.append(passage)
    passages.sort(key=lambda item: item["source_character_start"])
    return passages


def _safe_appointment_workspace_payload(value: Any) -> dict[str, Any]:
    """Keep caregiver-authored appointment context bounded and preserve its labels."""
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except (TypeError, json.JSONDecodeError):
            return {}
    if not isinstance(value, dict):
        return {}
    text_fields = (
        "visitPurpose", "clinician", "specialty", "visitDate", "location", "attendees",
        "changes", "symptoms", "medicationQuestions", "historyQuestions", "practicalNotes",
        "concernsDiscussed", "caregiverReport", "clinicianFindings", "decisions",
        "instructions", "unanswered", "medicationReconciliation", "pendingResults",
        "familySummary", "reviewStatus",
    )
    result: dict[str, Any] = {}
    for key in text_fields:
        item = value.get(key)
        if isinstance(item, str) and item.strip():
            result[key] = item[:1200]
    for key in ("topConcerns", "documentsToBring", "attachedEvidenceIds", "attached_evidence_ids"):
        items = value.get(key)
        if isinstance(items, list):
            result[key] = [str(item)[:500] for item in items[:25] if isinstance(item, (str, int, float))]
    follow_ups = value.get("followUps", value.get("follow_ups"))
    if isinstance(follow_ups, list):
        result["followUps"] = [
            {
                field: str(item[field])[:500]
                for field in ("action", "owner", "due", "status", "open_loop_id", "reported_done_at")
                if item.get(field) is not None and isinstance(item.get(field), (str, int, float))
            }
            for item in follow_ups[:25]
            if isinstance(item, dict)
        ]
    boundary = value.get("epistemic_boundary")
    if isinstance(boundary, dict):
        result["epistemic_boundary"] = {
            key: _safe_value(boundary[key], key)
            for key in (
                "caregiver_report", "clinician_findings",
                "ai_suggestions_written_as_clinical_facts", "lcr_reconciliation",
            )
            if key in boundary
        }
    return result


def _document_extraction_metadata(
    value: Any,
    source_text: str | None = None,
    original_upload_sha256: str | None = None,
    *,
    upload_check_performed: bool = False,
) -> dict[str, Any]:
    """Expose bounded processing facts and fail closed on incomplete PDF page coverage."""
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except (TypeError, json.JSONDecodeError):
            return {}
    if not isinstance(value, dict):
        return {}
    allowed = (
        "page_count",
        "processed_page_numbers",
        "unreadable_page_numbers",
        "unprocessed_page_numbers",
        "retryable_page_numbers",
        "retry_exhausted_page_numbers",
        "extraction_method",
    )
    metadata = {
        key: _safe_value(value.get(key), key)
        for key in allowed
        if key in value
    }

    mime_type = str(value.get("mime_type") or "").split(";", 1)[0].strip().casefold()
    filename = str(value.get("filename") or "").casefold()
    is_paginated_pdf = mime_type == "application/pdf" or filename.endswith(".pdf")
    page_count = value.get("page_count")
    binary_integrity_verified = bool(
        upload_check_performed
        and original_upload_sha256
        and value.get("binary_sha256") == original_upload_sha256
    )
    page_manifest_verified = (
        not is_paginated_pdf
        or (
            value.get("page_count_source") == "original_binary"
            and isinstance(page_count, int)
            and not isinstance(page_count, bool)
            and 1 <= page_count <= 100
        )
    )
    source_text_digest = hashlib.sha256(str(source_text or "").strip().encode("utf-8")).hexdigest()
    source_text_integrity_verified = bool(
        value.get("source_text_sha256")
        and value.get("source_text_sha256") == source_text_digest
    )
    metadata["original_upload_present"] = bool(original_upload_sha256) if upload_check_performed else None
    metadata["binary_integrity_verified"] = binary_integrity_verified if upload_check_performed else None
    metadata["source_text_integrity_verified"] = source_text_integrity_verified
    metadata["page_count_verified"] = (
        binary_integrity_verified and page_manifest_verified
        if upload_check_performed
        else page_manifest_verified
    )
    if is_paginated_pdf and isinstance(page_count, int) and not isinstance(page_count, bool) and page_count > 0:
        processed = value.get("processed_page_numbers")
        manifest_pages = {
            page for page in processed
            if isinstance(page, int) and not isinstance(page, bool) and page > 0
        } if isinstance(processed, list) else set()
        if source_text is None:
            # Legacy rows may have a page manifest but predate stored page
            # markers in source_text. Preserve that explicit manifest rather
            # than falsely marking every page as missing.
            observed_pages = set(manifest_pages)
        else:
            page_text = (
                source_text.replace("\\r\\n", "\n")
                .replace("\\n", "\n")
                .replace("\\r", "\n")
                .replace("\r\n", "\n")
                .replace("\r", "\n")
            )
            observed_pages = {
                int(match.group(1))
                for match in re.finditer(r"(?m)^\[Page\s+(\d+)(?:\s+OCR)?\]", page_text)
            }
            # When immutable text exists, require both the text and manifest
            # to account for a page; a stale manifest cannot fill a source gap.
            if isinstance(processed, list):
                observed_pages.intersection_update(manifest_pages)
        explicit_unprocessed = value.get("unprocessed_page_numbers")
        unprocessed = {
            page for page in explicit_unprocessed
            if isinstance(explicit_unprocessed, list)
            and isinstance(page, int)
            and not isinstance(page, bool)
            and page > 0
        } if isinstance(explicit_unprocessed, list) else set()
        unprocessed.update(set(range(1, page_count + 1)) - observed_pages)
        if unprocessed:
            metadata["unprocessed_page_numbers"] = sorted(unprocessed)

    intelligence = value.get("document_intelligence")
    if isinstance(intelligence, dict):
        metadata["interpretation_status"] = intelligence.get("status")
        observations = intelligence.get("observations")
        metadata["unreviewed_candidate_count"] = len(observations) if isinstance(observations, list) else 0
    return metadata


def _retrieval_score(item: dict[str, Any], query: str, direct_terms: list[str], expanded_terms: list[str]) -> int:
    """Rank lexical matches by caregiver-relevant fields without implying embeddings.

    The score deliberately remains deterministic and explainable. Titles and
    source narratives carry more weight than incidental metadata; matching all
    query concepts receives a coverage bonus so a record mentioning only one
    common word does not outrank a record that answers the whole question.
    """
    excluded = {"id", "evidence_ids", "candidates"}
    field_weights = {
        "title": 5,
        "question": 5,
        "topic": 4,
        "description": 3,
        "summary": 3,
        "source_text": 3,
        "decision_text": 3,
        "notes": 2,
        "context": 2,
        "fact_value": 3,
        "asserted_value": 3,
        "value_text": 3,
    }
    def searchable_fields(value: Any, parent_key: str = "") -> list[tuple[str, str]]:
        """Flatten descriptive nested fields while excluding identifiers and proposals."""
        fields: list[tuple[str, str]] = []
        if isinstance(value, dict):
            for key, nested in value.items():
                normalized_key = str(key).casefold()
                if (
                    normalized_key in excluded
                    or normalized_key.endswith("_id")
                    or normalized_key.endswith("_ids")
                ):
                    continue
                fields.extend(searchable_fields(nested, normalized_key))
        elif isinstance(value, (list, tuple)):
            for nested in value:
                fields.extend(searchable_fields(nested, parent_key))
        elif value is not None and isinstance(value, (str, int, float, bool)):
            fields.append((parent_key, str(value).casefold()))
        return fields

    fields = searchable_fields(item)
    haystack = " ".join(value for _, value in fields)
    record_terms = set(re.findall(r"[a-z0-9_-]{3,}", haystack))
    direct_present = [term for term in direct_terms if term in record_terms]
    expanded_present = [
        term for term in expanded_terms
        if term not in direct_terms and term in record_terms
    ]
    weighted_hits = sum(
        field_weights.get(key, 1)
        * sum(1 for term in direct_terms if term in set(re.findall(r"[a-z0-9_-]{3,}", value)))
        for key, value in fields
    )
    expansion_hits = sum(
        field_weights.get(key, 1)
        * sum(1 for term in expanded_present if term in set(re.findall(r"[a-z0-9_-]{3,}", value)))
        for key, value in fields
    )
    normalized_query = " ".join(re.findall(r"[a-z0-9_-]{3,}", (query or "").casefold()))
    phrase = 10 if normalized_query and normalized_query in haystack else 0
    coverage = round(6 * len(direct_present) / len(direct_terms)) if direct_terms else 0
    return phrase + weighted_hits + expansion_hits + coverage


@lru_cache(maxsize=16)
def _load_source_schema(bind: Any) -> tuple[frozenset[str], MetaData]:
    """Reflect the care-source schema once per SQLAlchemy engine.

    The API process is restarted after deployment migrations, so the cache is
    naturally refreshed on schema rollout. Keeping inspection out of each request
    avoids repeating database catalog queries and table reflection on hot paths.
    The returned metadata is treated as immutable by callers.
    """
    available_tables = frozenset(inspect(bind).get_table_names())
    metadata = MetaData()
    present = [
        spec["table"]
        for spec in SOURCE_SPECS.values()
        if spec["table"] in available_tables
    ]
    # Source lineage is auxiliary metadata for all LCR-facing workflows. Keep it
    # outside SOURCE_SPECS so its absence does not falsely mark core schema coverage
    # as incomplete on legacy databases.
    if "evidence_source_relationships" in available_tables:
        present.append("evidence_source_relationships")
    # Fact-to-evidence links are a separate canonical relation, not a column on
    # care_facts. Reflect it as auxiliary lineage metadata and enrich only the
    # facts already selected for this person-scoped projection.
    if "care_fact_evidence" in available_tables:
        present.append("care_fact_evidence")
    # Correction relationships are append-only source lineage. Reflect them as
    # auxiliary metadata so an unchanged original event can be marked historical
    # without mutating or deleting the caregiver's original report.
    if "care_record_relationships" in available_tables:
        present.append("care_record_relationships")
    # Caregiver names resolve responsibility ownership labels. The table is
    # auxiliary identity metadata, not an independent care-information source.
    if "caregivers" in available_tables:
        present.append("caregivers")
    # Generic care-record relationship endpoints are validated against their
    # canonical same-person tables before a relationship is exposed as active.
    relationship_endpoint_tables = {
        "care_event": "care_events",
        "event": "care_events",
        "care_assertion": "care_assertions",
        "assertion": "care_assertions",
        "evidence": "evidence",
        "evidence_observation": "evidence_observations",
        "observation": "evidence_observations",
        "situation": "situations",
        "care_fact": "care_facts",
        "fact": "care_facts",
        "care_decision": "care_decisions",
        "decision": "care_decisions",
        "care_decision_outcome": "decision_outcomes",
        "decision_outcome": "decision_outcomes",
        "care_action_outcome": "care_action_outcomes",
        "action_outcome": "care_action_outcomes",
        "change": "changes",
        "open_question": "open_questions",
        "information_gap": "information_gaps",
        "delta_item": "care_delta_items",
        "integrity_finding": "care_integrity_findings",
        "care_uncertainty": "care_uncertainties",
        "uncertainty": "care_uncertainties",
        "care_conflict": "care_conflicts",
        "conflict": "care_conflicts",
        "caregiver_context": "caregiver_contexts",
        "caregiver_perspective": "caregiver_perspectives",
        "caregiver_observation": "caregiver_observations",
        "care_correction": "care_corrections",
        "correction": "care_corrections",
        "record_change_set": "care_record_change_sets",
        "care_record_change_set": "care_record_change_sets",
        "record_change_item": "care_record_change_items",
        "care_record_change_item": "care_record_change_items",
        "record_amendment": "record_amendments",
        "amendment": "record_amendments",
        "care_record_retraction": "care_record_retractions",
        "record_retraction": "care_record_retractions",
        "living_care_record": "living_care_records",
        "living_record": "living_care_records",
        "appointment": "appointments",
        "appointment_workspace": "appointment_workspace_records",
        "handoff_draft": "handoff_drafts",
    }
    present.extend(
        table_name for table_name in relationship_endpoint_tables.values()
        if table_name in available_tables
    )
    # Resolve the authenticated session caregiver to the caregiver_profiles.id
    # used by private observations, perspectives, and context records.
    if "caregiver_profiles" in available_tables:
        present.append("caregiver_profiles")
    # Original upload checksums are required to distinguish verified extracted
    # text from orphaned or mismatched document text. Reflect the upload table
    # even though it is auxiliary to the document-extraction source itself.
    if "evidence_uploads" in available_tables:
        present.append("evidence_uploads")
    # Claim dependency edges are auxiliary lineage. They are reflected here
    # so a source claim's later withdrawal can affect dependent assertions
    # without rewriting either assertion or its append-only assessment history.
    if "evidence_claim_dependencies" in available_tables:
        present.append("evidence_claim_dependencies")
    # Direct Companion source messages are valid provenance for caregiver-
    # authored reports. Reflect both tables together so their person, session,
    # role, and caregiver ownership can be checked during currentness resolution.
    if {"conversation_messages", "conversation_sessions"}.issubset(available_tables):
        present.extend(["conversation_messages", "conversation_sessions"])
    if "ai_output_lcr_proposals" in available_tables:
        present.append("ai_output_lcr_proposals")
    if present:
        metadata.reflect(bind=bind, only=list(dict.fromkeys(present)), resolve_fks=False)
    return available_tables, metadata


def _mark_source_enrichment_partial(
    sources: dict[str, dict[str, Any]],
    source_name: str,
    *,
    error_code: str,
    interpretation_limit: str,
) -> None:
    """Downgrade a source when a required projection join could not be checked.

    A successful base-table read is not a complete LCR projection when a
    required correction/provenance join fails. Keep already retrieved rows for
    review, but never advertise their enriched projection as complete.
    """
    source = sources.get(source_name)
    if not isinstance(source, dict):
        return
    source.update({
        "status": "partial",
        "candidate_scan_complete": False,
        "returned_history_complete": False,
        "enrichment_status": "failed",
        "error_code": error_code,
        "interpretation_limit": interpretation_limit,
    })


def _temporal_clock_intent(query: str | None) -> str:
    """Choose the clock the caregiver asked about, not a model-inferred date."""
    value = (query or "").casefold()
    if re.search(r"\b(?:processed|processing|finished|completed)\b", value):
        return "processing"
    if re.search(r"\b(?:recorded|entered|added|saved|uploaded|logged|documented)\b", value):
        return "recorded"
    if re.search(r"\b(?:reported|told|said|mentioned)\b", value):
        return "reported"
    return "event"


def _temporal_window_predicate(columns, start_value: datetime, end_value: datetime):
    """Match only the highest-priority clock; NULL means that clock is unknown."""
    available = list(columns)
    if not available:
        return false()
    primary_timestamp = available[0]
    return and_(
        primary_timestamp.is_not(None),
        primary_timestamp >= start_value,
        primary_timestamp <= end_value,
    )


def _temporal_window_predicate_with_fallback(columns, start_value: datetime, end_value: datetime):
    """Fall through to a weaker clock only when every stronger clock is NULL.

    Used for explicit report/recording-time queries. Event-time queries use the
    strict predicate above and never substitute recording or upload time.
    """
    available = list(columns)
    if not available:
        return false()
    predicates = []
    stronger_clocks_are_null = []
    for timestamp in available:
        predicates.append(and_(
            *stronger_clocks_are_null,
            timestamp.is_not(None),
            timestamp >= start_value,
            timestamp <= end_value,
        ))
        stronger_clocks_are_null.append(timestamp.is_(None))
    return or_(*predicates)


def _accepted_companion_behavioral_row(
    item: dict[str, Any],
    *,
    person_id: str,
    evidence_status: dict[str, str],
) -> dict[str, Any] | None:
    """Project only accepted, time-bound caregiver assertions into behavioural analysis."""
    if (
        item.get("field") != "care_observation"
        or item.get("assertion_kind") != "time_bound_observation"
        or item.get("assertion_status") not in {"accepted", "caregiver_reviewed"}
        or item.get("epistemic_state") not in {"reported", "observed", "verified"}
        or not assertion_is_current_for_intelligence(item)
        or not str(item.get("source_text") or "").strip()
    ):
        return None
    assertion_id = str(item.get("id") or "")
    if not assertion_id:
        return None
    assertion_evidence_ids = [
        str(value) for value in (item.get("evidence_ids") or []) if value
    ]
    valid_assertion_evidence_ids = [
        evidence_id for evidence_id in assertion_evidence_ids
        if evidence_id in evidence_status
        and evidence_status[evidence_id] not in RETIRED_EVIDENCE_STATUSES
    ]
    if assertion_evidence_ids and not valid_assertion_evidence_ids:
        return None
    source_context = item.get("source_context") if isinstance(item.get("source_context"), dict) else {}
    behavioural_context = source_context.get("behavioral_context")
    return {
        "id": assertion_id,
        "source_record_id": assertion_id,
        "source_record_type": "care_assertion",
        "source_id": assertion_id,
        "person_id": str(person_id),
        "evidence_id": valid_assertion_evidence_ids[0] if valid_assertion_evidence_ids else None,
        "epistemic_status": item.get("epistemic_state"),
        "attribute": item.get("field"),
        "value_text": item.get("asserted_value"),
        "normalized_value": None,
        "context": behavioural_context if isinstance(behavioural_context, dict) else {},
        "occurred_at": item.get("observed_at"),
        "occurred_at_precision": "exact" if item.get("observed_at") else "unknown",
        "occurred_at_timezone": None,
        "observed_at": item.get("observed_at"),
        "recorded_at": item.get("recorded_at"),
        "source_passage": item.get("source_text") or item.get("asserted_value"),
        "negated": None,
        "hedge_marker": None,
        "ambiguity_note": None,
        "observer_label": str(item.get("source_label") or "Caregiver")[:80],
        "observer_caregiver_id": item.get("created_by_caregiver_id"),
        "created_by_caregiver_id": item.get("created_by_caregiver_id"),
    }



def _behavioural_sort_datetime(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, str) and value.strip():
        try:
            parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        except ValueError:
            return None
    else:
        return None
    return parsed.replace(tzinfo=timezone.utc) if parsed.tzinfo is None else parsed.astimezone(timezone.utc)


MAX_LCR_LINEAGE_SEED_IDS = 120
MAX_LCR_LINEAGE_DEPENDENCY_REASSESSMENTS = 50000


def _attach_lcr_source_lineage(db: Session, context: dict[str, Any], person_id: str) -> None:
    """Attach bounded same-person evidence lineage to the shared retrieval result.

    Lineage is provenance metadata only. It does not promote evidence, establish
    claim support, or turn a source relationship into corroboration.
    """
    sources = context.get("sources") if isinstance(context.get("sources"), dict) else {}
    evidence_ids: list[str] = []
    item_links: list[tuple[dict[str, Any], list[str]]] = []
    for source_name, source in sources.items():
        if not isinstance(source, dict):
            continue
        items = source.get("items")
        if not isinstance(items, list):
            continue
        for item in items:
            if not isinstance(item, dict):
                continue
            linked: list[str] = []
            if source_name == "evidence" and item.get("id"):
                linked.append(str(item["id"]))
            for key in ("evidence_id", "source_evidence_id"):
                value = item.get(key)
                if isinstance(value, str) and value.strip():
                    linked.append(value.strip())
            for key in ("evidence_ids", "supporting_evidence_ids"):
                values = item.get(key)
                if isinstance(values, str) and values.lstrip().startswith("["):
                    try:
                        values = json.loads(values)
                    except (TypeError, ValueError):
                        values = None
                if isinstance(values, (list, tuple, set)):
                    linked.extend(
                        value.strip() for value in values
                        if isinstance(value, str) and value.strip()
                    )
            evidence_links = item.get("evidence_links")
            if isinstance(evidence_links, str) and evidence_links.lstrip().startswith(("[", "{")):
                try:
                    evidence_links = json.loads(evidence_links)
                except (TypeError, ValueError):
                    evidence_links = None
            if isinstance(evidence_links, dict):
                evidence_links = evidence_links.get("items") or evidence_links.get("links") or []
            if isinstance(evidence_links, (list, tuple)):
                for evidence_link in evidence_links:
                    if isinstance(evidence_link, str) and evidence_link.strip():
                        linked.append(evidence_link.strip())
                    elif isinstance(evidence_link, dict):
                        evidence_id = evidence_link.get("evidence_id") or evidence_link.get("source_evidence_id")
                        if isinstance(evidence_id, str) and evidence_id.strip():
                            linked.append(evidence_id.strip())
            linked = list(dict.fromkeys(linked))
            if linked:
                item_links.append((item, linked))
                evidence_ids.extend(linked)

    seeds = list(dict.fromkeys(evidence_ids))
    if not seeds:
        source_dependency_reviews = [
            source.get("dependency_review")
            for source in sources.values()
            if isinstance(source, dict) and isinstance(source.get("dependency_review"), dict)
        ]
        dependency_review_required = any(
            review.get("status") == "review_required"
            for review in source_dependency_reviews
        )
        dependency_review_unavailable = any(
            review.get("status") == "unavailable" or review.get("checked") is False
            for review in source_dependency_reviews
        ) or any(
            isinstance(source, dict) and source.get("status") == "unavailable_dependency_review"
            for source in sources.values()
        )
        context["evidence_lineage"] = {
            "status": (
                "review_required" if dependency_review_required
                else "unavailable" if dependency_review_unavailable
                else "not_requested"
            ),
            "seed_count": 0,
            "evidence_ids_considered": [],
            "scope_truncated": dependency_review_unavailable,
            "review_required": dependency_review_required or dependency_review_unavailable,
            "evidence_nodes_examined": 0,
            "relationship_records_examined": 0,
            "groups": [],
            "duplicate_candidates": [],
            "interpretation_limit": (
                "Evidence lineage was not retrieved because related care information is withheld pending correction review."
                if dependency_review_required else
                "Evidence lineage could not be checked because correction-review status is unavailable."
                if dependency_review_unavailable else
                "No evidence references were present in the retrieved source page."
            ),
        }
        return

    selected = seeds[:MAX_LCR_LINEAGE_SEED_IDS]
    try:
        scope = load_evidence_lineage_scope(
            db, str(person_id), selected,
            max_depth=12, max_nodes=250, max_relationships=450,
        )
        rows = scope.get("evidence_rows") if isinstance(scope.get("evidence_rows"), list) else []
        relationships = scope.get("relationships") if isinstance(scope.get("relationships"), list) else []
        pending_lineage_relationship_ids: set[str] = set()
        pending_lineage_evidence_ids: set[str] = set()
        if relationships:
            relationship_ids = {
                str(getattr(row, "id", "") or "").strip()
                for row in relationships
                if str(getattr(row, "id", "") or "").strip()
            }
            if relationship_ids:
                with db.begin_nested():
                    reassessment_rows = db.query(
                        CareDependencyReassessment.id,
                        CareDependencyReassessment.dependent_id,
                        CareDependencyReassessment.supersedes_id,
                        CareDependencyReassessment.outcome_status,
                    ).filter(
                        CareDependencyReassessment.person_id == str(person_id),
                        CareDependencyReassessment.dependent_type == "evidence_source_relationship",
                        CareDependencyReassessment.dependent_id.in_(sorted(relationship_ids)),
                    ).order_by(
                        CareDependencyReassessment.created_at.asc(),
                        CareDependencyReassessment.id.asc(),
                    ).limit(MAX_LCR_LINEAGE_DEPENDENCY_REASSESSMENTS + 1).all()
                if len(reassessment_rows) > MAX_LCR_LINEAGE_DEPENDENCY_REASSESSMENTS:
                    raise RuntimeError("evidence_lineage_dependency_review_scope_exceeded")
                reviewed_lineage_ids = {
                    str(row.supersedes_id)
                    for row in reassessment_rows
                    if row.outcome_status in {"reviewed_current", "reviewed_rejected", "reviewed_corrected"}
                    and row.supersedes_id
                }
                pending_lineage_relationship_ids = {
                    str(row.dependent_id)
                    for row in reassessment_rows
                    if row.outcome_status == "review_required"
                    and str(row.id) not in reviewed_lineage_ids
                }
                if pending_lineage_relationship_ids:
                    for relationship in relationships:
                        if str(getattr(relationship, "id", "") or "") in pending_lineage_relationship_ids:
                            for evidence_id in (
                                getattr(relationship, "source_evidence_id", None),
                                getattr(relationship, "related_evidence_id", None),
                            ):
                                if evidence_id:
                                    pending_lineage_evidence_ids.add(str(evidence_id))
                    relationships = [
                        relationship for relationship in relationships
                        if str(getattr(relationship, "id", "") or "") not in pending_lineage_relationship_ids
                    ]
        loaded_ids = {
            str(getattr(row, "id", "") or "") for row in rows
            if str(getattr(row, "id", "") or "")
        }
        missing_seed_ids = sorted(set(selected) - loaded_ids)
        scope_incomplete = bool(
            scope.get("truncated")
            or scope.get("has_more")
            or scope.get("unavailable")
            or len(seeds) > len(selected)
            or missing_seed_ids
        )
        lineage_by_id, independence_by_id = build_evidence_lineage(
            rows, relationships, selected,
        )
        summary = summarize_evidence_lineage(rows, relationships, selected)
        duplicate_candidates = find_exact_content_duplicate_candidates(rows, selected)
        independence_conflict_ids = sorted(
            evidence_id for evidence_id, status in independence_by_id.items()
            if status == "independence_conflict"
        )
        for item, linked_ids in item_links:
            item["source_lineage"] = [
                {
                    "evidence_id": evidence_id,
                    "lineage_id": (
                        None if evidence_id in pending_lineage_evidence_ids
                        else lineage_by_id.get(evidence_id)
                    ),
                    "independence_status": (
                        "lineage_review_required" if evidence_id in pending_lineage_evidence_ids
                        else independence_by_id.get(evidence_id, "independence_not_assessed")
                        if evidence_id in loaded_ids else "lineage_unavailable"
                    ),
                }
                for evidence_id in linked_ids
            ]
        context["evidence_lineage"] = {
            "status": (
                "unavailable" if scope.get("unavailable")
                else "review_required" if pending_lineage_relationship_ids or independence_conflict_ids
                else "partial" if scope_incomplete
                else "assessed"
            ),
            "seed_count": len(seeds),
            "seed_count_examined": len(selected),
            "evidence_ids_considered": selected,
            "independent_corroboration_established": False,
            "review_required": bool(
                scope_incomplete or duplicate_candidates
                or pending_lineage_relationship_ids or independence_conflict_ids
            ),
            "independence_conflict_evidence_ids": independence_conflict_ids,
            "dependency_review_required_relationship_count": len(pending_lineage_relationship_ids),
            "evidence_nodes_examined": len(rows),
            "relationship_records_examined": len(relationships),
            "missing_seed_count": len(missing_seed_ids),
            "scope_truncated": scope_incomplete,
            "groups": summary.get("groups", []),
            "duplicate_candidates": duplicate_candidates,
            "interpretation_limit": (
                "Source lineage describes recorded provenance only. It does not establish claim truth, "
                "clinical correctness, or independent corroboration. "
                + (
                    "Some evidence references could not be resolved or the bounded lineage scan was incomplete; "
                    "missing links must not be interpreted as proof of independence."
                    if scope_incomplete else
                    "Conflicting source-independence reviews were found. These records are not counted as independent until reviewed."
                    if independence_conflict_ids else
                    "A source-lineage relationship is awaiting correction review; it is withheld from lineage grouping."
                    if pending_lineage_relationship_ids else
                    "No missing lineage links were detected within the retrieved same-person evidence scope."
                )
            ),
        }
    except Exception:
        context["evidence_lineage"] = {
            "status": "unavailable",
            "seed_count": len(seeds),
            "seed_count_examined": len(selected),
            "evidence_nodes_examined": 0,
            "relationship_records_examined": 0,
            "missing_seed_count": len(selected),
            "scope_truncated": True,
            "groups": [],
            "duplicate_candidates": [],
            "interpretation_limit": (
                "The evidence provenance scope could not be checked. Missing links do not prove "
                "independence or absence of a shared source."
            ),
        }
        for item, linked_ids in item_links:
            item["source_lineage"] = [
                {
                    "evidence_id": evidence_id,
                    "lineage_id": None,
                    "independence_status": "lineage_unavailable",
                }
                for evidence_id in linked_ids
            ]

def build_lcr_context(
    db: Session,
    person_id: str,
    *,
    caregiver_id: str | None = None,
    limit_per_source: int = 20,
    query: str | None = None,
    temporal_query: str | None = None,
    temporal_window: dict[str, str] | None = None,
    include_all_history: bool = False,
    source_offsets: dict[str, int] | None = None,
    only_sources: set[str] | None = None,
    event_ids: set[str] | None = None,
    can_view_documents: bool = False,
) -> dict[str, Any]:
    """Return a person-scoped LCR projection with explicit retrieval coverage.

    Document-derived material is excluded unless the caller explicitly supplies a\n    positive, separately authorized document permission. Query and care-journey reads scan every matching row in each available source,
    then return a ranked per-source subset. Ordinary current-care reads remain
    bounded to recent records. Unavailable sources are explicitly marked.
    """
    # Once a request or worker session has established SCAL identity, this
    # retrieval service must not be repointed at another person or caregiver.
    # Route/worker entry points still perform the permission decision; this is
    # a second boundary against accidental cross-care-space composition.
    session_info = getattr(db, "info", {})
    bound_person_id = session_info.get("scal_person_id")
    bound_caregiver_id = session_info.get("scal_caregiver_id")
    if (
        session_info.get("scal_request_bound")
        or bound_person_id is not None
        or bound_caregiver_id is not None
    ):
        if (
            not bound_person_id
            or not bound_caregiver_id
            or str(person_id) != str(bound_person_id)
            or caregiver_id is None
            or str(caregiver_id) != str(bound_caregiver_id)
        ):
            raise PermissionError(
                "SCAL LCR retrieval scope does not match the established database-session identity"
            )
    limit = max(1, min(int(limit_per_source), 200))
    # Date-range words belong to the temporal filter, not lexical matching.
    # Written numbers such as "two" must not become care-text requirements.
    direct_terms = _query_search_terms(query, temporal_window=temporal_window)
    terms = _expanded_search_terms(direct_terms)
    bind = db.get_bind()
    available_tables, metadata = _load_source_schema(bind)

    # Caregiver-private observations and perspectives are visible to their
    # author only. Shared rows require explicit promotion plus SHARED visibility.
    # The source tables store caregiver_profiles.id, not the bearer session's
    # caregivers.id, so resolve that mapping from trusted backend records.
    caregiver_profile_id = None
    profile_table = metadata.tables.get("caregiver_profiles")
    if (
        caregiver_id
        and profile_table is not None
        and {"id", "person_id", "session_caregiver_id"}.issubset(profile_table.c.keys())
    ):
        caregiver_profile_id = db.execute(
            select(profile_table.c.id).where(
                profile_table.c.person_id == str(person_id),
                profile_table.c.session_caregiver_id == str(caregiver_id),
            ).limit(1)
        ).scalar_one_or_none()

    caregiver_labels: dict[str, str] = {}
    caregivers_table = metadata.tables.get("caregivers")
    if (
        (only_sources is None or bool({"open_loop_records", "open_loop_intelligence"} & only_sources))
        and caregivers_table is not None
        and {"id", "person_id", "name"}.issubset(caregivers_table.c.keys())
    ):
        caregiver_labels = {
            str(row.id): str(row.name)
            for row in db.execute(
                select(caregivers_table.c.id, caregivers_table.c.name).where(
                    caregivers_table.c.person_id == str(person_id)
                )
            ).all()
            if row.id and row.name
        }

    loop_owner_labels: dict[str, str | None] = {}
    loop_titles: dict[str, str] = {}
    sources: dict[str, dict[str, Any]] = {}
    missing_required: list[str] = []
    missing_optional: list[str] = []
    # A present source can still be impossible to search for a topic when an
    # older/partial schema has no configured searchable text columns. Track
    # that separately from schema absence and SQL failures: it is not evidence
    # that the source contains no matching care information.
    unsearchable_sources: list[str] = []

    source_offsets = source_offsets or {}
    document_upload_hash_cache: dict[str, str | None] = {}
    document_upload_hash_cache_loaded = False
    for source_name, spec in SOURCE_SPECS.items():
        if only_sources is not None and source_name not in only_sources:
            continue
        source_offset = max(0, int(source_offsets.get(source_name, 0) or 0))
        table_name = spec["table"]
        if table_name not in available_tables:
            (missing_required if spec["required"] else missing_optional).append(source_name)
            sources[source_name] = {
                "status": "unavailable_schema",
                "table": table_name,
                "items": [],
                "returned_count": 0,
                "has_more": False,
                "limit": limit,
            }
            continue

        table: Table = metadata.tables[table_name]
        if "person_id" not in table.c:
            (missing_required if spec["required"] else missing_optional).append(source_name)
            sources[source_name] = {
                "status": "unavailable_scope",
                "table": table_name,
                "items": [],
                "returned_count": 0,
                "has_more": False,
                "limit": limit,
            }
            continue

        field_names = [name for name in spec["fields"] if name in table.c]
        if "id" in table.c and "id" not in field_names:
            field_names.insert(0, "id")
        selected_columns = [table.c[name] for name in field_names]
        statement = select(*selected_columns).where(table.c.person_id == str(person_id))
        dependency_type = _LCR_SOURCE_DEPENDENCY_TYPES.get(source_name)
        dependency_review_metadata: dict[str, Any] | None = None
        if dependency_type:
            reassessment_table = metadata.tables.get("care_dependency_reassessments")
            if reassessment_table is None and inspector.has_table("care_dependency_reassessments"):
                reassessment_table = Table(
                    "care_dependency_reassessments", metadata, autoload_with=bind,
                )
            required_reassessment_columns = {
                "id", "person_id", "dependent_type", "dependent_id",
                "outcome_status", "supersedes_id",
            }
            if (
                reassessment_table is None
                or not required_reassessment_columns.issubset(reassessment_table.c.keys())
            ):
                sources[source_name] = {
                    "status": "unavailable_dependency_review",
                    "table": table_name,
                    "items": [],
                    "returned_count": 0,
                    "candidate_count": 0,
                    "candidate_scan_complete": False,
                    "returned_history_complete": False,
                    "has_more": False,
                    "limit": limit,
                    "interpretation_limit": (
                        "This derived care output was withheld because correction-dependent review "
                        "status could not be checked."
                    ),
                }
                (missing_required if spec["required"] else missing_optional).append(source_name)
                continue
            reviewed_reassessment_ids = select(reassessment_table.c.supersedes_id).where(
                reassessment_table.c.person_id == str(person_id),
                reassessment_table.c.dependent_type == dependency_type,
                reassessment_table.c.outcome_status.in_(
                    ("reviewed_current", "reviewed_rejected", "reviewed_corrected")
                ),
                reassessment_table.c.supersedes_id.is_not(None),
            )
            pending_dependent_ids = select(reassessment_table.c.dependent_id).where(
                reassessment_table.c.person_id == str(person_id),
                reassessment_table.c.dependent_type == dependency_type,
                reassessment_table.c.outcome_status == "review_required",
                ~reassessment_table.c.id.in_(reviewed_reassessment_ids),
            )
            # A correction whose downstream graph could not be completely
            # enumerated creates a person-wide barrier. Apply it to every
            # derived consumer, not only IDs found in the partial graph.
            global_reviewed_ids = select(reassessment_table.c.supersedes_id).where(
                reassessment_table.c.person_id == str(person_id),
                reassessment_table.c.dependent_type == "__all_consumers__",
                reassessment_table.c.outcome_status.in_(
                    ("reviewed_current", "reviewed_rejected", "reviewed_corrected")
                ),
                reassessment_table.c.supersedes_id.is_not(None),
            )
            global_barrier_pending = exists(
                select(1).select_from(reassessment_table).where(
                    reassessment_table.c.person_id == str(person_id),
                    reassessment_table.c.dependent_type == "__all_consumers__",
                    reassessment_table.c.dependent_id == "*",
                    reassessment_table.c.outcome_status == "review_required",
                    ~reassessment_table.c.id.in_(global_reviewed_ids),
                )
            )
            try:
                # Report derived records withheld by correction review instead of
                # making a filtered-empty source look like no information exists.
                with db.begin_nested():
                    global_barrier_active = bool(db.execute(
                        select(global_barrier_pending)
                    ).scalar_one())
                    withheld_count_statement = select(func.count()).select_from(table).where(
                        table.c.person_id == str(person_id),
                    )
                    if not global_barrier_active:
                        withheld_count_statement = withheld_count_statement.where(
                            table.c.id.in_(pending_dependent_ids)
                        )
                    withheld_count = int(
                        db.execute(withheld_count_statement).scalar_one() or 0
                    )
                dependency_review_metadata = {
                    "status": "review_required" if withheld_count or global_barrier_active else "clear",
                    "withheld_record_count": withheld_count,
                    "person_wide_barrier": global_barrier_active,
                    "checked": True,
                }
            except SQLAlchemyError:
                sources[source_name] = {
                    "status": "unavailable_dependency_review",
                    "table": table_name,
                    "items": [],
                    "returned_count": 0,
                    "candidate_count": None,
                    "candidate_scan_complete": False,
                    "returned_history_complete": False,
                    "has_more": False,
                    "limit": limit,
                    "dependency_review": {
                        "status": "unavailable", "checked": False,
                    },
                    "interpretation_limit": (
                        "Derived care information was withheld because the system could not establish "
                        "whether a correction requires its review."
                    ),
                }
                (missing_required if spec["required"] else missing_optional).append(source_name)
                continue
            statement = statement.where(
                ~table.c.id.in_(pending_dependent_ids),
                ~global_barrier_pending,
            )
        if source_name == "contradiction_resolution_events":
            # person_id on the history row is necessary but not sufficient:
            # a malformed/orphaned row could point at a contradiction owned by
            # another person. Require the parent contradiction to belong to
            # the same person before exposing its rationale or evidence links.
            contradiction_table = metadata.tables.get("contradictions")
            if (
                contradiction_table is None
                or not {"id", "person_id"}.issubset(contradiction_table.c.keys())
                or "contradiction_id" not in table.c
            ):
                sources[source_name] = {
                    "status": "unavailable_scope",
                    "table": table_name,
                    "items": [],
                    "returned_count": 0,
                    "candidate_count": 0,
                    "candidate_scan_complete": False,
                    "returned_history_complete": False,
                    "has_more": False,
                    "limit": limit,
                    "interpretation_limit": (
                        "Resolution history was withheld because its parent contradiction "
                        "could not be verified as belonging to this care recipient."
                    ),
                }
                missing_optional.append(source_name)
                continue
            parent_belongs_to_person = exists(
                select(1).select_from(contradiction_table).where(
                    contradiction_table.c.id == table.c.contradiction_id,
                    contradiction_table.c.person_id == str(person_id),
                )
            )
            statement = statement.where(parent_belongs_to_person)
        if not can_view_documents and source_name == "document_extractions":
            sources[source_name] = {
                "status": "not_authorized",
                "table": table_name,
                "items": [],
                "returned_count": 0,
                "candidate_count": 0,
                "candidate_scan_complete": False,
                "returned_history_complete": False,
                "has_more": False,
                "limit": limit,
                "interpretation_limit": "Document access is not included in this caregiver's active permission grant.",
            }
            continue
        if not can_view_documents and source_name in {"evidence", "evidence_observations"}:
            evidence_table = metadata.tables.get("evidence")
            if evidence_table is not None and {"id", "person_id"}.issubset(evidence_table.c.keys()):
                document_conditions = []
                if "type" in evidence_table.c:
                    document_conditions.append(
                        func.coalesce(func.lower(cast(evidence_table.c.type, String)), "") == "document"
                    )
                if "source_type" in evidence_table.c:
                    document_conditions.append(
                        func.coalesce(func.lower(cast(evidence_table.c.source_type, String)), "") == "document"
                    )
                if "evidence_kind" in evidence_table.c:
                    document_conditions.append(
                        func.coalesce(func.lower(cast(evidence_table.c.evidence_kind, String)), "").in_(
                            ("uploaded_document", "document_extraction")
                        )
                    )
                if document_conditions:
                    document_evidence = or_(*document_conditions)
                    if source_name == "evidence":
                        statement = statement.where(~document_evidence)
                    elif "evidence_id" in table.c:
                        linked_document_exists = select(1).select_from(evidence_table).where(
                            evidence_table.c.id == table.c.evidence_id,
                            evidence_table.c.person_id == str(person_id),
                            document_evidence,
                        ).exists()
                        statement = statement.where(~linked_document_exists)
        if source_name in {"caregiver_observations", "caregiver_perspectives"}:
            visibility_column = table.c.get("information_visibility")
            promoted_column = table.c.get("is_promoted_to_shared")
            owner_column = table.c.get("caregiver_id")
            shared_conditions = []
            if visibility_column is not None:
                shared_conditions.append(
                    func.lower(cast(visibility_column, String)) == "shared"
                )
            if promoted_column is not None:
                shared_conditions.append(promoted_column.is_(True))
            # If both controls exist, both must prove explicit sharing.
            shared_row = (
                and_(*shared_conditions)
                if shared_conditions
                else false()
            )
            reported_by_column = table.c.get("reported_by_caregiver_id")
            profile_match = (
                owner_column == str(caregiver_profile_id)
                if owner_column is not None and caregiver_profile_id is not None
                else false()
            )
            reporter_match = (
                reported_by_column == str(caregiver_id)
                if reported_by_column is not None and caregiver_id
                else false()
            )
            own_private_owner = false()
            if owner_column is not None and reported_by_column is not None:
                # Session-created observations/perspectives may have no legacy
                # caregiver_profiles FK. Accept the authenticated reporter ID
                # when that FK is null; if both IDs exist, require both to match.
                own_private_owner = or_(
                    and_(profile_match, reporter_match),
                    and_(profile_match, reported_by_column.is_(None)),
                    and_(owner_column.is_(None), reporter_match),
                )
            elif owner_column is not None:
                own_private_owner = profile_match
            elif reported_by_column is not None:
                own_private_owner = reporter_match
            own_private_row = (
                and_(
                    own_private_owner,
                    func.lower(cast(visibility_column, String)) == "private",
                )
                if visibility_column is not None
                else own_private_owner
            )
            statement = statement.where(or_(shared_row, own_private_row))
        if source_name == "caregiver_contexts":
            profile_owner = (
                table.c.caregiver_id == str(caregiver_profile_id)
                if "caregiver_id" in table.c and caregiver_profile_id is not None
                else None
            )
            session_owner = (
                table.c.reported_by_caregiver_id == str(caregiver_id)
                if "reported_by_caregiver_id" in table.c and caregiver_id
                else None
            )
            ownership_conditions = []
            if profile_owner is not None and session_owner is not None:
                # Either trusted owner reference may be absent on older rows,
                # but neither may point at a different caregiver.
                ownership_conditions.extend([
                    or_(profile_owner, table.c.caregiver_id.is_(None)),
                    or_(session_owner, table.c.reported_by_caregiver_id.is_(None)),
                    or_(profile_owner, session_owner),
                ])
            elif profile_owner is not None:
                ownership_conditions.append(profile_owner)
            elif session_owner is not None:
                ownership_conditions.append(session_owner)
                if "caregiver_id" in table.c and caregiver_profile_id is None:
                    # Without a profile mapping, a non-null profile owner cannot
                    # safely be attributed from the session ID alone.
                    ownership_conditions.append(table.c.caregiver_id.is_(None))
            # Caregiver context has no share control; require at least one
            # positive owner match and reject contradictory attribution.
            statement = statement.where(
                and_(*ownership_conditions) if ownership_conditions else false()
            )
        if source_name == "events" and event_ids is not None:
            # A source-event interpretation must be anchored to the exact
            # person-scoped event, not an arbitrary recent event window.
            statement = statement.where(table.c.id.in_([str(value) for value in event_ids]))
        if source_name == "evidence" and "evidence_status" in table.c:
            # Caregiver deletion is a tombstone, not source material that may
            # continue to appear in Companion context after the document is gone.
            statement = statement.where(
                or_(
                    table.c.evidence_status.is_(None),
                    func.lower(table.c.evidence_status) != "deleted_by_caregiver",
                )
            )
        if source_name == "document_extractions" and "source_evidence_id" in table.c:
            # An extraction is derived content, not an independent source. A
            # deleted upload must make every extraction for that upload
            # ineligible, including orphaned analyses created by another
            # caregiver or left behind by an interrupted deletion workflow.
            evidence_table = metadata.tables.get("evidence")
            if (
                evidence_table is not None
                and {"id", "person_id", "evidence_status"}.issubset(evidence_table.c.keys())
            ):
                live_source_exists = exists(
                    select(1).select_from(evidence_table).where(
                        evidence_table.c.id == table.c.source_evidence_id,
                        evidence_table.c.person_id == str(person_id),
                        or_(
                            evidence_table.c.evidence_status.is_(None),
                            func.lower(evidence_table.c.evidence_status) != "deleted_by_caregiver",
                        ),
                    ).correlate_except(evidence_table)
                )
                statement = statement.where(live_source_exists)
            else:
                # If the source tombstone cannot be checked, do not expose
                # derived document text as though its source were still live.
                statement = statement.where(false())
        if source_name == "uncertainty_assessments" and "is_active" in table.c:
            statement = statement.where(table.c.is_active.is_(True))
        if source_name == "change_analyses" and "source" in table.c:
            # Situation-understanding snapshots are derived assessments, not
            # source change history. Including the latest snapshot in its own
            # next fingerprint makes every read look stale and every retry
            # create another assessment.
            statement = statement.where(table.c.source != "situation_understanding_assessment")
        if source_name == "care_state_revisions" and "target_type" in table.c:
            # Identity and caregiver-profile revisions are audit metadata, not
            # care-history entries for Companion retrieval.
            statement = statement.where(
                table.c.target_type.notin_(
                    ("persons", "caregivers", "caregiver_profiles", "caregiver_roles", "caregiver_responsibilities")
                )
            )
        if source_name == "assertions" and "assertion_status" in table.c:
            # Keep caregiver-attributed historical assertions so corrections and
            # rejections remain explainable. Model-only proposals without
            # caregiver attribution remain excluded.
            accepted_or_legacy = table.c.assertion_status.in_(("accepted", "caregiver_reviewed"))
            caregiver_origin_fields = [
                table.c[name].is_not(None)
                for name in ("created_by_caregiver_id", "updated_by_caregiver_id")
                if name in table.c
            ]
            caregiver_origin = or_(*caregiver_origin_fields) if caregiver_origin_fields else None
            caregiver_report = and_(
                table.c.assertion_status == "reported",
                caregiver_origin,
            ) if caregiver_origin is not None else None
            historical_assertion = and_(
                table.c.assertion_status.in_(("rejected", "superseded", "retracted", "withdrawn")),
                caregiver_origin,
            ) if caregiver_origin is not None else None
            eligible_assertions = [accepted_or_legacy]
            if caregiver_report is not None:
                eligible_assertions.append(caregiver_report)
            if historical_assertion is not None:
                eligible_assertions.append(historical_assertion)
            statement = statement.where(or_(*eligible_assertions))
        if source_name == "document_extractions":
            if caregiver_id and "caregiver_id" in table.c:
                statement = statement.where(table.c.caregiver_id == str(caregiver_id))
            evidence_table = metadata.tables.get("evidence")
            if evidence_table is not None and {"id", "person_id"}.issubset(evidence_table.c.keys()) and "source_evidence_id" in table.c:
                statement = statement.join(
                    evidence_table,
                    evidence_table.c.id == table.c.source_evidence_id,
                ).where(evidence_table.c.person_id == str(person_id))
                if "evidence_status" in evidence_table.c:
                    statement = statement.where(
                        or_(
                            evidence_table.c.evidence_status.is_(None),
                            func.lower(evidence_table.c.evidence_status) != "deleted_by_caregiver",
                        )
                    )
            # Keep failed and still-processing extractions visible. Hiding them
            # makes a saved but unreadable document look like no document exists.
            if "candidates" in table.c:
                document_candidate = (
                    table.c.candidates["kind"].as_string() == "document_extraction_v1"
                )
                # Older and failed document analyses may not have a candidate
                # envelope yet. The linked, person-scoped evidence row is the
                # authoritative discriminator between uploaded documents and
                # Daily Care capture analyses; do not hide a document merely
                # because extraction failed before writing its candidate JSON.
                if (
                    evidence_table is not None
                    and "type" in evidence_table.c
                    and "source_evidence_id" in table.c
                ):
                    document_source_evidence = evidence_table.alias("document_source_evidence")
                    is_document_upload = exists(
                        select(1).select_from(document_source_evidence).where(
                            document_source_evidence.c.id == table.c.source_evidence_id,
                            document_source_evidence.c.person_id == str(person_id),
                            func.lower(cast(document_source_evidence.c.type, String)) == "document",
                        ).correlate_except(document_source_evidence)
                    )
                    statement = statement.where(is_document_upload)
                else:
                    statement = statement.where(document_candidate)
            if not document_upload_hash_cache_loaded:
                upload_table = metadata.tables.get("evidence_uploads")
                if (
                    upload_table is not None
                    and evidence_table is not None
                    and {"evidence_id", "sha256"}.issubset(upload_table.c.keys())
                    and {"id", "person_id"}.issubset(evidence_table.c.keys())
                ):
                    upload_query = select(
                        upload_table.c.evidence_id,
                        upload_table.c.sha256,
                    ).select_from(
                        upload_table.join(
                            evidence_table,
                            evidence_table.c.id == upload_table.c.evidence_id,
                        )
                    ).where(evidence_table.c.person_id == str(person_id))
                    if "evidence_status" in evidence_table.c:
                        upload_query = upload_query.where(
                            or_(
                                evidence_table.c.evidence_status.is_(None),
                                func.lower(evidence_table.c.evidence_status) != "deleted_by_caregiver",
                            )
                        )
                    document_upload_hash_cache = {
                        str(row.evidence_id): str(row.sha256)
                        for row in db.execute(upload_query).mappings()
                        if row.sha256
                    }
                document_upload_hash_cache_loaded = True
        if temporal_window:
            calendar_query = temporal_query if temporal_query is not None else query
            temporal_intent = _temporal_clock_intent(calendar_query)
            # Event-time questions use event/effective clocks only. Report,
            # upload, recording, and creation clocks are separate query intents
            # and must not make an undated event appear to have happened in-window.
            temporal_fields = {
                "events": ("occurred_at",),
                "evidence": ("occurred_at",),
                "evidence_observations": ("occurred_at",),
                "facts": ("effective_at",),
                "assertions": ("observed_at",),
                "document_extractions": ("created_at",),
                "evidence_reviews": ("created_at",),
                "claim_assessments": ("created_at",),
                "evidence_freshness_assessments": ("assessed_at",),
                "evidence_freshness_policies": ("created_at",),
                "evidence_completeness_assessments": ("assessed_at",),
                "evidence_completeness_policies": ("created_at",),
                "corrections": ("created_at",),
                "decisions": ("decided_at",),
                "decision_outcomes": ("observed_at",),
                "care_state_revisions": ("changed_at",),
                "change_analyses": ("event_date",),
                "timeline": ("occurred_at",),
                "caregiver_observations": ("event_time",),
                "caregiver_contexts": ("effective_start",),
                "caregiver_perspectives": ("timestamp",),
                "appointments": ("scheduled_at",),
                "living_record": ("updated_at",),
                "open_questions": ("asked_at",),
                "open_loop_records": ("updated_at",),
                "uncertainties": ("created_at",),
                "missing_information": ("created_at",),
            }.get(source_name, ("occurred_at", "observed_at", "effective_at", "scheduled_at"))
            if temporal_intent == "recorded":
                temporal_fields = {
                    "events": ("recorded_at", "created_at"),
                    "evidence": ("reported_at", "uploaded_at", "ingested_at", "created_at"),
                    "evidence_observations": ("reported_at", "recorded_at", "created_at"),
                    "facts": ("recorded_at", "created_at"),
                    "assertions": ("recorded_at", "created_at"),
                    "document_extractions": ("created_at",),
                    "corrections": ("created_at",),
                }.get(source_name, temporal_fields)
            elif temporal_intent == "reported":
                temporal_fields = {
                    "events": ("recorded_at", "created_at"),
                    "evidence": ("reported_at", "collected_at", "created_at"),
                    "evidence_observations": ("reported_at", "recorded_at", "created_at"),
                    "corrections": ("created_at",),
                }.get(source_name, temporal_fields)
            elif temporal_intent == "processing":
                temporal_fields = {
                    "corrections": ("processed_at", "created_at"),
                    "document_extractions": ("created_at",),
                }.get(source_name, temporal_fields)
            temporal_columns = [table.c[name] for name in temporal_fields if name in table.c]
            if temporal_intent == "event" and source_name in {"events", "evidence", "evidence_observations"}:
                precision_column = table.c.get("occurred_at_precision")
                if precision_column is not None:
                    statement = statement.where(precision_column.in_(("exact", "approximate", "date")))
            if temporal_columns:
                start_value = datetime.fromisoformat(temporal_window["start"])
                end_value = datetime.fromisoformat(temporal_window["end"])
                # Use the clock that matches the caregiver's intent. For an
                # event-time question, occurrence/effective time wins; recording
                # time is only a fallback when the event time is genuinely absent.
                # The returned record still retains every available timestamp
                # so event time and record time remain separately visible.
                temporal_predicate_builder = (
                    _temporal_window_predicate_with_fallback
                    if temporal_intent in {"recorded", "reported"}
                    else _temporal_window_predicate
                )
                temporal_predicates = [
                    temporal_predicate_builder(temporal_columns, start_value, end_value)
                ]
                if source_name == "assertions" and "source_context" in table.c:
                    # Caregiver-approved document assertions preserve the
                    # document's own recorded date separately from the event
                    # date and the date SolenOS recorded the assertion. Search
                    # that source date too, but do not treat an unreviewed
                    # extraction candidate as an accepted LCR assertion.
                    document_recorded_date = (
                        table.c.source_context["document_candidate"]["recorded_date"].as_string()
                    )
                    document_date = start_value.date().isoformat()
                    document_end_date = end_value.date().isoformat()
                    temporal_predicates.append(
                        and_(
                            document_recorded_date >= document_date,
                            document_recorded_date <= document_end_date,
                        )
                    )
                if source_name == "document_extractions" and "source_evidence_id" in table.c:
                    # The extraction job timestamp describes when SolenOS read
                    # the document, not when the care event or document itself
                    # belongs in the person's history. Include the linked,
                    # person-scoped evidence source date as an independent clock.
                    evidence_table = metadata.tables.get("evidence")
                    if evidence_table is not None and {"id", "person_id"}.issubset(evidence_table.c.keys()):
                        linked_evidence_date_fields = {
                            "recorded": ("reported_at", "uploaded_at", "ingested_at", "created_at"),
                            "reported": ("reported_at", "collected_at", "created_at"),
                            "processing": ("created_at",),
                            "event": ("occurred_at",),
                        }[temporal_intent]
                        evidence_date_columns = [
                            evidence_table.c[name]
                            for name in linked_evidence_date_fields
                            if name in evidence_table.c
                        ]
                        if evidence_date_columns:
                            # document_extractions already joins the linked,
                            # person-scoped evidence row above. Apply its own
                            # event clock directly rather than a second correlated
                            # subquery, preserving the source event-time semantics.
                            temporal_predicates.append(
                                (
                                    _temporal_window_predicate_with_fallback
                                    if temporal_intent in {"recorded", "reported"}
                                    else _temporal_window_predicate
                                )(evidence_date_columns, start_value, end_value)
                            )
                if temporal_predicates:
                    statement = statement.where(or_(*temporal_predicates))
                else:
                    # Undated sources cannot satisfy an explicit temporal query.
                    statement = statement.where(false())
            else:
                # Undated sources cannot satisfy an explicit temporal query.
                statement = statement.where(false())
        statement, source_searchable = _apply_text_search_filter(
            statement, table, source_name, terms,
            include_all_history=include_all_history,
        )
        if terms and not include_all_history and not source_searchable:
            unsearchable_sources.append(source_name)
            sources[source_name] = {
                "status": "unsearchable",
                "table": table_name,
                "items": [],
                "returned_count": 0,
                "candidate_count": None,
                "candidate_scan_complete": False,
                "returned_history_complete": False,
                "has_more": False,
                "limit": limit,
                "offset": source_offset,
                "selection": "source_has_no_searchable_fields",
                "interpretation_limit": (
                    "This source is present, but its available fields cannot be searched for this topic. "
                    "No conclusion can be drawn that the source contains no matching care information."
                ),
            }
            continue
        order_field = next((name for name in spec["order"] if name in table.c), None)
        if source_name in {"events", "evidence", "evidence_observations"} and "occurred_at" in table.c and "occurred_at_precision" in table.c:
            event_order = case((table.c.occurred_at_precision.in_(("exact", "approximate", "date")), table.c.occurred_at), else_=None)
            statement = statement.order_by(event_order.desc().nullslast())
            if "recorded_at" in table.c:
                statement = statement.order_by(table.c.recorded_at.desc().nullslast())
        elif order_field:
            statement = statement.order_by(desc(table.c[order_field]).nullslast())
        if "id" in table.c and order_field != "id":
            statement = statement.order_by(desc(table.c.id))
        # Query-driven retrieval scans every matching row in deterministic
        # database batches, then retains only the best per-source results.
        # This removes the former 250-row candidate ceiling that could hide an
        # older, more relevant event behind newer lexical matches. Non-query
        # current-care reads intentionally remain bounded recent projections.
        # With no search or temporal filter, every candidate has the same
        # retrieval score and SQL ordering is already the exact selection order.
        # Use an exact database count plus an ordered page instead of transferring
        # and materializing the entire history in Python.
        exact_ordered_history = include_all_history and not terms and not temporal_window
        query_scan = bool(terms or temporal_window or include_all_history or source_offset > 0)
        candidate_count = 0
        ranked_items: list[tuple[int, int, dict[str, Any]]] = []
        ranked_limit = limit if exact_ordered_history else source_offset + limit
        if exact_ordered_history:
            # Return the exact per-source count with the ordered page in one
            # database round-trip. Appointment preparation reads every source;
            # a separate COUNT query per table was adding avoidable latency.
            count_statement = None
            scan_statement = statement.add_columns(
                func.count().over().label("_lcr_candidate_count")
            ).offset(source_offset).limit(limit + 1)
        else:
            count_statement = None
            scan_statement = statement if query_scan else statement.limit(limit + 1)
        source_query_failed = False
        expanded_only = [term for term in terms if term not in direct_terms]
        rows_seen = 0
        try:
            # Isolate each source query in a savepoint. A missing table, bad
            # source-specific column, or transient query failure must not turn
            # every other successfully retrieved care category into a failure.
            with db.begin_nested():
                if count_statement is not None:
                    candidate_count = int(db.execute(count_statement).scalar_one() or 0)
                source_rows = db.execute(
                    scan_statement.execution_options(stream_results=True)
                ).mappings().yield_per(500)
                for row in source_rows:
                    rows_seen += 1
                    row_values = dict(row)
                    if exact_ordered_history:
                        candidate_count = int(row_values.pop("_lcr_candidate_count", candidate_count) or 0)
                    else:
                        candidate_count += 1
                    if not query_scan and candidate_count > limit:
                        continue
                    item = {key: _safe_value(value, key) for key, value in row_values.items()}
                    if source_name == "open_loop_records":
                        assigned_id = str(item.pop("assigned_caregiver_id", "") or "")
                        owner_label = caregiver_labels.get(assigned_id) or item.get("owner_label")
                        item["owner_label"] = owner_label
                        if item.get("id"):
                            loop_owner_labels[str(item["id"])] = owner_label
                            if item.get("title"):
                                loop_titles[str(item["id"])] = str(item["title"])
                    if source_name == "open_loop_dependencies":
                        prerequisite_id = str(item.get("prerequisite_id") or "")
                        dependent_id = str(item.get("dependent_id") or "")
                        item["prerequisite_title"] = loop_titles.get(prerequisite_id)
                        item["dependent_title"] = loop_titles.get(dependent_id)
                        item["is_active"] = item.get("removed_at") is None
                    if source_name == "open_loop_intelligence":
                        owner_id = str(item.pop("owner_caregiver_id", "") or "")
                        item["owner_label"] = (
                            caregiver_labels.get(owner_id)
                            or loop_owner_labels.get(str(item.get("loop_id") or ""))
                        )
                    if source_name == "open_loop_intelligence" and isinstance(item.get("expectations"), list):
                        item["expectations"] = [
                            {key: value for key, value in expectation.items() if key != "system_default"}
                            if isinstance(expectation, dict) else expectation
                            for expectation in item["expectations"]
                        ]
                    if not can_view_documents and source_name == "assertions":
                        source_context = item.get("source_context")
                        document_derived = (
                            "document" in str(item.get("assertion_kind") or "").casefold()
                            or (
                                isinstance(source_context, dict)
                                and isinstance(source_context.get("document_candidate"), dict)
                            )
                        )
                        if document_derived:
                            item["source_text"] = None
                            item["source_context"] = {"document_source_redacted": True}
                            item["document_source_redacted"] = True
                    if source_name == "assertions" and isinstance(row_values.get("source_text"), str):
                        # A caregiver-reviewed document assertion stores the
                        # exact accepted quotation. Do not apply the smaller
                        # generic source-text preview cap to that provenance.
                        original_quote = row_values["source_text"]
                        item["source_text"] = (
                            original_quote
                            if len(original_quote) <= 20000
                            else original_quote[:20000] + "… [truncated]"
                        )
                    if source_name == "document_extractions":
                        if terms and isinstance(row_values.get("source_text"), str):
                            item["retrieved_source_passages"] = _exact_source_passages(
                                row_values["source_text"], terms,
                            )
                        evidence_id = str(item.get("source_evidence_id") or "")
                        item["extraction_metadata"] = _document_extraction_metadata(
                            item.pop("candidates", None),
                            # Verify the checksum against the complete persisted
                            # extraction, not the bounded display preview in item.
                            row_values.get("source_text"),
                            document_upload_hash_cache.get(evidence_id),
                            upload_check_performed=True,
                        )
                    if source_name in {"appointment_workspaces", "appointment_workspace_revisions"}:
                        item["payload"] = _safe_appointment_workspace_payload(item.get("payload"))
                    information_status, interpretation_limit = _information_status(source_name, item)
                    item["information_status"] = information_status
                    item["interpretation_limit"] = interpretation_limit
                    if source_name == "open_loop_records":
                        item["interpretation_limit"] = (
                            "This is a caregiver coordination record. Its lifecycle or closure status does not "
                            "establish a clinical fact or independent verification; interpret it alongside the "
                            "recorded outcome status and linked source evidence."
                        )
                    elif source_name == "open_loop_intelligence":
                        item["interpretation_limit"] = (
                            "These are caregiver-authored intended outcomes and success conditions. A satisfied "
                            "status means the caregiver marked the outcome as addressed; it is not independent "
                            "clinical verification and must not be used to infer a medical target or fact."
                        )
                    elif source_name == "open_loop_dependencies":
                        item["interpretation_limit"] = (
                            "This is a workflow prerequisite between two caregiver responsibilities. It describes "
                            "coordination order, not a clinical dependency or proof that either outcome occurred."
                        )
                    score = (
                        _retrieval_score(item, query or "", direct_terms, expanded_only)
                        if direct_terms else 0
                    )
                    if source_name == "document_extractions" and str(item.get("extraction_status") or "").casefold() in {
                        "partial", "failed", "pending", "processing", "queued", "running", "unavailable",
                    }:
                        # Surface unreadable or still-processing documents as
                        # explicit evidence gaps even when their empty text
                        # cannot earn a lexical relevance score.
                        score += 8
                    # The SQL ordering is deterministic. Python's stable sort retains
                    # that order for ties while prioritising exact/direct query matches.
                    ranked_items.append((score, rows_seen if exact_ordered_history else candidate_count, item))
                    if len(ranked_items) > ranked_limit:
                        ranked_items.sort(key=lambda entry: (entry[0], -entry[1]), reverse=True)
                        del ranked_items[ranked_limit:]
                if exact_ordered_history and source_offset > 0 and rows_seen == 0:
                    # An offset beyond the final row returns no window-count
                    # value. Resolve that uncommon page with a count fallback.
                    fallback_count = statement.with_only_columns(func.count()).order_by(None).limit(None).offset(None)
                    candidate_count = int(db.execute(fallback_count).scalar_one() or 0)
        except SQLAlchemyError as exc:
            source_query_failed = True
            # Keep the failure visible without logging SQL parameters or care text.
            # InvalidRequestError is a query-construction failure; its first line
            # contains SQLAlchemy's structural hint, not bound care-record values.
            error_detail = None
            if type(exc).__name__ == "InvalidRequestError":
                error_detail = str(exc).splitlines()[0][:240]
            logger.error(
                "LCR source retrieval failed source=%s table=%s error_type=%s sqlstate=%s detail=%s",
                source_name,
                table_name,
                type(exc).__name__,
                getattr(getattr(exc, "orig", None), "sqlstate", None),
                error_detail,
            )

        ranked_items.sort(key=lambda entry: (entry[0], -entry[1]), reverse=True)
        items = (
            [entry[2] for entry in ranked_items[:limit]]
            if exact_ordered_history
            else [entry[2] for entry in ranked_items[source_offset:source_offset + limit]]
        )
        if source_name == "open_loop_dependencies" and items:
            loop_table = metadata.tables.get("open_loop_records")
            linked_loop_ids = sorted({
                str(value)
                for item in items
                for value in (item.get("prerequisite_id"), item.get("dependent_id"))
                if value
            })
            if (
                loop_table is not None
                and {"id", "person_id", "title"}.issubset(loop_table.c.keys())
                and linked_loop_ids
            ):
                linked_titles = {
                    str(row.id): str(row.title)
                    for row in db.execute(
                        select(loop_table.c.id, loop_table.c.title).where(
                            loop_table.c.person_id == str(person_id),
                            loop_table.c.id.in_(linked_loop_ids),
                        )
                    ).all()
                }
                for item in items:
                    item["prerequisite_title"] = linked_titles.get(str(item.get("prerequisite_id") or ""))
                    item["dependent_title"] = linked_titles.get(str(item.get("dependent_id") or ""))
        if source_query_failed:
            sources[source_name] = {
                "status": "partial" if items else "failed",
                "table": table_name,
                "items": items,
                "returned_count": len(items),
                "candidate_count": candidate_count,
                "candidate_scan_complete": False,
                "returned_history_complete": False,
                "has_more": True,
                "limit": limit,
                "offset": source_offset,
                "next_offset": source_offset + len(items),
                "error_code": "source_query_failed",
                "selection": "incomplete_source_read",
                "interpretation_limit": "This care-information source could not be fully retrieved. An incomplete result must not be treated as an empty or complete history.",
            }
            continue

        if source_name == "evidence_observations" and items:
            # Observation rows are append-only, but their source evidence can
            # later be withdrawn or retired. Carry that lifecycle into every
            # projection so downstream pattern engines cannot treat a surviving
            # observation row as live evidence after its source was retired.
            source_ids = sorted({
                str(item.get("evidence_id"))
                for item in items if item.get("evidence_id")
            })
            try:
                source_status_by_id = {}
                blocked_source_ids = set()
                if source_ids:
                    with db.begin_nested():
                        source_rows = db.query(
                            Evidence.id, Evidence.person_id, Evidence.evidence_status
                        ).filter(
                            Evidence.person_id == str(person_id),
                            Evidence.id.in_(source_ids),
                        ).all()
                    source_status_by_id = {
                        str(row.id): (str(row.person_id), row.evidence_status)
                        for row in source_rows
                    }
                    review_rows = db.query(EvidenceReviewRecord).filter(
                        EvidenceReviewRecord.person_id == str(person_id),
                        EvidenceReviewRecord.evidence_id.in_(source_ids),
                        EvidenceReviewRecord.review_type.in_(("quality", "reliability")),
                    ).order_by(EvidenceReviewRecord.created_at.asc()).all()
                    blocked_source_ids = blocked_by_latest_source_reviews(review_rows, source_ids)
                for item in items:
                    evidence_id = str(item.get("evidence_id") or "")
                    source_row = source_status_by_id.get(evidence_id)
                    if source_row is None:
                        item["evidence_status"] = "missing_source"
                        item["source_status"] = "missing_source"
                    else:
                        item["evidence_person_id"] = source_row[0]
                        item["evidence_status"] = source_row[1]
                        if not str(source_row[1] or "").strip():
                            item["source_status"] = "source_status_unknown"
                        if evidence_id in blocked_source_ids:
                            item["source_status"] = "source_review_blocked"
                    item["information_status"], item["interpretation_limit"] = _information_status(
                        source_name, item
                    )
            except SQLAlchemyError:
                for item in items:
                    item["evidence_status"] = "source_status_unknown"
                    item["source_status"] = "source_status_unknown"
                    item["information_status"], item["interpretation_limit"] = _information_status(
                        source_name, item
                    )

        if source_name == "evidence_observations" and items and "supersedes_observation_id" in table.c:
            selected_ids = [
                str(item["id"]) for item in items
                if item.get("id") is not None
            ]
            if selected_ids:
                try:
                    with db.begin_nested():
                        supersession_rows = db.execute(
                            select(table.c.id, table.c.supersedes_observation_id).where(
                                table.c.person_id == str(person_id),
                                table.c.supersedes_observation_id.in_(selected_ids),
                            )
                        ).mappings().all()
                    superseded_by: dict[str, list[str]] = {}
                    for row in supersession_rows:
                        target_id = str(row.get("supersedes_observation_id") or "")
                        correction_id = str(row.get("id") or "")
                        if target_id and correction_id:
                            superseded_by.setdefault(target_id, []).append(correction_id)
                    for item in items:
                        correction_ids = superseded_by.get(str(item.get("id") or ""), [])
                        if correction_ids:
                            item["superseded_by_observation_ids"] = correction_ids
                            item["information_status"], item["interpretation_limit"] = _information_status(
                                source_name, item
                            )
                except SQLAlchemyError:
                    for item in items:
                        item["information_status"] = "observation_currentness_unknown"
                        item["interpretation_limit"] = (
                            "The correction history for this observation could not be checked. "
                            "Do not assume this is the latest version."
                        )
                    sources[source_name] = {
                        "status": "partial",
                        "table": table_name,
                        "items": items,
                        "returned_count": len(items),
                        "candidate_count": candidate_count,
                        "candidate_scan_complete": False,
                        "returned_history_complete": False,
                        "has_more": True,
                        "limit": limit,
                        "offset": source_offset,
                        "next_offset": source_offset + len(items),
                        "error_code": "observation_supersession_lookup_failed",
                        "selection": "incomplete_correction_history",
                        "interpretation_limit": (
                            "The observation correction history could not be checked. "
                            "Retrieved observations must not be treated as current versions."
                        ),
                    }
                    continue

        has_more = candidate_count > source_offset + len(items)
        next_offset = source_offset + len(items) if has_more else None
        sources[source_name] = {
            "status": "available" if items else "empty",
            "table": table_name,
            "items": items,
            "returned_count": len(items),
            "candidate_count": candidate_count,
            "candidate_scan_complete": query_scan,
            **({"dependency_review": dependency_review_metadata} if dependency_review_metadata is not None else {}),
            # A completed database scan may still return only a ranked page.
            "returned_history_complete": bool(query_scan and source_offset == 0 and not has_more),
            "has_more": has_more,
            "limit": limit,
            "offset": source_offset,
            "next_offset": next_offset,
            "selection": (
                "full_history_ranked_page" if include_all_history and direct_terms else
                "full_history_exact_count_ordered_page" if exact_ordered_history else
                "ranked_query_matches_page" if query_scan and direct_terms else
                "complete_temporal_window_page" if temporal_window else
                "recent_records_page"
            ),
        }

    # Project explicit typed care-record relationships as a separate,
    # person-scoped source. A relationship row is not enough: both endpoints
    # must resolve to canonical records owned by this same care recipient.
    if only_sources is None or "relationships" in only_sources:
        relationship_table = metadata.tables.get("care_record_relationships")
        relationship_columns = set(relationship_table.c.keys()) if relationship_table is not None else set()
        relationship_required = {
            "id", "person_id", "source_type", "source_id", "relationship_type",
            "relationship_version", "target_type", "target_id", "provenance", "created_at",
        }
        if relationship_table is None or not relationship_required.issubset(relationship_columns):
            sources["relationships"] = {
                "status": "unavailable_schema",
                "table": "care_record_relationships",
                "items": [],
                "returned_count": 0,
                "candidate_count": None,
                "candidate_scan_complete": False,
                "returned_history_complete": False,
                "has_more": False,
                "limit": 0,
                "offset": 0,
                "error_code": "relationship_schema_unavailable",
                "interpretation_limit": (
                    "Care-record relationships could not be checked. Do not infer that "
                    "two care records are connected or unrelated."
                ),
            }
        else:
            relationship_offset = max(0, int(source_offsets.get("relationships", 0) or 0))
            relationship_limit = max(1, min(int(limit_per_source) * 10, 500))
            try:
                relationship_count = int(db.execute(
                    select(func.count()).select_from(relationship_table).where(
                        relationship_table.c.person_id == str(person_id)
                    )
                ).scalar_one())
                relationship_rows = [
                    dict(row) for row in db.execute(
                        select(
                            relationship_table.c.id,
                            relationship_table.c.source_type,
                            relationship_table.c.source_id,
                            relationship_table.c.relationship_type,
                            relationship_table.c.relationship_version,
                            relationship_table.c.target_type,
                            relationship_table.c.target_id,
                            relationship_table.c.provenance,
                            relationship_table.c.created_by_caregiver_id,
                            relationship_table.c.created_at,
                        ).where(
                            relationship_table.c.person_id == str(person_id)
                        ).order_by(
                            relationship_table.c.created_at.asc(),
                            relationship_table.c.relationship_version.asc(),
                            relationship_table.c.id.asc(),
                        ).offset(relationship_offset).limit(relationship_limit)
                    ).mappings().all()
                ]
                endpoint_table_by_type = {
                    "care_event": "care_events", "event": "care_events",
                    "care_assertion": "care_assertions", "assertion": "care_assertions",
                    "evidence": "evidence",
                    "evidence_observation": "evidence_observations", "observation": "evidence_observations",
                    "situation": "situations", "care_fact": "care_facts", "fact": "care_facts",
                    "care_decision": "care_decisions", "decision": "care_decisions",
                    "care_decision_outcome": "decision_outcomes", "decision_outcome": "decision_outcomes",
                    "care_action_outcome": "care_action_outcomes", "action_outcome": "care_action_outcomes",
                    "change": "changes", "open_question": "open_questions",
                    "information_gap": "information_gaps", "delta_item": "care_delta_items",
                    "integrity_finding": "care_integrity_findings",
                    "care_uncertainty": "care_uncertainties", "uncertainty": "care_uncertainties",
                    "care_conflict": "care_conflicts", "conflict": "care_conflicts",
                    "caregiver_context": "caregiver_contexts", "caregiver_perspective": "caregiver_perspectives",
                    "caregiver_observation": "caregiver_observations",
                    "care_correction": "care_corrections", "correction": "care_corrections",
                    "record_change_set": "care_record_change_sets", "care_record_change_set": "care_record_change_sets",
                    "record_change_item": "care_record_change_items", "care_record_change_item": "care_record_change_items",
                    "record_amendment": "record_amendments", "amendment": "record_amendments",
                    "care_record_retraction": "care_record_retractions", "record_retraction": "care_record_retractions",
                    "living_care_record": "living_care_records", "living_record": "living_care_records",
                    "appointment": "appointments", "appointment_workspace": "appointment_workspace_records",
                    "handoff_draft": "handoff_drafts",
                }
                endpoint_ids_by_table: dict[str, set[str]] = {}
                for relationship in relationship_rows:
                    for side in ("source", "target"):
                        endpoint_type = str(relationship.get(f"{side}_type") or "").casefold()
                        endpoint_id = str(relationship.get(f"{side}_id") or "")
                        endpoint_table = endpoint_table_by_type.get(endpoint_type)
                        if endpoint_table and endpoint_id and endpoint_table in metadata.tables:
                            endpoint_ids_by_table.setdefault(endpoint_table, set()).add(endpoint_id)
                verified_endpoint_ids: dict[str, set[str]] = {}
                endpoint_details_by_table: dict[str, dict[str, dict[str, Any]]] = {}
                endpoint_table_checked: set[str] = set()
                for endpoint_table_name, endpoint_ids in endpoint_ids_by_table.items():
                    endpoint_table = metadata.tables[endpoint_table_name]
                    if not {"id", "person_id"}.issubset(endpoint_table.c.keys()):
                        continue
                    endpoint_table_checked.add(endpoint_table_name)
                    label_fields = (
                        "title", "name", "label", "subject_label", "subject",
                        "field", "attribute", "fact_type", "event_type",
                    )
                    description_fields = (
                        "description", "decision_text", "source_text", "value_text",
                        "fact_value", "asserted_value", "summary", "notes",
                    )
                    event_time_fields = ("occurred_at", "observed_at", "decided_at", "scheduled_at", "effective_at")
                    recorded_time_fields = ("recorded_at", "reported_at", "created_at", "uploaded_at")
                    status_fields = ("status", "record_status", "assertion_status", "decision_status", "epistemic_status", "epistemic_state")
                    selected_names = ["id"] + [
                        name for name in (*label_fields, *description_fields, *event_time_fields, *recorded_time_fields, *status_fields)
                        if name in endpoint_table.c
                    ]
                    endpoint_rows = db.execute(
                        select(*(endpoint_table.c[name] for name in dict.fromkeys(selected_names))).where(
                            endpoint_table.c.person_id == str(person_id),
                            endpoint_table.c.id.in_(sorted(endpoint_ids)),
                        )
                    ).mappings().all()
                    verified_endpoint_ids[endpoint_table_name] = set()
                    endpoint_details_by_table[endpoint_table_name] = {}
                    for endpoint_row in endpoint_rows:
                        endpoint_id = str(endpoint_row.get("id") or "")
                        if not endpoint_id:
                            continue
                        verified_endpoint_ids[endpoint_table_name].add(endpoint_id)
                        label = next(
                            (str(endpoint_row.get(name)).strip() for name in label_fields
                             if endpoint_row.get(name) is not None and str(endpoint_row.get(name)).strip()),
                            None,
                        )
                        kind = next(
                            (str(endpoint_row.get(name)).strip() for name in ("event_type", "fact_type", "assertion_kind")
                             if endpoint_row.get(name) is not None and str(endpoint_row.get(name)).strip()),
                            None,
                        )
                        if not label and kind:
                            label = kind.replace("_", " ").strip().capitalize() + " record"
                        if not label:
                            label = "Care record item"
                        description = next(
                            (str(endpoint_row.get(name)).strip() for name in description_fields
                             if endpoint_row.get(name) is not None and str(endpoint_row.get(name)).strip()),
                            None,
                        )
                        def _relationship_iso(value: Any):
                            return value.isoformat() if hasattr(value, "isoformat") else str(value) if value is not None else None
                        endpoint_details_by_table[endpoint_table_name][endpoint_id] = {
                            "id": endpoint_id,
                            "record_type": endpoint_table_name,
                            "label": label[:120],
                            "description": description[:240] if description else None,
                            "event_time": next((_relationship_iso(endpoint_row.get(name)) for name in event_time_fields if endpoint_row.get(name) is not None), None),
                            "recorded_time": next((_relationship_iso(endpoint_row.get(name)) for name in recorded_time_fields if endpoint_row.get(name) is not None), None),
                            "status": next((str(endpoint_row.get(name)) for name in status_fields if endpoint_row.get(name) is not None), None),
                        }
                for relationship in relationship_rows:
                    for side in ("source", "target"):
                        endpoint_type = str(relationship.get(f"{side}_type") or "").casefold()
                        endpoint_id = str(relationship.get(f"{side}_id") or "")
                        endpoint_table_name = endpoint_table_by_type.get(endpoint_type)
                        if not endpoint_table_name:
                            state = "unsupported_endpoint_type"
                        elif endpoint_table_name not in endpoint_table_checked:
                            state = "endpoint_validation_unavailable"
                        elif endpoint_id in verified_endpoint_ids.get(endpoint_table_name, set()):
                            state = "verified_same_person"
                        else:
                            state = "not_found_in_same_person"
                        relationship[f"{side}_endpoint_status"] = state
                        relationship[f"{side}_endpoint"] = (
                            endpoint_details_by_table.get(endpoint_table_name, {}).get(endpoint_id)
                            if endpoint_table_name and state == "verified_same_person" else None
                        )
                relationship_has_more = relationship_count > relationship_offset + len(relationship_rows)
                sources["relationships"] = {
                    "status": (
                        "partial" if relationship_has_more else
                        "available" if relationship_rows else
                        "empty"
                    ),
                    "table": "care_record_relationships",
                    "items": relationship_rows,
                    "returned_count": len(relationship_rows),
                    "candidate_count": relationship_count,
                    "candidate_scan_complete": not relationship_has_more,
                    "returned_history_complete": relationship_offset == 0 and not relationship_has_more,
                    "has_more": relationship_has_more,
                    "limit": relationship_limit,
                    "offset": relationship_offset,
                    "next_offset": relationship_offset + len(relationship_rows) if relationship_has_more else None,
                    "selection": "person_scoped_versioned_relationship_history",
                    "interpretation_limit": (
                        "Only relationships whose two endpoints resolve to records in this same "
                        "care record can be treated as active links. A relationship describes an "
                        "association, not causation."
                    ),
                }
            except Exception:
                logger.exception("Care-record relationship projection failed for person %s", person_id)
                sources["relationships"] = {
                    "status": "partial",
                    "table": "care_record_relationships",
                    "items": [],
                    "returned_count": 0,
                    "candidate_count": None,
                    "candidate_scan_complete": False,
                    "returned_history_complete": False,
                    "has_more": False,
                    "limit": relationship_limit,
                    "offset": relationship_offset,
                    "error_code": "relationship_projection_failed",
                    "interpretation_limit": (
                        "Care-record relationships could not be fully checked. Do not infer "
                        "that two care records are connected or unrelated."
                    ),
                }

    # Decision outcomes are only meaningful when their parent decision and
    # every cited source resolve inside the same care record. This protects
    # downstream outcome understanding from legacy/direct-SQL misbinding.
    if only_sources is None or "decision_outcomes" in only_sources or "decisions" in only_sources:
        outcome_source = sources.get("decision_outcomes")
        decision_source = sources.get("decisions")
        decision_items = (
            decision_source.get("items") or []
            if isinstance(decision_source, dict) else []
        )
        outcome_items = (
            outcome_source.get("items") or []
            if isinstance(outcome_source, dict) else []
        )
        if decision_items or outcome_items:
            decision_table = metadata.tables.get("care_decisions")
            evidence_table = metadata.tables.get("evidence")
            event_table = metadata.tables.get("care_events")

            def _reference_ids(value: Any) -> list[str]:
                if isinstance(value, str):
                    try:
                        value = json.loads(value)
                    except (TypeError, ValueError):
                        return []
                if not isinstance(value, (list, tuple, set)):
                    return []
                return list(dict.fromkeys(
                    str(item).strip() for item in value
                    if isinstance(item, (str, int)) and str(item).strip()
                ))

            decision_ids = {
                str(item.get("decision_id") or "").strip()
                for item in outcome_items if isinstance(item, dict) and item.get("decision_id")
            }
            decision_ids.discard("")
            verified_decision_ids: set[str] = set()
            if (
                decision_table is not None
                and {"id", "person_id"}.issubset(decision_table.c.keys())
                and decision_ids
            ):
                verified_decision_ids = {
                    str(row[0]) for row in db.execute(
                        select(decision_table.c.id).where(
                            decision_table.c.person_id == str(person_id),
                            decision_table.c.id.in_(sorted(decision_ids)),
                        )
                    ).all()
                }

            all_evidence_ids = {
                evidence_id
                for item in list(outcome_items) + list(decision_items)
                if isinstance(item, dict)
                for evidence_id in _reference_ids(item.get("evidence_ids"))
            }
            all_event_ids = {
                event_id
                for item in outcome_items if isinstance(item, dict)
                for event_id in _reference_ids(item.get("source_event_ids"))
            }
            verified_evidence_ids: set[str] = set()
            evidence_validation_available = (
                evidence_table is not None
                and {"id", "person_id"}.issubset(evidence_table.c.keys())
            )
            if all_evidence_ids and evidence_validation_available:
                conditions = [
                    evidence_table.c.person_id == str(person_id),
                    evidence_table.c.id.in_(sorted(all_evidence_ids)),
                ]
                if "evidence_status" in evidence_table.c:
                    conditions.append(or_(
                        evidence_table.c.evidence_status.is_(None),
                        func.lower(evidence_table.c.evidence_status) != "deleted_by_caregiver",
                    ))
                verified_evidence_ids = {
                    str(row[0]) for row in db.execute(
                        select(evidence_table.c.id).where(*conditions)
                    ).all()
                }
            verified_event_ids: set[str] = set()
            event_validation_available = (
                event_table is not None
                and {"id", "person_id"}.issubset(event_table.c.keys())
            )
            if all_event_ids and event_validation_available:
                verified_event_ids = {
                    str(row[0]) for row in db.execute(
                        select(event_table.c.id).where(
                            event_table.c.person_id == str(person_id),
                            event_table.c.id.in_(sorted(all_event_ids)),
                        )
                    ).all()
                }

            for item in decision_items:
                if not isinstance(item, dict):
                    continue
                evidence_ids = _reference_ids(item.get("evidence_ids"))
                item["evidence_reference_status"] = (
                    "not_provided" if not evidence_ids else
                    "verified_same_person" if evidence_validation_available and set(evidence_ids).issubset(verified_evidence_ids) else
                    "not_found_or_unavailable"
                )
                item["unresolved_evidence_ids"] = sorted(set(evidence_ids) - verified_evidence_ids)

            for item in outcome_items:
                if not isinstance(item, dict):
                    continue
                decision_id = str(item.get("decision_id") or "").strip()
                item["decision_link_status"] = (
                    "verified_same_person" if decision_id in verified_decision_ids
                    else "not_found_in_same_person" if decision_table is not None
                    else "decision_validation_unavailable"
                )
                evidence_ids = _reference_ids(item.get("evidence_ids"))
                item["evidence_reference_status"] = (
                    "not_provided" if not evidence_ids else
                    "verified_same_person" if evidence_validation_available and set(evidence_ids).issubset(verified_evidence_ids) else
                    "not_found_or_unavailable"
                )
                item["unresolved_evidence_ids"] = sorted(set(evidence_ids) - verified_evidence_ids)
                event_ids = _reference_ids(item.get("source_event_ids"))
                item["source_event_reference_status"] = (
                    "not_provided" if not event_ids else
                    "verified_same_person" if event_validation_available and set(event_ids).issubset(verified_event_ids) else
                    "not_found_or_unavailable"
                )
                item["unresolved_source_event_ids"] = sorted(set(event_ids) - verified_event_ids)

    # Resolve transitive claim dependencies against the complete same-person
    # assertion graph, not merely the bounded page returned to the caller.
    # This is a read-time currentness overlay: it never edits caregiver claims
    # or rewrites append-only human assessments.
    assertion_source = sources.get("assertions")
    assessment_source = sources.get("claim_assessments")
    assertion_table = metadata.tables.get("care_assertions")
    dependency_table = metadata.tables.get("evidence_claim_dependencies")
    proposal_table = metadata.tables.get("ai_output_lcr_proposals")
    assertion_items = assertion_source.get("items", []) if assertion_source else []
    assessment_items = assessment_source.get("items", []) if assessment_source else []
    has_claim_items = bool(assertion_items or assessment_items) or (
        (only_sources is None or "assertions" in only_sources)
        and assertion_table is not None
    )
    all_assertions: list[dict[str, Any]] = []
    if has_claim_items:
        dependency_schema_ready = (
            dependency_table is not None
            and {"person_id", "claim_id", "depends_on_claim_id", "dependency_type"}.issubset(dependency_table.c.keys())
            and assertion_table is not None
            and {"id", "person_id", "assertion_status"}.issubset(assertion_table.c.keys())
        )
        if dependency_schema_ready:
            try:
                assertion_columns = [assertion_table.c.id, assertion_table.c.assertion_status]
                if "recorded_at" in assertion_table.c:
                    assertion_columns.append(assertion_table.c.recorded_at)
                assertion_rows_for_currentness = db.execute(
                    select(*assertion_columns).where(
                        assertion_table.c.person_id == str(person_id)
                    )
                ).mappings().all()
                assertion_statuses = {
                    str(row.get("id")): str(row.get("assertion_status") or "")
                    for row in assertion_rows_for_currentness if row.get("id") is not None
                }
                assertion_times = {
                    str(row.get("id")): row.get("recorded_at")
                    for row in assertion_rows_for_currentness
                    if row.get("id") is not None and row.get("recorded_at") is not None
                }
                dependency_rows = [
                    dict(row)
                    for row in db.execute(
                        select(
                            dependency_table.c.claim_id,
                            dependency_table.c.depends_on_claim_id,
                            dependency_table.c.dependency_type,
                        ).where(dependency_table.c.person_id == str(person_id))
                    ).mappings().all()
                ]
                evidence_table = metadata.tables.get("evidence")
                event_table = metadata.tables.get("care_events")
                evidence_schema_ready = evidence_table is not None and {"id", "person_id", "evidence_status", "epistemic_status"}.issubset(evidence_table.c.keys())
                event_schema_ready = event_table is not None and {"id", "person_id", "status"}.issubset(event_table.c.keys())
                proposal_schema_ready = (
                    proposal_table is not None
                    and {"id", "person_id", "caregiver_id", "proposal_type", "status",
                         "source_event_ids_json", "source_evidence_ids_json",
                         "source_message_id", "source_conversation_id"}.issubset(proposal_table.c.keys())
                )
                all_assertions = db.execute(
                    select(
                        assertion_table.c.id,
                        assertion_table.c.assertion_status,
                        *([assertion_table.c.source_event_id] if "source_event_id" in assertion_table.c else []),
                        *([assertion_table.c.evidence_ids] if "evidence_ids" in assertion_table.c else []),
                        *([assertion_table.c.source_message_id] if "source_message_id" in assertion_table.c else []),
                        *([assertion_table.c.source_conversation_id] if "source_conversation_id" in assertion_table.c else []),
                        *([assertion_table.c.source_proposal_id] if "source_proposal_id" in assertion_table.c else []),
                        *([assertion_table.c.created_by_caregiver_id] if "created_by_caregiver_id" in assertion_table.c else []),
                        *([assertion_table.c.epistemic_state] if "epistemic_state" in assertion_table.c else []),
                        *([assertion_table.c.source_label] if "source_label" in assertion_table.c else []),
                        *([assertion_table.c.source_text] if "source_text" in assertion_table.c else []),
                        *([assertion_table.c.subject_type] if "subject_type" in assertion_table.c else []),
                        *([assertion_table.c.subject_id] if "subject_id" in assertion_table.c else []),
                        *([assertion_table.c.field] if "field" in assertion_table.c else []),
                        *([assertion_table.c.assertion_kind] if "assertion_kind" in assertion_table.c else []),
                        *([assertion_table.c.asserted_value] if "asserted_value" in assertion_table.c else []),
                        *([assertion_table.c.source_context] if "source_context" in assertion_table.c else []),
                        *([assertion_table.c.observed_at] if "observed_at" in assertion_table.c else []),
                        *([assertion_table.c.event_time_text] if "event_time_text" in assertion_table.c else []),
                        *([assertion_table.c.recorded_at] if "recorded_at" in assertion_table.c else []),
                    ).where(assertion_table.c.person_id == str(person_id))
                ).mappings().all()
                source_evidence_ids = set()
                source_event_ids = set()
                source_message_ids = set()
                source_proposal_ids = {
                    str(row.get("source_proposal_id"))
                    for row in all_assertions if row.get("source_proposal_id")
                }
                proposal_rows = []
                if source_proposal_ids and proposal_schema_ready:
                    proposal_rows = [dict(row) for row in db.execute(
                        select(
                            proposal_table.c.id,
                            proposal_table.c.person_id,
                            proposal_table.c.caregiver_id,
                            proposal_table.c.proposal_type,
                            proposal_table.c.status,
                            proposal_table.c.source_event_ids_json,
                            proposal_table.c.source_evidence_ids_json,
                            proposal_table.c.source_message_id,
                            proposal_table.c.source_conversation_id,
                            *([proposal_table.c.proposal_version] if "proposal_version" in proposal_table.c else []),
                        ).where(
                            proposal_table.c.person_id == str(person_id),
                            proposal_table.c.id.in_(sorted(source_proposal_ids)),
                        )
                    ).mappings().all()]
                for proposal_row in proposal_rows:
                    proposal_event_values = proposal_row.get("source_event_ids_json") or []
                    proposal_evidence_values = proposal_row.get("source_evidence_ids_json") or []
                    if isinstance(proposal_event_values, str):
                        try:
                            proposal_event_values = json.loads(proposal_event_values)
                        except (TypeError, ValueError):
                            proposal_event_values = []
                    if isinstance(proposal_evidence_values, str):
                        try:
                            proposal_evidence_values = json.loads(proposal_evidence_values)
                        except (TypeError, ValueError):
                            proposal_evidence_values = []
                    if isinstance(proposal_event_values, (list, tuple, set)):
                        source_event_ids.update(str(value) for value in proposal_event_values if value)
                    if isinstance(proposal_evidence_values, (list, tuple, set)):
                        source_evidence_ids.update(str(value) for value in proposal_evidence_values if value)
                    if proposal_row.get("source_message_id"):
                        source_message_ids.add(str(proposal_row["source_message_id"]))
                for row in all_assertions:
                    raw_ids = row.get("evidence_ids")
                    if isinstance(raw_ids, str):
                        try:
                            raw_ids = json.loads(raw_ids)
                        except (TypeError, ValueError):
                            raw_ids = []
                    if isinstance(raw_ids, (list, tuple, set)):
                        source_evidence_ids.update(str(value) for value in raw_ids if value)
                    if row.get("source_event_id"):
                        source_event_ids.add(str(row["source_event_id"]))
                    if row.get("source_message_id"):
                        source_message_ids.add(str(row["source_message_id"]))
                evidence_rows = []
                event_rows = []
                message_rows = []
                if source_evidence_ids and evidence_schema_ready:
                    evidence_rows = [dict(row) for row in db.execute(
                        select(evidence_table.c.id, evidence_table.c.evidence_status, evidence_table.c.epistemic_status).where(
                            evidence_table.c.person_id == str(person_id),
                            evidence_table.c.id.in_(sorted(source_evidence_ids)),
                        )
                    ).mappings().all()]
                if source_event_ids and event_schema_ready:
                    event_rows = [dict(row) for row in db.execute(
                        select(event_table.c.id, event_table.c.status).where(
                            event_table.c.person_id == str(person_id),
                            event_table.c.id.in_(sorted(source_event_ids)),
                        )
                    ).mappings().all()]
                message_table = metadata.tables.get("conversation_messages")
                conversation_table = metadata.tables.get("conversation_sessions")
                message_schema_ready = (
                    message_table is not None
                    and conversation_table is not None
                    and {"id", "session_id", "role"}.issubset(message_table.c.keys())
                    and {"id", "person_id", "caregiver_id"}.issubset(conversation_table.c.keys())
                )
                if source_message_ids and message_schema_ready:
                    message_rows = [dict(row) for row in db.execute(
                        select(
                            message_table.c.id,
                            message_table.c.session_id,
                            message_table.c.role,
                            conversation_table.c.caregiver_id,
                        ).select_from(
                            message_table.join(
                                conversation_table,
                                conversation_table.c.id == message_table.c.session_id,
                            )
                        ).where(
                            conversation_table.c.person_id == str(person_id),
                            message_table.c.id.in_(sorted(source_message_ids)),
                        )
                    ).mappings().all()]
                source_states, source_blockers = _claim_source_lifecycle(
                    [dict(row) for row in all_assertions],
                    evidence_rows,
                    event_rows,
                    evidence_schema_ready=evidence_schema_ready,
                    event_schema_ready=event_schema_ready,
                    message_rows=message_rows,
                    message_schema_ready=message_schema_ready,
                    proposal_rows=proposal_rows,
                    proposal_schema_ready=proposal_schema_ready,
                )
                terminal_source_claims = {
                    claim_id for claim_id, state in source_states.items() if state == "blocked"
                }
                unknown_source_claims = {
                    claim_id for claim_id, state in source_states.items() if state == "unknown"
                }
                revision_times: dict[str, Any] = {}
                revision_table = metadata.tables.get("care_state_revisions")
                if revision_table is not None and {
                    "person_id", "target_type", "target_id", "changed_at"
                }.issubset(revision_table.c.keys()):
                    revision_rows = db.execute(
                        select(revision_table.c.target_id, revision_table.c.changed_at)
                        .where(
                            revision_table.c.person_id == str(person_id),
                            revision_table.c.target_type.in_(["care_assertions", "care_assertion"]),
                        )
                        .order_by(revision_table.c.changed_at.desc(), revision_table.c.target_id.asc())
                    ).mappings().all()
                    for revision_row in revision_rows:
                        target_id = str(revision_row.get("target_id") or "")
                        if target_id and target_id not in revision_times and revision_row.get("changed_at") is not None:
                            revision_times[target_id] = revision_row.get("changed_at")
                temporally_stale_claims = _claim_dependency_temporal_staleness(
                    assertion_times, dependency_rows, revision_times,
                )
                blocker_statuses = {
                    **assertion_statuses,
                    **{claim_id: "withdrawn" for claim_id in terminal_source_claims},
                    **{claim_id: "withdrawn" for claim_id in temporally_stale_claims},
                }
                blockers = _claim_dependency_blockers(blocker_statuses, dependency_rows)
                for stale_claim_id in temporally_stale_claims:
                    blockers.setdefault(stale_claim_id, [stale_claim_id])
                unknowns = _claim_dependency_unknowns(
                    unknown_source_claims, dependency_rows, assertion_statuses,
                    blocked_source_ids=set(blockers),
                )
                terminal_assertion_statuses = {"rejected", "superseded", "retracted", "withdrawn"}
                for item in assertion_items:
                    if not isinstance(item, dict):
                        continue
                    claim_id = str(item.get("id") or "")
                    if not claim_id:
                        item["dependency_currentness"] = "unknown"
                    elif str(item.get("assertion_status") or "").casefold() in terminal_assertion_statuses:
                        # The claim's own lifecycle already makes it historical.
                        # Do not let missing dependency metadata rewrite that state.
                        continue
                    elif claim_id in blockers:
                        item["dependency_currentness"] = "blocked"
                    elif claim_id in unknowns or claim_id not in assertion_statuses:
                        item["dependency_currentness"] = "unknown"
                    else:
                        item["dependency_currentness"] = "current"
                    item["dependency_blocker_claim_ids"] = list(blockers.get(claim_id, []))
                    item["dependency_unknown_source_claim_ids"] = list(unknowns.get(claim_id, []))
                    item["dependency_temporally_stale"] = claim_id in temporally_stale_claims
                    item["dependency_currentness_reason"] = (
                        "upstream_revision_newer"
                        if claim_id in temporally_stale_claims
                        else "dependency_source_blocked"
                        if claim_id in blockers
                        else "dependency_source_unavailable"
                        if claim_id in unknowns or claim_id not in assertion_statuses
                        else "lineage_checked"
                    )
                    item["information_status"], item["interpretation_limit"] = _information_status(
                        "assertions", item
                    )

                for item in assessment_items:
                    if not isinstance(item, dict):
                        continue
                    claim_id = str(item.get("claim_id") or "")
                    if not claim_id or claim_id not in assertion_statuses:
                        item["dependency_currentness"] = "unknown"
                    elif claim_id in blockers:
                        item["dependency_currentness"] = "blocked"
                    elif claim_id in unknowns:
                        item["dependency_currentness"] = "unknown"
                    else:
                        item["dependency_currentness"] = "current"
                    item["dependency_blocker_claim_ids"] = list(blockers.get(claim_id, []))
                    item["dependency_unknown_source_claim_ids"] = list(unknowns.get(claim_id, []))
                    item["dependency_temporally_stale"] = claim_id in temporally_stale_claims
                    item["dependency_currentness_reason"] = (
                        "upstream_revision_newer"
                        if claim_id in temporally_stale_claims
                        else "dependency_source_blocked"
                        if claim_id in blockers
                        else "dependency_source_unavailable"
                        if claim_id in unknowns or claim_id not in assertion_statuses
                        else "lineage_checked"
                    )
                    item["information_status"], item["interpretation_limit"] = _information_status(
                        "claim_assessments", item
                    )
            except SQLAlchemyError:
                logger.exception(
                    "LCR claim dependency currentness assessment failed for person %s",
                    person_id,
                )
                _mark_source_enrichment_partial(
                    sources, "assertions",
                    error_code="claim_dependency_assessment_failed",
                    interpretation_limit=(
                        "Claim dependency currentness could not be fully checked. "
                        "Preserve these claims, but do not present them as current."
                    ),
                )
                _mark_source_enrichment_partial(
                    sources, "claim_assessments",
                    error_code="claim_dependency_assessment_failed",
                    interpretation_limit=(
                        "Claim assessment dependencies could not be fully checked. "
                        "Preserve the review history, but do not treat it as current support."
                    ),
                )
                for item in assertion_items:
                    if isinstance(item, dict):
                        item["dependency_currentness"] = "unknown"
                        item["information_status"], item["interpretation_limit"] = _information_status(
                            "assertions", item
                        )
                for item in assessment_items:
                    if isinstance(item, dict):
                        item["dependency_currentness"] = "unknown"
                        item["information_status"], item["interpretation_limit"] = _information_status(
                            "claim_assessments", item
                        )
        else:
            _mark_source_enrichment_partial(
                sources, "assertions",
                error_code="claim_dependency_schema_unavailable",
                interpretation_limit=(
                    "Claim dependency storage is unavailable. The source lineage cannot be verified, "
                    "so these claims must not be presented as current."
                ),
            )
            _mark_source_enrichment_partial(
                sources, "claim_assessments",
                error_code="claim_dependency_schema_unavailable",
                interpretation_limit=(
                    "Claim dependency storage is unavailable. Preserve assessment history, "
                    "but do not treat the assessment as current support."
                ),
            )
            for item in assertion_items:
                if isinstance(item, dict):
                    item["dependency_currentness"] = "unknown"
                    item["information_status"], item["interpretation_limit"] = _information_status(
                        "assertions", item
                    )
            for item in assessment_items:
                if isinstance(item, dict):
                    item["dependency_currentness"] = "unknown"
                    item["information_status"], item["interpretation_limit"] = _information_status(
                        "claim_assessments", item
                    )
    # Semantic relationship discovery is a read-only review overlay over the
    # complete same-person assertion set, not just the bounded page returned to
    # the caller. It never creates dependencies or resolves conflicting reports.
    semantic_relationship_evaluation: dict[str, Any] = {
        "status": "not_evaluated",
        "candidate_count": 0,
        "candidates": [],
        "truncated": False,
        "interpretation_limit": "Semantic relationship discovery was not requested or no complete assertion source was available.",
    }
    assertions_requested = only_sources is None or "assertions" in only_sources
    if assertions_requested and all_assertions:
        try:
            semantic_relationship_evaluation = evaluate_semantic_relationship_candidates(
                all_assertions,
                person_id=str(person_id),
                max_event_gap_days=14,
                minimum_token_overlap=0.12,
                max_pairs=10000,
            )

            # Correction-triggered semantic review events are separate from
            # explicit dependency edges. Rehydrate them here so a superseded
            # source assertion remains visible as a review candidate without
            # being reintroduced as current evidence.
            reassessment_table = metadata.tables.get("care_dependency_reassessments")
            candidate_review_rows: list[dict[str, Any]] = []
            if (
                reassessment_table is not None
                and {
                    "id", "person_id", "dependent_type", "dependent_id", "outcome_status",
                    "supersedes_id", "review_rationale", "created_at",
                }.issubset(reassessment_table.c.keys())
            ):
                candidate_review_rows = [
                    dict(row) for row in db.execute(
                        select(
                            reassessment_table.c.id,
                            reassessment_table.c.dependent_id,
                            reassessment_table.c.outcome_status,
                            reassessment_table.c.supersedes_id,
                            reassessment_table.c.review_rationale,
                            reassessment_table.c.created_at,
                        ).where(
                            reassessment_table.c.person_id == str(person_id),
                            reassessment_table.c.dependent_type == "semantic_relationship_candidate",
                        ).order_by(
                            reassessment_table.c.created_at.asc(),
                            reassessment_table.c.dependent_id.asc(),
                        )
                    ).mappings().all()
                ]
            reviewed_candidate_review_ids = {
                str(row.get("supersedes_id"))
                for row in candidate_review_rows
                if row.get("outcome_status") in {"reviewed_current", "reviewed_rejected", "reviewed_corrected"}
                and row.get("supersedes_id")
            }
            pending_candidate_ids: set[str] = set()
            reviewed_candidate_outcomes: dict[str, str] = {}
            latest_review_rationale: dict[str, dict[str, Any]] = {}
            for review_row in candidate_review_rows:
                candidate_id = str(review_row.get("dependent_id") or "")
                if not candidate_id:
                    continue
                outcome = str(review_row.get("outcome_status") or "")
                if outcome == "review_required" and str(review_row.get("id") or "") not in reviewed_candidate_review_ids:
                    pending_candidate_ids.add(candidate_id)
                elif outcome in {"reviewed_current", "reviewed_rejected", "reviewed_corrected"}:
                    reviewed_candidate_outcomes[candidate_id] = outcome
                if outcome == "review_required":
                    raw_rationale = review_row.get("review_rationale")
                    if isinstance(raw_rationale, str):
                        try:
                            raw_rationale = json.loads(raw_rationale)
                        except (TypeError, ValueError):
                            raw_rationale = {}
                    if isinstance(raw_rationale, dict):
                        latest_review_rationale[candidate_id] = raw_rationale
            review_state_by_candidate = {
                candidate_id: (
                    "correction_review_required" if candidate_id in pending_candidate_ids
                    else reviewed_candidate_outcomes.get(candidate_id, "review_candidate")
                )
                for candidate_id in (pending_candidate_ids | set(reviewed_candidate_outcomes))
            }

            all_assertions_by_id = {
                str(row.get("id")): row for row in all_assertions if row.get("id") is not None
            }
            candidates_by_id = {
                str(candidate.get("candidate_id")): candidate
                for candidate in semantic_relationship_evaluation.get("candidates", [])
                if candidate.get("candidate_id")
            }
            for candidate_id, review_state in review_state_by_candidate.items():
                if candidate_id in candidates_by_id:
                    candidate = candidates_by_id[candidate_id]
                    candidate["correction_review_status"] = review_state
                    candidate["correction_review_rationale"] = latest_review_rationale.get(candidate_id)
                    candidate["semantic_relationship_review_required"] = True
                    continue
                rationale = latest_review_rationale.get(candidate_id, {})
                left_id = str(rationale.get("left_assertion_id") or "")
                right_id = str(rationale.get("right_assertion_id") or "")
                if not left_id or not right_id:
                    continue
                if left_id not in all_assertions_by_id or right_id not in all_assertions_by_id:
                    continue
                candidate = {
                    "candidate_id": candidate_id,
                    "left_assertion_id": left_id,
                    "right_assertion_id": right_id,
                    "candidate_relation": rationale.get("candidate_relation") or "possible_related_reports",
                    "temporal_status": rationale.get("temporal_status") or "event_time_unresolved",
                    "event_gap_days": rationale.get("event_gap_days"),
                    "context_status": rationale.get("context_status") or "context_not_comparable",
                    "reporter_relation": rationale.get("reporter_relation") or "reporter_unknown",
                    "uncertainty_present": bool(rationale.get("uncertainty_present")),
                    "negation_mismatch": bool(rationale.get("negation_mismatch")),
                    "correction_review_status": review_state,
                    "correction_review_rationale": rationale,
                    "semantic_relationship_review_required": True,
                    "requires_human_review": True,
                    "does_not_establish_truth_or_causation": True,
                    "rehydrated_from_correction_review_ledger": True,
                }
                semantic_relationship_evaluation.setdefault("candidates", []).append(candidate)
                candidates_by_id[candidate_id] = candidate

            candidates_by_assertion: dict[str, list[dict[str, Any]]] = {}
            for candidate in semantic_relationship_evaluation.get("candidates", []):
                for assertion_id in (
                    candidate.get("left_assertion_id"),
                    candidate.get("right_assertion_id"),
                ):
                    if assertion_id:
                        candidates_by_assertion.setdefault(str(assertion_id), []).append(candidate)
            for item in assertion_items:
                if isinstance(item, dict) and item.get("id"):
                    item["semantic_relationship_candidates"] = candidates_by_assertion.get(str(item["id"]), [])
                    item["semantic_relationship_review_required"] = bool(item["semantic_relationship_candidates"])
            assertion_source = sources.get("assertions")
            if isinstance(assertion_source, dict):
                assertion_source["semantic_relationship_evaluation_status"] = semantic_relationship_evaluation.get("status")
                semantic_relationship_evaluation["candidate_count"] = len(semantic_relationship_evaluation.get("candidates", []))
                assertion_source["semantic_relationship_candidate_count"] = semantic_relationship_evaluation.get("candidate_count", 0)
                assertion_source["semantic_relationship_scan_complete"] = not bool(semantic_relationship_evaluation.get("truncated"))
        except Exception:
            logger.exception("LCR semantic relationship evaluation failed for person %s", person_id)
            semantic_relationship_evaluation = {
                "status": "unavailable",
                "candidate_count": 0,
                "candidates": [],
                "truncated": True,
                "interpretation_limit": "Semantic relationship evaluation failed; absence of candidates is not evidence that no relationship exists.",
            }

    # Preserve the canonical source envelope for downstream projections.
    # This is deliberately created only after all source enrichment is complete.
    result: dict[str, Any] = {
        "person_id": str(person_id),
        "caregiver_id": str(caregiver_id) if caregiver_id else None,
        "sources": sources,
        "query": query,
        "temporal_query": temporal_query,
        "temporal_window": temporal_window,
        "include_all_history": bool(include_all_history),
        "retrieval_limit_per_source": limit,
        "semantic_relationship_evaluation": semantic_relationship_evaluation,
    }

    # Behavioural intelligence consumes only source-attributed, non-retired
    # observations. It is descriptive and never promotes a care assertion.
    observation_source = sources.get("evidence_observations")
    observation_items = (
        observation_source.get("items") or []
        if isinstance(observation_source, dict) else []
    )
    evidence_source = sources.get("evidence")
    evidence_items = (
        evidence_source.get("items") or []
        if isinstance(evidence_source, dict) else []
    )
    evidence_status: dict[str, str] = {}
    for evidence_item in evidence_items:
        if not isinstance(evidence_item, dict) or not evidence_item.get("id"):
            continue
        evidence_status[str(evidence_item["id"])] = str(
            evidence_item.get("evidence_status") or evidence_item.get("status") or "source_status_unknown"
        ).casefold()
    for observation in observation_items:
        if not isinstance(observation, dict):
            continue
        evidence_id = str(observation.get("evidence_id") or "")
        if evidence_id:
            evidence_status.setdefault(
                evidence_id,
                str(observation.get("evidence_status") or observation.get("source_status") or "source_status_unknown").casefold(),
            )

    behavioural_rows: list[dict[str, Any]] = []
    blocked_observation_statuses = {
        "observation_source_review_blocked",
        "historical_observation_source_retired",
        "observation_source_currentness_unknown",
        "historical_observation",
    }
    for observation in observation_items:
        if not isinstance(observation, dict):
            continue
        evidence_id = str(observation.get("evidence_id") or "")
        source_status = str(observation.get("source_status") or "").casefold()
        information_status = str(observation.get("information_status") or "").casefold()
        if information_status in blocked_observation_statuses:
            continue
        if source_status in RETIRED_EVIDENCE_STATUSES or (
            evidence_id and evidence_status.get(evidence_id) in RETIRED_EVIDENCE_STATUSES
        ):
            continue
        if evidence_id and evidence_status.get(evidence_id) in {"missing_source", "source_status_unknown"}:
            continue
        row = dict(observation)
        row["person_id"] = str(person_id)
        row["source_record_id"] = str(row.get("id") or "")
        row["source_record_type"] = "evidence_observation"
        row["source_id"] = str(row.get("id") or row.get("evidence_id") or "")
        behavioural_rows.append(row)

    for assertion_item in assertion_items:
        if not isinstance(assertion_item, dict):
            continue
        projected = _accepted_companion_behavioral_row(
            assertion_item,
            person_id=str(person_id),
            evidence_status=evidence_status,
        )
        if projected is not None:
            behavioural_rows.append(projected)

    observations_requested = only_sources is None or "evidence_observations" in only_sources
    assertions_requested = only_sources is None or "assertions" in only_sources
    observation_available = (
        observations_requested
        and isinstance(observation_source, dict)
        and observation_source.get("status") in {"available", "empty", "partial"}
    )
    assertion_available = (
        assertions_requested
        and isinstance(assertion_source, dict)
        and assertion_source.get("status") in {"available", "empty", "partial"}
    )
    evidence_validation_incomplete = any(
        str(item.get("evidence_id") or "")
        and (
            str(item.get("source_status") or "").casefold() in {"missing_source", "source_status_unknown"}
            or str(item.get("evidence_id")) not in evidence_status
        )
        for item in observation_items if isinstance(item, dict)
    ) or any(
        str(item.get("evidence_ids") or "")
        and any(str(value) not in evidence_status for value in (item.get("evidence_ids") or []))
        for item in assertion_items if isinstance(item, dict)
    )

    if observation_available or assertion_available:
        def _behavioural_row_order(item: dict[str, Any]):
            occurred_at = _behavioural_sort_datetime(item.get("occurred_at"))
            recorded_at = _behavioural_sort_datetime(item.get("recorded_at"))
            return (
                occurred_at or datetime.min.replace(tzinfo=timezone.utc),
                recorded_at or datetime.min.replace(tzinfo=timezone.utc),
                str(item.get("id") or ""),
            )

        behavioural_rows.sort(key=_behavioural_row_order, reverse=True)
        from app.services.behavioral_intelligence import build_behavioral_intelligence
        result["behavioral_intelligence"] = build_behavioral_intelligence(
            behavioural_rows,
            person_id=str(person_id),
            truncated=(
                bool(observation_source and observation_source.get("has_more"))
                or bool(observation_source and observation_source.get("candidate_scan_complete") is not True)
                or bool(assertion_source and assertion_source.get("has_more"))
                or bool(assertion_source and assertion_source.get("candidate_scan_complete") is not True)
                or (observations_requested and not observation_available)
                or (assertions_requested and not assertion_available)
                or evidence_validation_incomplete
            ),
        )
    else:
        result["behavioral_intelligence"] = {
            "schema_version": "behavioural-intelligence.v1",
            "person_id": str(person_id),
            "status": "unavailable",
            "reason": "Person-scoped behavioural source observations were not available in this retrieval.",
            "behavioural_findings": [],
            "suspected_context_associations": [],
            "intervention_response_history": [],
            "possible_physical_or_medical_contributors": [],
            "coverage_and_uncertainty": {
                "observation_coverage": "unknown",
                "missing_data_is_not_absence": True,
                "causal_claims_permitted": False,
            },
        }

    behavioural_projection = result.get("behavioral_intelligence") or {}
    if behavioural_projection.get("status") != "unavailable":
        from app.services.behavioral_intelligence import (
            BEHAVIOURAL_COVERAGE_SUBJECT_TYPE,
            apply_subject_specific_observation_coverage,
        )
        from app.services.observation_coverage import assess_observation_coverage

        coverage_by_category = {}
        for finding in behavioural_projection.get("behavioural_findings", []):
            if not isinstance(finding, dict):
                continue
            category = str(finding.get("category") or "").strip()
            first_observed = _behavioural_sort_datetime(finding.get("first_observed_at"))
            last_observed = _behavioural_sort_datetime(finding.get("last_observed_at"))
            if not category or first_observed is None or last_observed is None or last_observed <= first_observed:
                continue
            coverage_by_category[category] = assess_observation_coverage(
                db,
                str(person_id),
                BEHAVIOURAL_COVERAGE_SUBJECT_TYPE,
                first_observed,
                last_observed,
                subject_id=category,
            )
        result["behavioral_intelligence"] = apply_subject_specific_observation_coverage(
            behavioural_projection, coverage_by_category
        )
        behavioural_projection = result["behavioral_intelligence"]
    if behavioural_projection.get("status") == "unavailable":
        result["behavioral_intelligence"]["cide_assessment"] = {
            "policy_version": "behavioral-cide-policy.v1",
            "status": "unavailable",
            "decision_authority": "advisory_only",
            "automatic_actions_taken": [],
            "care_record_writes": 0,
            "decision_candidates": [],
            "limitations": ["Behavioural source retrieval was unavailable; no CIDE review candidate was generated."],
        }
    else:
        from app.services.behavioral_cide import evaluate_behavioral_intelligence
        result["behavioral_intelligence"]["cide_assessment"] = evaluate_behavioral_intelligence(behavioural_projection)
    # Historical projection runs before the unified retrieval wrapper is
    # assembled. Seed only the server-authenticated person scope here so
    # person-scoped CareEvent rows (which have no subject columns) can be
    # attributed to the care recipient without guessing across people.
    result["retrieval_contract"] = {
        **(result.get("retrieval_contract") if isinstance(result.get("retrieval_contract"), dict) else {}),
        "person_scope": str(person_id),
    }
    if can_view_documents:
        _attach_lcr_source_lineage(db, result, str(person_id))
    else:
        result["evidence_lineage"] = {
            "status": "not_requested_permission",
            "seed_count": 0,
            "evidence_ids_considered": [],
            "scope_truncated": False,
            "review_required": False,
            "evidence_nodes_examined": 0,
            "relationship_records_examined": 0,
            "groups": [],
            "duplicate_candidates": [],
            "interpretation_limit": (
                "Source lineage was not retrieved because this view does not have permission "
                "to inspect document provenance."
            ),
        }
    lineage_scope_status = str(
        (result.get("evidence_lineage") or {}).get("status") or "unavailable"
    )
    for source in (result.get("sources") or {}).values():
        if not isinstance(source, dict):
            continue
        source["lineage_scope_status"] = lineage_scope_status
        source["lineage_scope_truncated"] = (
            (result.get("evidence_lineage") or {}).get("scope_truncated") is True
        )
        for item in source.get("items") or []:
            if isinstance(item, dict):
                item["lineage_scope_status"] = lineage_scope_status

    from app.services.historical_understanding import build_historical_understanding
    result["historical_understanding"] = build_historical_understanding(result, query=query)

    # Reuse the same full-history, person-scoped observation repository as the
    # dedicated functional-independence API. The ordinary LCR prompt page may
    # retrieve only a small recent slice; that slice is not a sound basis for
    # longitudinal ability comparisons.
    from app.services.functional_independence import build_functional_independence_intelligence
    from app.services.functional_independence_retrieval import (
        load_functional_independence_observations_with_coverage,
        load_functional_independence_baselines,
    )
    functional_source_requested = not (
        only_sources is not None and "evidence_observations" not in only_sources
    )
    if not functional_source_requested:
        # Source-filtered retrievals must not silently expand into a full
        # functional-history query outside the caller's requested source set.
        functional_rows = []
        functional_baselines = []
        functional_history_truncated = False
        functional_currentness_complete = False
        functional_retrieval_status = "not_requested"
    else:
        try:
            (
                functional_rows,
                functional_history_truncated,
                functional_currentness_complete,
            ) = load_functional_independence_observations_with_coverage(
                db,
                str(person_id),
                limit=2000,
            )
            functional_incomplete = (
                functional_history_truncated or not functional_currentness_complete
            )
            functional_baselines = load_functional_independence_baselines(
                db, str(person_id), source_rows=functional_rows,
                history_truncated=functional_incomplete,
                currentness_complete=functional_currentness_complete,
            )
            functional_retrieval_status = (
                "partial_currentness_unavailable" if not functional_currentness_complete
                else "partial_history_truncated" if functional_history_truncated
                else "available" if functional_rows
                else "empty"
            )
        except SQLAlchemyError:
            functional_rows = []
            functional_baselines = []
            functional_history_truncated = False
            functional_currentness_complete = False
            functional_retrieval_status = "unavailable"
    functional_incomplete = (
        functional_history_truncated or not functional_currentness_complete
    )
    result["functional_independence"] = build_functional_independence_intelligence(
        functional_rows,
        person_id=str(person_id),
        truncated=bool(functional_history_truncated),
        currentness_complete=bool(functional_currentness_complete),
        activity_baselines=functional_baselines,
    )
    result["functional_independence"]["retrieval_status"] = functional_retrieval_status
    result["functional_independence"]["history_complete"] = (
        functional_retrieval_status in {"available", "empty"}
    )
    result["functional_independence"]["history_truncated"] = bool(functional_history_truncated)
    result["functional_independence"]["assertion_currentness_check_complete"] = bool(
        functional_currentness_complete
    )
    result["functional_independence"]["source_coverage"] = {
        "functional_observation_history": (
            "not_requested" if not functional_source_requested
            else "partial_history_truncated" if functional_history_truncated
            else "available"
        ),
        "accepted_assertions": (
            "not_requested" if not functional_source_requested
            else "unavailable_currentness_check" if not functional_currentness_complete
            else "available"
        ),
    }
    if functional_retrieval_status == "unavailable":
        result["functional_independence"]["overall_interpretation"] = {
            **result["functional_independence"].get("overall_interpretation", {}),
            "status": "unavailable",
            "statement": "Structured activity observations could not be checked in this retrieval.",
            "unobserved_activities_are_unknown": True,
            "causation_assessed": False,
            "clinical_diagnosis_made": False,
        }

    from app.services.wellbeing_intelligence import build_wellbeing_assessment
    wellbeing_source = (result.get("sources") or {}).get("evidence_observations")
    result["wellbeing_intelligence"] = build_wellbeing_assessment(wellbeing_source)

    from app.services.person_understanding import build_person_understanding_projection
    result["person_understanding"] = build_person_understanding_projection(
        person_id=str(person_id),
        historical_understanding=result["historical_understanding"],
        behavioral_intelligence=result.get("behavioral_intelligence"),
        functional_independence=result.get("functional_independence"),
        wellbeing_intelligence=result.get("wellbeing_intelligence"),
        caregiver_id=str(caregiver_id) if caregiver_id else None,
    )
    return result


def _prompt_safe_person_understanding(value: Any) -> dict[str, Any]:
    """Expose a bounded domain map to Companion without duplicating raw LCR history."""
    if not isinstance(value, dict):
        return {"engine_version": None, "status": "unavailable", "dimensions": {}}

    def compact(rows, limit=1):
        output = []
        if not isinstance(rows, list):
            return output
        for row in rows[:limit]:
            if not isinstance(row, dict):
                continue
            item = {}
            for key in (
                "record_id", "source_type", "subject_type", "subject_id", "field",
                "content", "claim_type", "person_voice_category",
                "person_voice_attribution", "epistemic_status",
                "promotion_attributed", "reporter_attributed",
                "event_time", "recorded_at", "evidence_ids", "source_record_ids",
                "baseline_state", "state_value", "coverage_status",
                "history_completeness", "interpretation_limit",
            ):
                if key not in row:
                    continue
                field = row[key]
                if key in {"content", "state_value", "interpretation_limit"} and isinstance(field, str):
                    field = field[:320]
                elif key in {"evidence_ids", "source_record_ids"} and isinstance(field, list):
                    field = field[:4]
                elif key == "person_voice_attribution" and isinstance(field, dict):
                    field = {
                        nested_key: (
                            str(nested_value)[:200] if isinstance(nested_value, str)
                            else nested_value[:3] if isinstance(nested_value, list)
                            else nested_value
                        )
                        for nested_key, nested_value in field.items()
                        if nested_key in {
                            "category", "source_kind", "contributor_label",
                            "communication_method", "communication_certainty",
                            "currentness", "wording_status", "support_used", "record_kind",
                            "decision_under_consideration", "decision_context",
                            "participation", "person_expression", "outcome",
                            "relationship_to_wishes", "rationale",
                            "unresolved_questions", "assent_inferred",
                            "interpretation_limit",
                        }
                    }
                item[key] = field
            output.append(item)
        return output

    dimensions = {}
    raw_dimensions = value.get("dimensions") if isinstance(value.get("dimensions"), dict) else {}
    for name in MONITORING_DIMENSIONS:
        row = raw_dimensions.get(name) if isinstance(raw_dimensions.get(name), dict) else {}
        activity = row.get("reporting_activity") if isinstance(row.get("reporting_activity"), dict) else {}
        dimensions[name] = {
            "status": row.get("status", "unknown"),
            "baseline_status": row.get("baseline_status", "unknown"),
            "evidence_record_count": row.get("evidence_record_count", 0),
            "reporting_activity": {
                "record_count": activity.get("record_count", 0),
                "distinct_event_days": activity.get("distinct_event_days", 0),
                "distinct_reporters": activity.get("distinct_reporters", 0),
                "is_observation_coverage": False,
            },
            "interpretation_limit": str(row.get("interpretation_limit") or "")[:240],
        }

    personhood = value.get("personhood") if isinstance(value.get("personhood"), dict) else {}
    quality = value.get("quality") if isinstance(value.get("quality"), dict) else {}
    trajectory_quality = (
        quality.get("trajectory_projection")
        if isinstance(quality.get("trajectory_projection"), dict) else {}
    )
    relationships = value.get("relationships") if isinstance(value.get("relationships"), dict) else {}
    functional = value.get("functional_ability_intelligence")
    functional = functional if isinstance(functional, dict) else {}
    functional_profiles = []
    for profile in functional.get("profiles", [])[:4] if isinstance(functional.get("profiles"), list) else []:
        if not isinstance(profile, dict):
            continue
        baseline = profile.get("baseline") if isinstance(profile.get("baseline"), dict) else {}
        current = profile.get("current") if isinstance(profile.get("current"), dict) else {}
        functional_profiles.append({
            "activity": profile.get("activity"),
            "activity_label": profile.get("activity_label"),
            "baseline": {
                "label": baseline.get("label"),
                "provisional": baseline.get("provisional", True),
                "qualification": baseline.get("qualification"),
                "baseline_source": baseline.get("baseline_source"),
                "coverage_limitations": baseline.get("coverage_limitations", []),
                "documentation_bias_assessed": baseline.get("documentation_bias_assessed", False),
            } if baseline else None,
            "current": {
                "assistance_required_label": current.get("assistance_required_label"),
                "demonstrated_ability_label": current.get("demonstrated_ability_label"),
                "assistance_received_label": current.get("assistance_received_label"),
                "observed_at": current.get("observed_at"),
                "recorded_at": current.get("recorded_at"),
                "observer_label": current.get("observer_label"),
            } if current else None,
            "change": profile.get("change", "unknown"),
            "change_basis": profile.get("change_basis"),
            "observations_compared": profile.get("observations_compared", 0),
            "preserved_ability_observed": profile.get("preserved_ability_observed", False),
            "potential_support_gap": profile.get("potential_support_gap"),
            "review_flags": [
                {
                    "type": str(flag.get("type") or "")[:80],
                    "clinical_urgency": str(flag.get("clinical_urgency") or "not_assessed")[:40],
                }
                for flag in profile.get("review_flags", [])[:2]
                if isinstance(flag, dict)
            ] if isinstance(profile.get("review_flags"), list) else [],
            "evidence_ids": [
                str(item) for item in profile.get("evidence_ids", [])[:3]
            ] if isinstance(profile.get("evidence_ids"), list) else [],
            "measure_profiles": {
                measure: {
                    "measure_label": track.get("measure_label"),
                    "change": track.get("change", "unknown"),
                    "change_basis": track.get("change_basis"),
                    "baseline": {"label": (track.get("baseline") or {}).get("label"), "observed_at": (track.get("baseline") or {}).get("observed_at"), "provisional": track.get("baseline_qualification") != "coverage_qualified_personal_historical_baseline", "qualification": track.get("baseline_qualification"), "baseline_id": (track.get("baseline") or {}).get("baseline_id"), "baseline_source": (track.get("baseline") or {}).get("baseline_source"), "coverage_limitations": (track.get("baseline") or {}).get("coverage_limitations", []), "documentation_bias_assessed": (track.get("baseline") or {}).get("documentation_bias_assessed", False)} if isinstance(track.get("baseline"), dict) and track.get("baseline") else None,
                    "current": {"label": (track.get("current") or {}).get("label"), "observed_at": (track.get("current") or {}).get("observed_at")} if isinstance(track.get("current"), dict) and track.get("current") else None,
                    "observations_compared": track.get("observations_compared", 0),
                    "distinct_reporter_identity_count": track.get("distinct_reporter_identity_count", 0),
                    "reporter_identity_coverage": track.get("reporter_identity_coverage", "unavailable"),
                    "same_time_disagreements": [{"conflict_type": str(item.get("conflict_type") or "")[:60], "occurred_at": item.get("occurred_at"), "reported_levels": item.get("reported_levels", [])[:4], "evidence_ids": item.get("evidence_ids", [])[:4]} for item in track.get("same_time_disagreements", [])[:2] if isinstance(item, dict)] if isinstance(track.get("same_time_disagreements"), list) else [],
                    "coverage": {"recorded_observation_days": (track.get("coverage") or {}).get("recorded_observation_days", 0), "span_days": (track.get("coverage") or {}).get("span_days", 0), "observation_frequency_known": False},
                }
                for measure, track in (profile.get("measure_profiles") or {}).items()
                if isinstance(track, dict) and measure in {"assistance_required", "demonstrated_ability", "assistance_received"}
            } if isinstance(profile.get("measure_profiles"), dict) else {},
            "caregiver_follow_up_candidates": [{"question": str(item.get("question") or "")[:280], "reason": str(item.get("reason") or "")[:200], "priority": item.get("priority"), "evidence_ids": item.get("evidence_ids", [])[:4], "conversation_only": True, "persisted_question": False} for item in (profile.get("caregiver_follow_up_candidates") or [])[:2] if isinstance(item, dict)],
        })
    functional_interpretation = functional.get("overall_interpretation")
    functional_interpretation = functional_interpretation if isinstance(functional_interpretation, dict) else {}
    raw_trajectory = value.get("longitudinal_trajectory_understanding")
    raw_trajectory = raw_trajectory if isinstance(raw_trajectory, dict) else {}
    trajectory_candidates = []
    for candidate in raw_trajectory.get("candidates", [])[:4] if isinstance(raw_trajectory.get("candidates"), list) else []:
        if not isinstance(candidate, dict):
            continue
        trajectory_candidates.append({
            key: candidate.get(key)
            for key in (
                "status", "direction", "direction_basis", "direction_sequence", "direction_sequence_count", "direction_sequence_truncated",
                "directional_event_day_count", "direction_evidence_record_count",
                "start_event_day", "end_event_day", "event_day_span",
                "maximum_adjacent_gap_days", "maximum_window_span_days",
                "distinct_event_days", "distinct_attributes",
                "supporting_record_count", "supporting_records_truncated",
            )
            if key in candidate
        } | {
            "supporting_record_ids": list(candidate.get("supporting_record_ids") or [])[:8],
            "relationship_established": False,
            "causation_established": False,
        })
    trajectory_understanding = {
        "status": raw_trajectory.get("status", "unknown"),
        "history_complete": raw_trajectory.get("history_complete", False),
        "candidate_count": raw_trajectory.get("candidate_count", 0),
        "returned_candidate_count": raw_trajectory.get("returned_candidate_count", len(trajectory_candidates)),
        "truncated": raw_trajectory.get("truncated", False),
        "candidates": trajectory_candidates,
        "interpretation_limit": str(raw_trajectory.get("interpretation_limit") or "")[:500],
    }
    return {
        "engine_version": value.get("engine_version"),
        "policy_version": value.get("policy_version"),
        "status": value.get("status", "unknown"),
        "source_snapshot_sha256": value.get("source_snapshot_sha256"),
        "longitudinal_trajectory_understanding": trajectory_understanding,
        "dimensions": dimensions,
        "wellbeing_intelligence": {
            "status": (value.get("wellbeing_intelligence") or {}).get("status", "unavailable")
                if isinstance(value.get("wellbeing_intelligence"), dict) else "unavailable",
            "history_complete": (value.get("wellbeing_intelligence") or {}).get("history_complete", False)
                if isinstance(value.get("wellbeing_intelligence"), dict) else False,
            "eligible_observations_count": (value.get("wellbeing_intelligence") or {}).get("eligible_observations_count", 0)
                if isinstance(value.get("wellbeing_intelligence"), dict) else 0,
            "observations": [
                {
                    key: observation.get(key)
                    for key in (
                        "record_id", "title", "domain", "attribute", "value",
                        "units", "occurred_at", "reported_at", "recorded_at",
                        "epistemic_status", "observer_label", "subject_label",
                        "evidence_ids", "negated", "hedge_marker",
                    )
                    if key in observation
                }
                for observation in (
                    (value.get("wellbeing_intelligence") or {}).get("observations", [])
                    if isinstance(value.get("wellbeing_intelligence"), dict) else []
                )[:40]
                if isinstance(observation, dict)
            ],
            "patterns": [
                {
                    key: pattern.get(key)
                    for key in (
                        "title", "reason", "pattern_type", "subject_label", "wellbeing_domain",
                        "wellbeing_domains", "reported_states", "record_count",
                        "first_observed_at", "last_observed_at", "interpretation_limit",
                    )
                    if key in pattern
                } | {
                    "records": [
                        {
                            key: record.get(key)
                            for key in (
                                "record_id", "subject_label", "attribute", "value", "units",
                                "occurred_at", "reported_at", "observer_label",
                                "epistemic_status", "evidence_ids",
                            )
                            if key in record
                        }
                        for record in pattern.get("records", [])[:6]
                        if isinstance(record, dict)
                    ],
                    "evidence_ids": list(pattern.get("evidence_ids") or [])[:8],
                }
                for pattern in (
                    (value.get("wellbeing_intelligence") or {}).get("patterns", [])
                    if isinstance(value.get("wellbeing_intelligence"), dict) else []
                )[:12]
                if isinstance(pattern, dict)
            ],
            "interpretation_limit": str(
                (value.get("wellbeing_intelligence") or {}).get("interpretation_limit") or ""
            )[:400] if isinstance(value.get("wellbeing_intelligence"), dict) else
            "Structured wellbeing observations were not included in this retrieval.",
        },
        "personhood": {
            key: compact(personhood.get(key), limit=2)
            for key in (
                "identity_and_individuality", "daily_routines",
                "personal_priorities", "decision_participation",
                "voice_and_choice", "preferences",
            )
        },
        "functional_ability_intelligence": {
            "status": functional.get("status", "unavailable"),
            "retrieval_status": functional.get("retrieval_status", "unavailable"),
            "history_complete": functional.get("history_complete", False),
            "history_truncated": functional.get("truncated", True),
            "currentness_check_complete": functional.get("currentness_check_complete", False),
            "profiles": functional_profiles,
            "caregiver_follow_up_candidates": [
                {
                    "activity": item.get("activity"),
                    "question": str(item.get("question") or "")[:280],
                    "reason": str(item.get("reason") or "")[:180],
                    "priority": item.get("priority"),
                    "evidence_ids": item.get("evidence_ids", [])[:4],
                    "conversation_only": True,
                    "persisted_question": False,
                    "creates_task": False,
                }
                for item in (functional.get("caregiver_follow_up_candidates") or [])[:3]
                if isinstance(item, dict)
            ],
            "follow_up_policy": {
                "maximum_questions_per_turn": 1,
                "existing_necessary_open_questions_take_priority": True,
                "persisted_questions_created": False,
                "tasks_created": False,
            },
            "overall_interpretation": str(functional_interpretation.get("statement") or "")[:320],
            "unobserved_activities_are_unknown": functional_interpretation.get("unobserved_activities_are_unknown", True),
            "causation_assessed": False,
        },
        "relationships": {
            "suspected_context_association_count": len(
                relationships.get("suspected_context_associations", [])
            ) if isinstance(relationships.get("suspected_context_associations"), list) else 0,
            "source_relationship_count": len(
                relationships.get("source_relationships", [])
            ) if isinstance(relationships.get("source_relationships"), list) else 0,
            "causation_established": False,
        },
        "quality": {
            "retrieval_complete": quality.get("retrieval_complete", False),
            "baseline_retrieval_complete": quality.get("baseline_retrieval_complete", False),
            "baseline_source_status": quality.get("baseline_source_status"),
            "behavioural_retrieval_complete": quality.get("behavioural_retrieval_complete", False),
            "history_coverage": quality.get("history_coverage"),
            "missing_information_count": quality.get("missing_information_count", 0),
            "conflict_count": quality.get("conflict_count", 0),
            "baseline_status": quality.get("baseline_status", "unknown"),
            "unclassified_record_count": quality.get("unclassified_record_count", 0),
            "trajectory_projection": {
                key: trajectory_quality.get(key)
                for key in (
                    "status", "authenticated_subject_scope_applied",
                    "out_of_scope_candidates_excluded", "history_scan_complete",
                    "source_projection_complete", "trajectory_section_complete",
                    "candidate_projection_truncated",
                    "supporting_record_projection_truncated",
                    "direction_sequence_truncated",
                    "source_truth_independently_verified",
                    "clinical_accuracy_validated", "causation_assessed",
                )
                if key in trajectory_quality
            } if isinstance(quality.get("trajectory_projection"), dict)
            else {"status": "unknown"},
        },
        "interpretation_boundary": str(value.get("interpretation_boundary") or "")[:500],
    }


def _prompt_safe_personal_baseline_understanding(value: Any) -> dict[str, Any]:
    """Keep baseline context useful to Companion without forwarding full history."""
    if not isinstance(value, dict):
        return {"status": "unavailable", "caregiver_designated": {"established": [], "pending_review": []}, "historical_baselines": [], "limitations": []}

    def compact(rows, allowed):
        if not isinstance(rows, list):
            return []
        output = []
        for row in rows[:4]:
            if not isinstance(row, dict):
                continue
            item = {}
            for key in allowed:
                if key not in row:
                    continue
                field = row[key]
                if key in {"content", "interpretation_limit"} and isinstance(field, str):
                    field = field[:500 if key == "content" else 300]
                elif key in {"source_record_ids", "evidence_ids"} and isinstance(field, list):
                    field = field[:5]
                item[key] = field
            output.append(item)
        return output

    designated = value.get("caregiver_designated") if isinstance(value.get("caregiver_designated"), dict) else {}
    return {
        "algorithm_version": value.get("algorithm_version"),
        "status": value.get("status", "unknown"),
        "caregiver_designated": {
            "established": compact(designated.get("established"), (
                "record_id", "source_type", "subject_type", "subject_id", "field",
                "content", "epistemic_state", "recorded_by", "event_time",
                "recorded_at", "evidence_ids", "interpretation_limit",
            )),
            "pending_review": compact(designated.get("pending_review"), (
                "record_id", "source_type", "subject_type", "subject_id", "field",
                "content", "epistemic_state", "recorded_by", "event_time",
                "recorded_at", "evidence_ids", "interpretation_limit",
            )),
        },
        "historical_baselines": compact(value.get("historical_baselines"), (
            "baseline_id", "subject_type", "subject_id", "baseline_state", "state_value",
            "window_start", "window_end", "event_count", "frequency_per_period",
            "confidence", "coverage_status", "history_completeness",
            "observation_density", "analysis_version", "is_active",
            "source_record_ids", "interpretation_limit",
        )),
        "limitations": [str(item)[:300] for item in value.get("limitations", [])[:4]],
        "interpretation_boundary": value.get("interpretation_boundary"),
    }


def _prompt_safe_lcr_record(value: Any) -> Any:
    """Remove unreviewed model candidate payloads from Companion prompt records.

    Original source text and allow-listed processing metadata remain available.
    Candidate objects are review proposals, not accepted LCR information, and
    must not be passed back to inference as if they were established context.
    """
    if isinstance(value, dict):
        excluded = {
            "candidates", "canonical_candidate", "document_intelligence",
            "source_quote", "source_excerpt", "source_span_start", "source_span_end",
        }
        return {
            str(key): _prompt_safe_lcr_record(item)
            for key, item in value.items()
            if str(key) not in excluded
        }
    if isinstance(value, (list, tuple)):
        return [_prompt_safe_lcr_record(item) for item in value]
    return value


def _fit_prompt_record_line(line: str, max_chars: int) -> tuple[str, bool]:
    """Bound one source record while preserving identity and ranked passages."""
    prefix = "\n" if line.startswith("\n") else ""
    encoded = line[len(prefix):]
    available = max(1, max_chars - len(prefix))
    if len(encoded) <= available:
        return line, False
    try:
        payload = json.loads(encoded)
    except (TypeError, json.JSONDecodeError):
        return line, False
    record = payload.get("record") if isinstance(payload, dict) else None
    if not isinstance(record, dict):
        return line, False

    marker = "… [truncated]"
    truncated_fields: list[str] = []
    payload["prompt_truncated_fields"] = truncated_fields
    passages = record.get("retrieved_source_passages")
    if isinstance(passages, list) and passages:
        # The ranked passage is the valuable verbatim source. The full document
        # preview is redundant when the exact passage is already present.
        if isinstance(record.get("source_text"), str) and len(record["source_text"]) > 180:
            record["source_text"] = record["source_text"][:160] + marker
            truncated_fields.append("source_text")
        if len(passages) > 1:
            record["retrieved_source_passages"] = passages[:1]
            truncated_fields.append("retrieved_source_passages")
        passages = record.get("retrieved_source_passages")
        if passages and isinstance(passages[0], dict):
            passage_text = passages[0].get("text")
            if isinstance(passage_text, str) and len(passage_text) > 2200:
                passages[0]["text"] = passage_text[:2200] + marker
                truncated_fields.append("retrieved_source_passages[0].text")

    while True:
        rendered = json.dumps(payload, ensure_ascii=False, default=str, separators=(",", ":"))
        if len(rendered) <= available:
            return prefix + rendered, bool(truncated_fields)
        candidates = [
            key for key, value in record.items()
            if key in TEXT_FIELDS and isinstance(value, str)
            and len(value.removesuffix(marker)) > 48
        ]
        if candidates:
            # Keep exact source quotations intact as long as possible. Trim
            # explanatory/derived fields first; source_text is the last text
            # field shortened because it is the primary provenance payload.
            non_source_candidates = [
                candidate for candidate in candidates
                if candidate not in {"source_text", "source_passage", "original_expression"}
            ]
            key = max(
                non_source_candidates or candidates,
                key=lambda candidate: len(record[candidate]),
            )
            value = record[key].removesuffix(marker)
            excess = len(rendered) - available
            keep = max(48, len(value) - excess - len(marker) - 4)
            if keep >= len(value):
                keep = len(value) - 1
            record[key] = value[:keep] + marker
            if key not in truncated_fields:
                truncated_fields.append(key)
            continue

        passages = record.get("retrieved_source_passages")
        if isinstance(passages, list) and passages:
            if len(passages) > 1:
                record["retrieved_source_passages"] = passages[:1]
                if "retrieved_source_passages" not in truncated_fields:
                    truncated_fields.append("retrieved_source_passages")
                continue
            first = passages[0]
            if isinstance(first, dict) and isinstance(first.get("text"), str):
                value = first["text"].removesuffix(marker)
                excess = len(rendered) - available
                keep = max(96, len(value) - excess - len(marker) - 4)
                if keep < len(value):
                    first["text"] = value[:keep] + marker
                    if "retrieved_source_passages[0].text" not in truncated_fields:
                        truncated_fields.append("retrieved_source_passages[0].text")
                    continue
        return line, False


def _prompt_safe_behavioral_intelligence(value: Any) -> dict[str, Any]:
    """Keep the behavioural projection small and preserve its uncertainty labels."""
    if not isinstance(value, dict):
        return {"status": "unavailable", "coverage_and_uncertainty": {"observation_coverage": "unknown", "missing_data_is_not_absence": True, "causal_claims_permitted": False}}
    findings = []
    for item in value.get("behavioural_findings", [])[:5]:
        if not isinstance(item, dict):
            continue
        findings.append({
            "category": item.get("category"),
            "observation_count": item.get("observation_count"),
            "distinct_source_count": item.get("distinct_source_count"),
            "distinct_reporter_count": item.get("distinct_reporter_count"),
            "corroboration_status": item.get("corroboration_status"),
            "distinct_observation_days": item.get("distinct_observation_days"),
            "first_observed_at": item.get("first_observed_at"),
            "last_observed_at": item.get("last_observed_at"),
            "pattern_status": item.get("pattern_status"),
            "personal_history_reference": item.get("personal_history_reference"),
            "interpretation": str(item.get("interpretation") or "")[:300],
            "evidence_ids": item.get("evidence_ids", [])[:5],
            "source_record_ids": item.get("source_record_ids", [])[:5],
            "source_references": [
                {key: ref.get(key) for key in ("evidence_id", "source_record_id", "source_record_type", "observer_label", "occurred_at", "recorded_at", "epistemic_status")}
                for ref in item.get("source_references", [])[:3]
                if isinstance(ref, dict)
            ],
            "recorded_frequency_context": item.get("recorded_frequency_context"),
            "limitations": item.get("limitations", [])[:2],
        })
    associations = []
    for item in value.get("suspected_context_associations", [])[:5]:
        if not isinstance(item, dict):
            continue
        associations.append({
            "behaviour_category": item.get("behaviour_category"),
            "context_dimension": item.get("context_dimension"),
            "context_value": str(item.get("context_value") or "")[:120],
            "association_status": item.get("association_status"),
            "observation_count": item.get("observation_count"),
            "distinct_source_count": item.get("distinct_source_count"),
            "distinct_reporter_count": item.get("distinct_reporter_count"),
            "corroboration_status": item.get("corroboration_status"),
            "distinct_observation_days": item.get("distinct_observation_days"),
            "statement": str(item.get("statement") or "")[:320],
            "evidence_ids": item.get("evidence_ids", [])[:5],
            "source_record_ids": item.get("source_record_ids", [])[:5],
            "alternative_explanations": item.get("alternative_explanations", [])[:2],
        })
    interventions = []
    for item in value.get("intervention_response_history", [])[:5]:
        if not isinstance(item, dict):
            continue
        interventions.append({
            "behaviour_category": item.get("behaviour_category"),
            "intervention": str(item.get("intervention") or "")[:120],
            "recorded_response": item.get("recorded_response"),
            "observation_count": item.get("observation_count"),
            "distinct_source_count": item.get("distinct_source_count"),
            "distinct_reporter_count": item.get("distinct_reporter_count"),
            "corroboration_status": item.get("corroboration_status"),
            "evidence_ids": item.get("evidence_ids", [])[:5],
            "source_record_ids": item.get("source_record_ids", [])[:5],
            "interpretation": str(item.get("interpretation") or "")[:260],
        })
    medical = []
    for item in value.get("possible_physical_or_medical_contributors", [])[:3]:
        if not isinstance(item, dict):
            continue
        medical.append({
            "behaviour_category": item.get("behaviour_category"),
            "possible_contributors": item.get("possible_contributors", [])[:6],
            "temporally_associated_observations": [
                {key: source.get(key) for key in ("possible_contributor", "source_attribute", "evidence_id", "source_record_id", "occurred_at", "time_difference_hours", "relationship_status")}
                for source in item.get("temporally_associated_observations", [])[:5]
                if isinstance(source, dict)
            ],
            "interpretation": str(item.get("interpretation") or "")[:300],
            "sudden_change_language_present": item.get("sudden_change_language_present"),
            "evidence_ids": item.get("evidence_ids", [])[:3],
            "source_record_ids": item.get("source_record_ids", [])[:3],
            "guidance": str(item.get("guidance") or "")[:360],
        })
    coverage = value.get("coverage_and_uncertainty") if isinstance(value.get("coverage_and_uncertainty"), dict) else {}
    cide = value.get("cide_assessment") if isinstance(value.get("cide_assessment"), dict) else {}
    cide_candidates = []
    for item in cide.get("decision_candidates", [])[:3]:
        if not isinstance(item, dict):
            continue
        cide_candidates.append({
            "candidate_id": item.get("candidate_id"),
            "candidate_type": item.get("candidate_type"),
            "priority": item.get("priority"),
            "status": item.get("status"),
            "title": str(item.get("title") or "")[:120],
            "reason": str(item.get("reason") or "")[:360],
            "evidence_ids": item.get("evidence_ids", [])[:5],
            "source_record_ids": item.get("source_record_ids", [])[:5],
            "required_human_action": str(item.get("required_human_action") or "")[:360],
            "prohibited_inference": str(item.get("prohibited_inference") or "")[:300],
        })
    return {
        "schema_version": value.get("schema_version"),
        "status": value.get("status"),
        "baseline": value.get("baseline"),
        "behavioural_findings": findings,
        "suspected_context_associations": associations,
        "intervention_response_history": interventions,
        "possible_physical_or_medical_contributors": medical,
        "coverage_and_uncertainty": {
            "observation_coverage": coverage.get("observation_coverage", "unknown"),
            "missing_data_is_not_absence": coverage.get("missing_data_is_not_absence", True),
            "causal_claims_permitted": False,
            "source_scan_truncated": coverage.get("source_scan_truncated", False),
            "excluded_observations": {
                "missing_event_time": (coverage.get("excluded_observations") or {}).get("missing_event_time", 0),
                "uncertain_or_inferred": (coverage.get("excluded_observations") or {}).get("uncertain_or_inferred", 0),
                "negated_or_ambiguous": (coverage.get("excluded_observations") or {}).get("negated_or_ambiguous", 0),
                "missing_source": (coverage.get("excluded_observations") or {}).get("missing_source", 0),
            },
            "limitations": coverage.get("limitations", [])[:3],
        },
        "cide_assessment": {
            "policy_version": cide.get("policy_version"),
            "status": cide.get("status", "unavailable"),
            "decision_authority": "advisory_only",
            "automatic_actions_taken": [],
            "care_record_writes": 0,
            "decision_candidates": cide_candidates,
            "limitations": cide.get("limitations", [])[:4],
        },
    }


def format_lcr_context_for_prompt(context: dict[str, Any], *, max_chars: int = 14000) -> str:
    """Serialize bounded LCR context fairly across source types.

    Source metadata is emitted before record details, then records are added in
    round-robin order. A large event history therefore cannot consume the entire
    prompt budget before evidence, corrections, conflicts, decisions, or open
    loops are represented. Any records omitted by the prompt budget are disclosed.
    """
    max_chars = max(256, int(max_chars))
    source_caveats = []
    for source_name, source in context.get("sources", {}).items():
        for item in source.get("items", []):
            source_context = item.get("source_context")
            if not isinstance(source_context, dict):
                continue
            candidate = source_context.get("document_candidate")
            candidate = candidate if isinstance(candidate, dict) else {}
            authority = source_context.get("authority")
            negation_status = candidate.get("negation_status")
            if authority or negation_status:
                caveat = {
                    "source_type": source_name,
                    "source_id": str(item.get("id") or "")[:120],
                    "authority": str(authority)[:120] if authority is not None else None,
                    "negation_status": str(negation_status)[:60] if negation_status is not None else None,
                }
                page_number = candidate.get("page_number")
                if isinstance(page_number, int) and not isinstance(page_number, bool) and page_number > 0:
                    caveat["page_number"] = page_number
                source_caveats.append(caveat)
    # Preserve source-page and authority details for accepted care assertions
    # before less decision-relevant source notes. Otherwise a large evidence-review
    # history can consume the bounded caveat list and hide the page of the very
    # document claim the Companion is being asked to explain.
    # Prioritize assertion caveats with page-level document provenance, then
    # preserve retrieval order within each priority group. This keeps the source
    # page for accepted document claims visible under the bounded caveat budget.
    source_caveats.sort(
        key=lambda caveat: (
            caveat.get("source_type") != "assertions",
            caveat.get("source_type") == "assertions" and not isinstance(caveat.get("page_number"), int),
        )
    )
    lineage = context.get("evidence_lineage")
    if not isinstance(lineage, dict):
        lineage = context.get("source_lineage")
    lineage = lineage if isinstance(lineage, dict) else {}
    entity_resolution = context.get("entity_resolution")
    entity_resolution = entity_resolution if isinstance(entity_resolution, dict) else {}
    header = (
        "LCR context metadata: "
        + json.dumps({
            "schema_status": context.get("schema_status"),
            "claim_currentness_contract": {
                "current": "May be considered alongside its epistemic state and provenance; currentness is not clinical verification.",
                "blocked": "Historical only. Never use as a current-care fact, recommendation basis, appointment instruction, or handoff action.",
                "unknown": "Unverified lineage. Do not rely on it as current. State that the source relationship could not be checked and ask the caregiver only when the missing detail is necessary.",
                "dependency_blocking_claim_ids": "Retain exact source-claim lineage when explaining why a dependent claim is blocked.",
            },
            "dependency_reassessment_contract": {
                "review_required": "This dependent output was invalidated by a correction. It is not current and must not be used as a recommendation, appointment instruction, decision basis, or handoff content until a new caregiver/domain review is recorded.",
                "reviewed_current": "A caregiver reviewed this output after the correction and the prerequisite revision vector still matched at review time.",
                "reviewed_rejected": "A caregiver reviewed and rejected the dependent output; do not present it as active.",
                "reviewed_corrected": "A caregiver corrected the dependent output; use only the resulting new reviewed record.",
                "open_loop_dependency_review_required": "Do not treat this open responsibility as executable or as a trusted prerequisite until its caregiver dependency review is completed.",
                "missing_or_unavailable": "The dependency review ledger could not be checked. Fail closed for approval or sharing.",
            },
            # Keep the metadata envelope bounded so it cannot crowd out the
            # source records it is supposed to qualify.
            "source_limits": sorted(
                [
                    {
                        "source_type": name,
                        "status": source.get("status"),
                        "interpretation_limit": str(
                            source.get("interpretation_limit")
                            or (
                                "Related information is withheld pending correction review; an empty result does not mean no information exists."
                                if isinstance(source.get("dependency_review"), dict)
                                and source["dependency_review"].get("status") in {"review_required", "unavailable"}
                                else ""
                            )
                        )[:180],
                        **({
                            "dependency_review": {
                                "status": source["dependency_review"].get("status"),
                                "withheld_record_count": source["dependency_review"].get("withheld_record_count"),
                                "person_wide_barrier": source["dependency_review"].get("person_wide_barrier") is True,
                                "checked": source["dependency_review"].get("checked") is True,
                            }
                        } if isinstance(source.get("dependency_review"), dict) else ({
                            "dependency_review": {"status": "unavailable", "checked": False}
                        } if source.get("status") == "unavailable_dependency_review" else {})),
                    }
                    for name, source in context.get("sources", {}).items()
                    if (
                        source.get("status") in {"failed", "partial", "unsearchable", "unavailable_dependency_review"}
                        and source.get("interpretation_limit")
                    ) or (
                        isinstance(source.get("dependency_review"), dict)
                        and source["dependency_review"].get("status") in {"review_required", "unavailable"}
                    )
                ],
                # An unsearchable source is a hard limit on what the Companion
                # can conclude. Put these caveats ahead of partial-source
                # warnings so a long source registry cannot truncate away the
                # fact that a topic was never searched in that source.
                key=lambda item: (
                    0 if isinstance(item.get("dependency_review"), dict)
                    and item["dependency_review"].get("status") in {"review_required", "unavailable"}
                    else 1 if item["status"] == "unsearchable"
                    else 2
                ),
            )[:16],
            "source_caveats": source_caveats[:20],
            "history_coverage": context.get("history_coverage"),
            "retrieval_scan_complete": context.get("retrieval_scan_complete", False),
            "retrieval_projection_complete": context.get("retrieval_projection_complete", False),
            "missing_required_sources": context.get("missing_required_sources", [])[:12],
            "missing_optional_sources": context.get("missing_optional_sources", [])[:12],
            "evidence_lineage": {
                "status": lineage.get("status", "not_assessed"),
                **({"interpretation_limit": str(lineage["interpretation_limit"])[:220]} if lineage.get("interpretation_limit") else {}),
                "evidence_ids_considered_count": len(lineage.get("evidence_ids_considered", []))
                if isinstance(lineage.get("evidence_ids_considered"), list) else 0,
                "source_groups": [
                    {
                        "evidence_ids": [str(value)[:120] for value in group.get("evidence_ids", [])[:8]],
                        "origin_group_keys": [str(value)[:120] for value in group.get("origin_group_keys", [])[:8]],
                        "source_independence_status": str(group.get("source_independence_status") or "")[:60],
                        "basis": str(group.get("basis") or "")[:60],
                    }
                    for group in lineage.get("groups", [])[:12]
                    if isinstance(group, dict)
                ],
                "independent_source_pair_count": len(lineage.get("independent_source_pairs", []))
                if isinstance(lineage.get("independent_source_pairs"), list) else 0,
                "shared_origin_pair_count": len(lineage.get("shared_origin_pairs", []))
                if isinstance(lineage.get("shared_origin_pairs"), list) else 0,
                "failed_corroboration_pair_count": len(lineage.get("failed_corroboration_pairs", []))
                if isinstance(lineage.get("failed_corroboration_pairs"), list) else 0,
                "independent_corroboration_established": lineage.get("independent_corroboration_established", False),
                "review_required": lineage.get("review_required", False),
                "scope_truncated": lineage.get("scope_truncated", False),
                "missing_seed_count": lineage.get("missing_seed_count", 0),
                "duplicate_candidates": [
                    {
                        "status": candidate.get("status"),
                        "evidence_ids": [str(value)[:120] for value in candidate.get("evidence_ids", [])[:8]],
                        "basis": str(candidate.get("basis") or "")[:80],
                        "review_required": candidate.get("review_required", True),
                        "common_origin_established": candidate.get("common_origin_established", False),
                        "interpretation_limit": str(candidate.get("interpretation_limit") or "")[:220],
                    }
                    for candidate in lineage.get("duplicate_candidates", [])[:6]
                    if isinstance(candidate, dict)
                ],
            },
            "care_intelligence_decisions": context.get(
                "care_intelligence_decisions",
                {"status": "not_provided", "decisions": []},
            ),
            "assertion_conflicts": entity_resolution.get("assertion_conflicts", [])[:6],
            "contradiction_resolution_history_source": {
                "status": (context.get("sources", {}).get("contradiction_resolution_events") or {}).get("status", "unavailable"),
                "returned_count": (context.get("sources", {}).get("contradiction_resolution_events") or {}).get("returned_count", 0),
                "candidate_count": (context.get("sources", {}).get("contradiction_resolution_events") or {}).get("candidate_count"),
                "has_more": (context.get("sources", {}).get("contradiction_resolution_events") or {}).get("has_more", False),
                "candidate_scan_complete": (context.get("sources", {}).get("contradiction_resolution_events") or {}).get("candidate_scan_complete", False),
                "interpretation_limit": "Resolution history is summarized only when its parent contradiction was retrieved; orphaned entries are surfaced as missing dependencies.",
            },
            "historical_understanding": {
                "retrieval_status": (context.get("historical_understanding") or {}).get("retrieval_status", "unavailable"),
                "event_range": (context.get("historical_understanding") or {}).get("event_range"),
                "coverage": {
                    "history_coverage": ((context.get("historical_understanding") or {}).get("coverage") or {}).get("history_coverage"),
                    "retrieval_scan_complete": ((context.get("historical_understanding") or {}).get("coverage") or {}).get("retrieval_scan_complete", False),
                    "retrieval_projection_complete": ((context.get("historical_understanding") or {}).get("coverage") or {}).get("retrieval_projection_complete", False),
                    "historical_projection_complete": ((context.get("historical_understanding") or {}).get("coverage") or {}).get("historical_projection_complete", False),
                    "truncated_sections": ((context.get("historical_understanding") or {}).get("coverage") or {}).get("truncated_sections", [])[:8],
                    "projection_counts": ((context.get("historical_understanding") or {}).get("coverage") or {}).get("projection_counts", {}),
                    "projection_limits": ((context.get("historical_understanding") or {}).get("coverage") or {}).get("projection_limits", {}),
                    "missing_required_sources": ((context.get("historical_understanding") or {}).get("coverage") or {}).get("missing_required_sources", [])[:12],
                    "missing_optional_sources": ((context.get("historical_understanding") or {}).get("coverage") or {}).get("missing_optional_sources", [])[:12],
                },
                "evidence": [{key: item.get(key) for key in ("record_id", "source_type", "event_time", "event_day", "event_time_precision", "event_timezone", "time_provenance", "recorded_at", "recorded_by", "reported_by", "epistemic_status", "information_status", "interpretation_limit")} for item in (context.get("historical_understanding") or {}).get("evidence", [])[:5]],
                "document_sources": [{
                    key: (
                        str(item.get(key) or "")[:600]
                        if key == "content" else
                        str(item.get(key) or "")[:400]
                        if key == "interpretation_limit" else
                        item.get(key)
                    )
                    for key in ("record_id", "source_evidence_id", "source_type", "extraction_status", "recorded_at", "recorded_by", "information_status", "content", "interpretation_limit")
                } for item in (context.get("historical_understanding") or {}).get("document_sources", [])[:3]],
                "patterns": (context.get("historical_understanding") or {}).get("patterns", [])[:3],
                "preferences": (context.get("historical_understanding") or {}).get("preferences", [])[:3],
                "personal_baseline_understanding": _prompt_safe_personal_baseline_understanding(
                    (context.get("historical_understanding") or {}).get("personal_baseline_understanding")
                ),
                "relationships": {
                    "status": ((context.get("historical_understanding") or {}).get("relationships") or {}).get("status", "unknown"),
                    "history_complete": ((context.get("historical_understanding") or {}).get("relationships") or {}).get("history_complete", False),
                    "active_relationship_count": ((context.get("historical_understanding") or {}).get("relationships") or {}).get("active_relationship_count", 0),
                    "active_relationships": [
                        {key: item.get(key) for key in (
                            "relationship_id", "source_type", "source_id", "source_endpoint",
                            "relationship_type", "target_type", "target_id", "target_endpoint",
                            "provenance", "causal_interpretation",
                        )}
                        for item in ((context.get("historical_understanding") or {}).get("relationships") or {}).get("active_relationships", [])[:6]
                    ],
                    "interpretation_limit": ((context.get("historical_understanding") or {}).get("relationships") or {}).get("interpretation_limit"),
                },
                "caregiver_perspectives": {
                    "status": ((context.get("historical_understanding") or {}).get("caregiver_perspectives") or {}).get("status", "unknown"),
                    "history_complete": ((context.get("historical_understanding") or {}).get("caregiver_perspectives") or {}).get("history_complete", False),
                    "different_perspective_count": ((context.get("historical_understanding") or {}).get("caregiver_perspectives") or {}).get("different_perspective_count", 0),
                    "differences": [
                        {
                            "claim_type": item.get("claim_type"),
                            "status": item.get("status"),
                            "statements": [
                                {key: statement.get(key) for key in ("record_id", "content", "caregiver_id", "recorded_at", "context")}
                                for statement in item.get("statements", [])[:4]
                                if isinstance(statement, dict)
                            ],
                            "interpretation_limit": item.get("interpretation_limit"),
                        }
                        for item in ((context.get("historical_understanding") or {}).get("caregiver_perspectives") or {}).get("differences", [])[:2]
                        if isinstance(item, dict)
                    ],
                    "interpretation_limit": ((context.get("historical_understanding") or {}).get("caregiver_perspectives") or {}).get("interpretation_limit"),
                },
                "decision_support": {
                    "status": ((context.get("historical_understanding") or {}).get("decision_support") or {}).get("status", "unknown"),
                    "history_complete": ((context.get("historical_understanding") or {}).get("decision_support") or {}).get("history_complete", False),
                    "decision_count": ((context.get("historical_understanding") or {}).get("decision_support") or {}).get("decision_count", 0),
                    "outcome_count": ((context.get("historical_understanding") or {}).get("decision_support") or {}).get("outcome_count", 0),
                    "decisions": [
                        {key: item.get(key) for key in (
                            "decision_id", "title", "decision_text", "decision_status",
                            "lifecycle_status", "decided_at", "recorded_at",
                            "evidence_ids", "evidence_reference_status", "outcome_status",
                        )}
                        for item in ((context.get("historical_understanding") or {}).get("decision_support") or {}).get("decisions", [])[:4]
                    ],
                    "outcomes": [
                        {key: item.get(key) for key in (
                            "outcome_id", "decision_id", "decision_link_status",
                            "outcome_status", "description", "observed_at", "recorded_at",
                            "is_intended_outcome", "evidence_ids", "evidence_reference_status",
                            "source_event_ids", "source_event_reference_status",
                        )}
                        for item in ((context.get("historical_understanding") or {}).get("decision_support") or {}).get("outcomes", [])[:4]
                    ],
                    "follow_up_candidates": ((context.get("historical_understanding") or {}).get("decision_support") or {}).get("follow_up_candidates", [])[:3],
                    "interpretation_limit": ((context.get("historical_understanding") or {}).get("decision_support") or {}).get("interpretation_limit"),
                },
                "changes": (context.get("historical_understanding") or {}).get("changes", [])[:3],
                "trajectory_candidate_count": (
                    ((context.get("historical_understanding") or {}).get("coverage") or {})
                    .get("projection_counts", {}).get(
                        "trajectory_candidates",
                        len((context.get("historical_understanding") or {}).get("trajectory_candidates", []) or []),
                    )
                ),
                "trajectory_candidates_truncated": (
                    "trajectory_candidates" in (
                        ((context.get("historical_understanding") or {}).get("coverage") or {})
                        .get("truncated_sections", []) or []
                    )
                ),
                "trajectory_candidates": [
                    {
                        key: item.get(key)
                        for key in (
                            "status", "start_event_day", "end_event_day", "event_day_span",
                            "distinct_event_days", "distinct_attributes", "direction",
                            "direction_basis", "direction_sequence", "direction_sequence_count", "direction_sequence_truncated", "supporting_record_count",
                        )
                        if key in item
                    } | {
                        "supporting_record_ids": list(item.get("supporting_record_ids") or [])[:5],
                        "relationship_established": False,
                        "causation_established": False,
                    }
                    for item in (
                        (context.get("historical_understanding") or {}).get("trajectory_candidates", []) or []
                    )[:2] if isinstance(item, dict)
                ],
                "longitudinal_attribute_assessments": [
                    {
                        key: item.get(key)
                        for key in (
                            "subject_type", "attribute", "unit", "status", "observed_state",
                            "persistence_status", "recording_frequency", "recording_frequency_basis",
                            "source_independence_status", "source_lineage_scope_truncated",
                            "source_lineage_links_examined", "window_days",
                            "first_event_day", "last_event_day",
                            "distinct_event_days", "record_count", "distinct_reporter_count",
                            "observation_gap_threshold_days", "observation_gap_status",
                            "observation_gap_candidate_count", "observation_gaps_truncated",
                            "conflicting_event_days", "window_count", "windows_returned",
                            "windows_truncated", "supporting_records_truncated",
                            "interpretation_limit",
                        )
                        if key in item
                    } | {
                        "supporting_record_ids": list(item.get("supporting_record_ids") or [])[:6],
                        "observation_gaps": [
                            {
                                key: gap.get(key)
                                for key in (
                                    "last_observed_event_day", "next_observed_event_day",
                                    "unobserved_calendar_days", "threshold_days",
                                )
                                if key in gap
                            }
                            for gap in (item.get("observation_gaps") or [])[:4]
                            if isinstance(gap, dict)
                        ],
                        "windows": [
                            {
                                key: window.get(key)
                                for key in (
                                    "window_start", "window_end", "window_days",
                                    "record_count", "distinct_event_days",
                                    "distinct_reporter_count", "reported_values", "coverage_status",
                                )
                                if key in window
                            }
                            for window in (item.get("windows") or [])[:4]
                            if isinstance(window, dict)
                        ],
                    }
                    for item in (
                        (context.get("historical_understanding") or {}).get("longitudinal_attribute_assessments", []) or []
                    )[:5] if isinstance(item, dict)
                ],
                "conflicts": (context.get("historical_understanding") or {}).get("conflicts", [])[:3],
                "corrections": (context.get("historical_understanding") or {}).get("corrections", [])[:3],
                "missing_information": (context.get("historical_understanding") or {}).get("missing_information", [])[:4],
                "limitations": (context.get("historical_understanding") or {}).get("limitations", [])[:6],
                "interpretation_boundary": (context.get("historical_understanding") or {}).get("interpretation_boundary"),
            },
            "person_understanding": _prompt_safe_person_understanding(context.get("person_understanding")),
            "behavioural_intelligence": _prompt_safe_behavioral_intelligence(context.get("behavioral_intelligence")),
        }, ensure_ascii=False, separators=(",", ":"))
    )

    # Keep currentness and source-coverage limits, but shrink secondary history
    # summaries before allocating space to actual source records.
    header_prefix = "LCR context metadata: "
    try:
        header_payload = json.loads(header[len(header_prefix):])
    except (TypeError, ValueError):
        header_payload = {}
    historical_payload = header_payload.get("historical_understanding")
    if isinstance(historical_payload, dict):
        historical_payload["evidence"] = historical_payload.get("evidence", [])[:2]
        historical_payload["document_sources"] = [
            {
                **item,
                "content": str(item.get("content") or "")[:240],
                "interpretation_limit": str(item.get("interpretation_limit") or "")[:180],
            }
            for item in historical_payload.get("document_sources", [])[:1]
            if isinstance(item, dict)
        ]
        for key in ("patterns", "preferences", "changes", "trajectory_candidates", "conflicts", "corrections"):
            historical_payload[key] = historical_payload.get(key, [])[:1]
        baseline_payload = historical_payload.get("personal_baseline_understanding")
        if isinstance(baseline_payload, dict):
            baseline_payload["caregiver_designated"] = {
                group: (baseline_payload.get("caregiver_designated") or {}).get(group, [])[:2]
                for group in ("established", "pending_review")
            }
            baseline_payload["historical_baselines"] = baseline_payload.get("historical_baselines", [])[:3]
            baseline_payload["limitations"] = baseline_payload.get("limitations", [])[:3]
        perspective_payload = historical_payload.get("caregiver_perspectives")
        if isinstance(perspective_payload, dict):
            perspective_payload["differences"] = [
                {
                    **item,
                    "statements": item.get("statements", [])[:3],
                }
                for item in perspective_payload.get("differences", [])[:2]
                if isinstance(item, dict)
            ]
        historical_payload["missing_information"] = historical_payload.get("missing_information", [])[:2]
        historical_payload["limitations"] = historical_payload.get("limitations", [])[:3]
        coverage_payload = historical_payload.get("coverage")
        if isinstance(coverage_payload, dict):
            for key in ("truncated_sections", "missing_required_sources", "missing_optional_sources"):
                coverage_payload[key] = coverage_payload.get(key, [])[:5]
            for key in ("projection_counts", "projection_limits"):
                value = coverage_payload.get(key)
                if isinstance(value, dict):
                    coverage_payload[key] = dict(list(value.items())[:6])
    header_payload["source_caveats"] = header_payload.get("source_caveats", [])[:8]
    header_payload["assertion_conflicts"] = header_payload.get("assertion_conflicts", [])[:4]
    lineage_payload = header_payload.get("evidence_lineage")
    if isinstance(lineage_payload, dict):
        lineage_payload["groups"] = lineage_payload.get("groups", [])[:5]
    header_payload["source_limits"] = header_payload.get("source_limits", [])[:16]
    header = header_prefix + json.dumps(
        header_payload, ensure_ascii=False, separators=(",", ":")
    )
    header_budget = min(5200, max(512, int(max_chars * 0.38)))
    if len(header) > header_budget:
        if isinstance(historical_payload, dict):
            historical_payload["document_sources"] = historical_payload.get("document_sources", [])[:1]
            historical_payload["evidence"] = historical_payload.get("evidence", [])[:1]
            for key in ("patterns", "preferences", "changes", "conflicts", "corrections"):
                historical_payload[key] = []
            historical_payload["trajectory_candidates"] = historical_payload.get("trajectory_candidates", [])[:1]
            historical_payload["limitations"] = historical_payload.get("limitations", [])[:1]
        header_payload["source_caveats"] = header_payload.get("source_caveats", [])[:4]
        if isinstance(lineage_payload, dict):
            lineage_payload["groups"] = lineage_payload.get("groups", [])[:2]
        # Person Understanding is useful context, but it must not crowd out
        # source records or break the caller's prompt budget. Keep domain state
        # and uncertainty metadata while dropping per-record detail on overflow.
        person_payload = header_payload.get("person_understanding")
        if isinstance(person_payload, dict):
            raw_dimensions = person_payload.get("dimensions")
            if isinstance(raw_dimensions, dict):
                person_payload["dimensions"] = {
                    name: {
                        "status": row.get("status", "unknown"),
                        "baseline_status": row.get("baseline_status", "unknown"),
                        "evidence_record_count": row.get("evidence_record_count", 0),
                        "reporting_activity": {
                            "record_count": ((row.get("reporting_activity") or {}).get("record_count", 0)
                                if isinstance(row.get("reporting_activity"), dict) else 0),
                            "distinct_event_days": ((row.get("reporting_activity") or {}).get("distinct_event_days", 0)
                                if isinstance(row.get("reporting_activity"), dict) else 0),
                            "is_observation_coverage": False,
                        },
                    }
                    for name, row in raw_dimensions.items()
                    if isinstance(row, dict)
                }
            personhood_payload = person_payload.get("personhood")
            if isinstance(personhood_payload, dict):
                compact_personhood = {}
                for key, rows in personhood_payload.items():
                    if not isinstance(rows, list) or not rows or not isinstance(rows[0], dict):
                        compact_personhood[key] = []
                        continue
                    first = rows[0]
                    attribution = first.get("person_voice_attribution")
                    source_kind = (
                        str(attribution.get("source_kind") or "unknown")
                        if isinstance(attribution, dict) else None
                    )
                    compact_item = {
                        "record_id": first.get("record_id"),
                        "content": (
                            None if source_kind in {
                                "direct_expression", "historical_person_statement",
                                "ai_interpretation",
                            } else str(first.get("content") or "")[:80]
                        ),
                        "epistemic_status": first.get("epistemic_status"),
                        "reporter_attributed": first.get("reporter_attributed") is True,
                        "information_visibility": first.get("information_visibility"),
                        "event_time": first.get("event_time"),
                        "recorded_at": first.get("recorded_at"),
                    }
                    if isinstance(attribution, dict):
                        voice_fields = (
                            "category", "source_kind", "contributor_label",
                            "communication_method", "communication_certainty",
                            "currentness", "wording_status", "support_used",
                            "person_expression", "participation", "assent_inferred",
                            "interpretation_limit",
                        )
                        compact_item["person_voice_attribution"] = {
                            nested_key: (
                                str(attribution.get(nested_key) or "")[:80]
                                if nested_key in {
                                    "category", "source_kind", "contributor_label",
                                    "communication_method", "communication_certainty",
                                    "currentness", "wording_status", "support_used",
                                    "person_expression", "participation",
                                    "interpretation_limit",
                                }
                                else attribution.get(nested_key)
                            )
                            for nested_key in voice_fields
                            if nested_key in attribution
                        }
                    compact_personhood[key] = [compact_item]
                person_payload["personhood"] = compact_personhood
            trajectory_payload = person_payload.get("longitudinal_trajectory_understanding")
            if isinstance(trajectory_payload, dict):
                compact_trajectories = []
                for candidate in trajectory_payload.get("candidates", [])[:2]:
                    if not isinstance(candidate, dict):
                        continue
                    compact_trajectories.append({
                        key: candidate.get(key)
                        for key in (
                            "status", "direction", "start_event_day", "end_event_day",
                            "event_day_span", "maximum_adjacent_gap_days",
                            "maximum_window_span_days", "distinct_attributes",
                            "relationship_established", "causation_established",
                        )
                        if key in candidate
                    } | {
                        "supporting_record_ids": list(candidate.get("supporting_record_ids") or [])[:5],
                        "relationship_established": False,
                        "causation_established": False,
                    })
                person_payload["longitudinal_trajectory_understanding"] = {
                    "status": trajectory_payload.get("status", "unknown"),
                    "history_complete": trajectory_payload.get("history_complete", False),
                    "candidate_count": trajectory_payload.get("candidate_count", 0),
                    "returned_candidate_count": trajectory_payload.get("returned_candidate_count", len(compact_trajectories)),
                    "truncated": trajectory_payload.get("truncated", False),
                    "candidates": compact_trajectories,
                    "interpretation_limit": str(trajectory_payload.get("interpretation_limit") or "")[:220],
                }
            relationships_payload = person_payload.get("relationships")
            person_payload["relationships"] = {
                "suspected_context_association_count": (
                    relationships_payload.get("suspected_context_association_count", 0)
                    if isinstance(relationships_payload, dict) else 0
                ),
                "causation_established": False,
            }
            quality_payload = person_payload.get("quality")
            person_payload["quality"] = {
                "retrieval_complete": (
                    quality_payload.get("retrieval_complete", False)
                    if isinstance(quality_payload, dict) else False
                ),
                "baseline_retrieval_complete": (
                    quality_payload.get("baseline_retrieval_complete", False)
                    if isinstance(quality_payload, dict) else False
                ),
                "baseline_source_status": (
                    quality_payload.get("baseline_source_status")
                    if isinstance(quality_payload, dict) else None
                ),
                "behavioural_retrieval_complete": (
                    quality_payload.get("behavioural_retrieval_complete", False)
                    if isinstance(quality_payload, dict) else False
                ),
                "history_coverage": (
                    quality_payload.get("history_coverage")
                    if isinstance(quality_payload, dict) else None
                ),
                "unclassified_record_count": (
                    quality_payload.get("unclassified_record_count", 0)
                    if isinstance(quality_payload, dict) else 0
                ),
            }
        functional_payload = person_payload.get("functional_ability_intelligence")
        if isinstance(functional_payload, dict):
            functional_payload["profiles"] = functional_payload.get("profiles", [])[:2]
            functional_payload["overall_interpretation"] = str(
                functional_payload.get("overall_interpretation") or ""
            )[:160]
        header = header_prefix + json.dumps(
            header_payload, ensure_ascii=False, separators=(",", ":")
        )

    prepared_sources = []
    for source_name, source in context.get("sources", {}).items():
        # Resolution events are represented in the bounded conflict summary
        # above, with parent linkage, unresolved remainder, and a history count.
        # Re-emitting every raw event would duplicate that history and let a
        # large audit trail crowd out current care evidence.
        if source_name == "contradiction_resolution_events":
            continue
        items = []
        has_retrieved_document_passage = False
        for item in source.get("items", []):
            # CaptureAnalysis.candidates contains unreviewed model extraction
            # proposals. Keep the separately derived, allow-listed
            # extraction_metadata (page coverage and processing status), but
            # never send candidate payloads or their source_quote values to
            # Companion inference as if they were accepted care information.
            prompt_record = _prompt_safe_lcr_record(item)
            if source_name == "appointment_workspaces":
                # Freshness can change the item's information_status to
                # stale/unknown. Preserve its underlying source kind separately
                # so the model can distinguish caregiver-authored visit notes
                # from canonical LCR facts without treating stale notes as current.
                prompt_record["source_record_kind"] = "appointment_workspace_caregiver_notes"
            if source_name == "document_extractions" and prompt_record.get("retrieved_source_passages"):
                has_retrieved_document_passage = True
            items.append(json.dumps(
                {
                    "source_type": source_name,
                    "source_id": item.get("id"),
                    "record": prompt_record,
                },
                ensure_ascii=False,
                default=str,
                separators=(",", ":"),
            ))
        # Empty or schema-absent source sections add no record context. Their
        # coverage remains in the metadata header; omitting these empty headings
        # preserves budget for actual source passages and caregiver reports.
        dependency_review = source.get("dependency_review")
        if not items and not isinstance(dependency_review, dict):
            # Empty/failed headings must not consume a first-record budget share
            # that should be reserved for actual historical evidence. A correction
            # review barrier is the exception: the model must be told that evidence
            # was withheld rather than interpreting the empty section as absence.
            continue
        source_kind = (
            "; source_record_kind=appointment_workspace_caregiver_notes"
            if source_name == "appointment_workspaces" else
            "; source_record_kind=appointment_workspace_revision_history"
            if source_name == "appointment_workspace_revisions" else ""
        )
        dependency_review_suffix = ""
        if isinstance(dependency_review, dict):
            dependency_review_suffix = (
                f"; dependency_review={dependency_review.get('status', 'unknown')}"
                f"; withheld={dependency_review.get('withheld_record_count', 'unknown')}"
                f"; person_wide_barrier={dependency_review.get('person_wide_barrier', 'unknown')}"
            )
        section = (
            f"[{source_name}; status={source.get('status')}{source_kind}; "
            f"returned={source.get('returned_count', 0)}; "
            f"candidates={source.get('candidate_count', 'not_counted')}; "
            f"scan_complete={source.get('candidate_scan_complete', False)}; "
            f"has_more={source.get('has_more', False)}"
            f"{dependency_review_suffix}]"
        )
        priority = (
            0 if has_retrieved_document_passage
            else 1 if source_name == "assertions"
            else 2
        )
        prepared_sources.append({"section": section, "items": items, "next": 0, "priority": priority})

    prepared_sources.sort(key=lambda source: source["priority"])
    base = header + "".join("\n" + source["section"] for source in prepared_sources)
    truncation_notice = (
        "\n[Context truncated: some retrieved records or text were omitted. "
        "Check source coverage before treating this as complete history.]"
    )

    # Keep the source coverage header even when a caller supplies an unusually
    # small budget. The normal production budget is substantially larger.
    if len(base) + len(truncation_notice) > max_chars:
        shortened = header[: max(0, max_chars - len(truncation_notice))]
        return shortened + truncation_notice[: max_chars - len(shortened)]

    chunks = [base]
    current_length = len(base)
    item_budget = max_chars - len(base) - len(truncation_notice)
    omitted = False

    # Exact document passages and caregiver-reviewed assertions receive a
    # larger first-record share. Other source types still get a round-robin slot.
    document_sources = [source for source in prepared_sources if source["priority"] == 0]
    assertion_sources = [source for source in prepared_sources if source["priority"] == 1]
    other_sources = [source for source in prepared_sources if source["priority"] == 2]
    remaining_budget = item_budget
    first_record_shares: dict[int, int] = {}
    if len(prepared_sources) == 1:
        # A single source section has no fairness conflict. Preserve its exact
        # text instead of truncating it to an arbitrary fraction of the budget.
        first_record_shares[id(prepared_sources[0])] = item_budget
        remaining_budget = 0
    else:
        if document_sources:
            pool = int(item_budget * 0.50)
            share = max(1, pool // len(document_sources))
            for source in document_sources:
                first_record_shares[id(source)] = share
            remaining_budget = max(0, remaining_budget - share * len(document_sources))
        if assertion_sources:
            pool = min(remaining_budget, int(item_budget * (0.25 if document_sources else 0.72)))
            share = max(1, pool // len(assertion_sources))
            for source in assertion_sources:
                first_record_shares[id(source)] = share
            remaining_budget = max(0, remaining_budget - share * len(assertion_sources))
    if other_sources:
        share = max(1, remaining_budget // len(other_sources))
        for source in other_sources:
            first_record_shares[id(source)] = share

    # Give each available source a chance to contribute before taking a second
    # record from any source. Preserve each source's own item order.
    while True:
        made_progress = False
        for source in prepared_sources:
            index = source["next"]
            if index >= len(source["items"]):
                continue
            line = "\n" + source["items"][index]
            if index == 0 and len(prepared_sources) > 1:
                first_record_share = first_record_shares.get(id(source), max(1, item_budget // len(prepared_sources)))
                line, field_truncated = _fit_prompt_record_line(line, first_record_share)
                omitted = omitted or field_truncated
            if current_length + len(line) > len(base) + item_budget:
                omitted = True
                continue
            chunks.append(line)
            current_length += len(line)
            source["next"] += 1
            made_progress = True
        if not made_progress:
            break

    if any(source["next"] < len(source["items"]) for source in prepared_sources):
        omitted = True
    if omitted:
        chunks.append(truncation_notice)
    return "".join(chunks)
