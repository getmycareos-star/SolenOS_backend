"""Phase 4 Companion context tests: attribution, intent and derived assessment boundaries."""
from datetime import datetime, timezone
import json
from types import SimpleNamespace
from app.services.companion_phase4 import (
    classify_companion_question_intent,
    is_care_update_message,
    is_vague_longitudinal_recall_request,
    build_longitudinal_care_context_line,
    extract_explicit_person_voice_records,
    build_companion_phase4_context_lines,
    phase4_intent_requires_historical_scan,
    _source_is_currently_usable,
    _retrieved_source_statuses,
    _resolve_retrieved_source_status,
    load_relevant_significance_assessments,
    load_relevant_significance_assessments_with_coverage,
)
from app.models.significance import SignificanceAssessment, SignificanceAssessmentEvidence
from app.models.significance import SignificanceAssessmentReviewEvent
from app.models.care_continuity import CareAssertion
from app.models.capture_analysis import DocumentReviewEvent
from app.models.care_continuity import EvidenceReviewRecord
from app.models.uncertainty import ContradictionResolutionEvent


def test_question_intents_cover_phase_four_questions():
    cases = {
        "She's been having another difficult week.": "care_journey",
        "The same problem is happening again.": "care_journey",
        "It is similar to last time.": "care_journey",
        "She's back to the previous situation.": "care_journey",
        "What has changed recently?": "recent_changes",
        "What patterns have been recorded?": "recorded_patterns",
        "What information is uncertain?": "uncertainty",
        "What information is missing?": "missing_information",
        "What does the person prefer?": "person_preferences",
        "Who is this person?": "person_identity",
        "Tell me about her life story and interests.": "person_identity",
        "What are her hobbies?": "person_identity",
        "Which wishes should caregivers consider?": "person_wishes",
        "What is important to her?": "person_wishes",
        "What should be clarified with another caregiver?": "caregiver_clarification",
        "What may be useful to discuss with a healthcare professional?": "professional_discussion",
    }
    for question, expected in cases.items():
        assert classify_companion_question_intent(question) == expected
        assert phase4_intent_requires_historical_scan(question) is True
    assert phase4_intent_requires_historical_scan("Hello there") is False
    assert is_vague_longitudinal_recall_request("She's been having another difficult week.") is True
    assert is_vague_longitudinal_recall_request("The same problem is happening again.") is True
    assert is_vague_longitudinal_recall_request("It is similar to last time.") is True
    assert is_vague_longitudinal_recall_request("Hello there") is False
    # Vague recurrence language is still a care-journey reference. It must
    # retrieve history rather than treating the caregiver as a first-time reporter.
    for question in (
        "She's been having another difficult week.",
        "The same problem is happening again.",
        "It is similar to last time.",
        "She's back to the previous situation.",
    ):
        assert classify_companion_question_intent(question) == "care_journey"
        assert phase4_intent_requires_historical_scan(question) is True


def test_person_voice_requires_explicit_person_speaker_not_caregiver_creator():
    context = {
        "sources": {
            "assertions": {
                "items": [
                    {
                        "id": "assertion-person",
                        "field": "personal_preference",
                        "asserted_value": "Prefers quiet meals",
                        "source_label": "person",
                        "assertion_status": "accepted",
                        "epistemic_state": "reported",
                    },
                    {
                        "id": "assertion-caregiver",
                        "field": "personal_preference",
                        "asserted_value": "Prefers quiet meals",
                        "source_label": "daughter",
                        "created_by_caregiver_id": "caregiver-1",
                        "assertion_status": "accepted",
                    },
                ]
            }
        }
    }
    result = extract_explicit_person_voice_records(context)
    assert [item["source_id"] for item in result] == ["assertion-person"]
    assert result[0]["record"]["person_voice_attribution"] == "explicit_person_speaker_field:source_label"


def test_person_voice_does_not_promote_inference_or_retired_records():
    context = {
        "sources": {
            "assertions": {
                "items": [
                    {
                        "id": "inferred",
                        "field": "communication_preference",
                        "asserted_value": "Prefers short questions",
                        "source_speaker": "person",
                        "epistemic_state": "inferred",
                        "assertion_status": "accepted",
                    },
                    {
                        "id": "withdrawn",
                        "field": "personal_wish",
                        "source_text": "Wants to remain at home",
                        "source_speaker": "person",
                        "assertion_status": "withdrawn",
                    },
                    {
                        "id": "caregiver-observation",
                        "field": "comfort_preference",
                        "source_text": "Seems calmer with music",
                        "source_speaker": "caregiver",
                        "assertion_status": "accepted",
                    },
                ]
            }
        }
    }
    assert extract_explicit_person_voice_records(context) == []


def test_person_voice_unknown_status_is_not_promoted_as_current():
    context = {
        "sources": {
            "assertions": {
                "items": [{
                    "id": "assertion-unknown-currentness",
                    "field": "personal_preference",
                    "asserted_value": "Enjoys familiar music",
                    "reported_by_role": "patient",
                }]
            }
        }
    }
    result = extract_explicit_person_voice_records(context)
    assert len(result) == 1
    assert result[0]["source_id"] == "assertion-unknown-currentness"
    assert result[0]["record"]["person_voice_status"] == "historical_or_currentness_unknown"


def test_significance_lineage_fails_closed_when_live_source_status_is_unknown():
    # The status captured when an assessment was created is not proof that its
    # source remains current in today's LCR projection.
    assert _source_is_currently_usable("accepted", "accepted") is True
    assert _source_is_currently_usable("", "accepted") is False
    assert _source_is_currently_usable("unknown", "accepted") is False
    assert _source_is_currently_usable("withdrawn", "accepted") is False
    assert _source_is_currently_usable("accepted", "") is False
    assert _source_is_currently_usable("accepted", "withdrawn") is False
    assert _source_is_currently_usable("pending_review", "accepted") is False
    assert _source_is_currently_usable("recorded", "recorded") is True
    assert _source_is_currently_usable("reported", "reported") is True
    assert _source_is_currently_usable("contradictory", "contradictory") is True
    assert _source_is_currently_usable("inferred", "inferred") is False



class _QueryResult:
    def __init__(self, rows):
        self.rows = rows

    def filter(self, *args, **kwargs):
        return self

    def order_by(self, *args, **kwargs):
        return self

    def limit(self, *args, **kwargs):
        return self

    def all(self):
        return self.rows


class _SignificanceDB:
    def __init__(
        self, assessment, evidence_link, *,
        document_reviews=None, evidence_reviews=None, resolution_events=None,
        person_voice_rows=None, significance_review_events=None,
    ):
        self.assessments = assessment if isinstance(assessment, list) else [assessment]
        self.evidence_links = evidence_link if isinstance(evidence_link, list) else [evidence_link]
        self.document_reviews = list(document_reviews or [])
        self.evidence_reviews = list(evidence_reviews or [])
        self.resolution_events = list(resolution_events or [])
        self.person_voice_rows = list(person_voice_rows or [])
        self.significance_review_events = list(significance_review_events or [])

    def query(self, model):
        if model is SignificanceAssessment:
            return _QueryResult(self.assessments)
        if model is SignificanceAssessmentEvidence:
            return _QueryResult(self.evidence_links)
        if model is SignificanceAssessmentReviewEvent:
            return _QueryResult(self.significance_review_events)
        if model is DocumentReviewEvent:
            return _QueryResult(self.document_reviews)
        if model is EvidenceReviewRecord:
            return _QueryResult(self.evidence_reviews)
        if model is ContradictionResolutionEvent:
            return _QueryResult(self.resolution_events)
        if model is CareAssertion:
            return _QueryResult(self.person_voice_rows)
        raise AssertionError(f"Unexpected query model: {model!r}")


def test_companion_does_not_load_assessment_when_live_evidence_status_is_missing():
    assessment = SimpleNamespace(
        id="assessment-1", created_at=datetime(2026, 12, 1, tzinfo=timezone.utc),
        subject_type="care_change", subject_id="change-1", target_type="change",
        target_id="change-1", verdict="significant", evidence_status="supported",
        explanation="A relevant change was recorded", dimensions=[],
        algorithm_version="v1", version=1, reassessment_reason="source_review",
    )
    link = SimpleNamespace(
        assessment_id="assessment-1", person_id="person-1",
        source_type="assertion", source_id="assertion-1",
        evidence_role="supporting", source_status="accepted",
        occurred_at=None, recorded_at=None, temporal_precision="unknown",
    )
    context = {"sources": {"assertions": {"items": [{
        "id": "assertion-1", "evidence_ids": ["evidence-1"],
    }]}}}
    # The source ID is present, but its live lifecycle status is absent. The
    # assessment-time "accepted" value must not fill that missing live status.
    result = load_relevant_significance_assessments(
        _SignificanceDB(assessment, link), "person-1", context,
        "What has changed recently?",
    )
    assert result == []


def test_companion_loads_assessment_only_when_live_and_historical_statuses_are_current():
    assessment = SimpleNamespace(
        id="assessment-2", created_at=datetime(2026, 12, 1, tzinfo=timezone.utc),
        subject_type="care_change", subject_id="change-2", target_type="change",
        target_id="change-2", verdict="significant", evidence_status="supported",
        explanation="A relevant care change", dimensions=[],
        algorithm_version="v1", version=1, reassessment_reason="source_review",
    )
    link = SimpleNamespace(
        assessment_id="assessment-2", person_id="person-1",
        source_type="assertion", source_id="assertion-2",
        evidence_role="supporting", source_status="accepted",
        occurred_at=None, recorded_at=None, temporal_precision="unknown",
    )
    context = {"sources": {"assertions": {"items": [{
        "id": "assertion-2", "record_status": "accepted",
    }]}}}
    result = load_relevant_significance_assessments(
        _SignificanceDB(assessment, link), "person-1", context,
        "What has changed recently?",
    )
    assert len(result) == 1
    assert result[0]["source_id"] == "assessment-2"



def test_live_lifecycle_status_resolution_rejects_conflicting_fields():
    assert _resolve_retrieved_source_status({
        "record_status": "accepted", "assertion_status": "accepted",
    }) == "accepted"
    assert _resolve_retrieved_source_status({
        "record_status": "accepted", "assertion_status": "withdrawn",
    }) == ""
    assert _resolve_retrieved_source_status({
        "epistemic_status": "reported",
    }) == ""


def test_retrieved_evidence_status_uses_live_epistemic_state():
    context = {"sources": {"evidence": {"items": [{
        "id": "evidence-reported",
        "evidence_status": "reported",
        "epistemic_status": "reported",
    }]}}}
    assert _retrieved_source_statuses(context) == {("evidence", "evidence-reported"): "reported"}


def test_significance_response_exposes_both_assessment_and_live_source_status():
    assessment = SimpleNamespace(
        id="assessment-3", created_at=datetime(2026, 12, 1, tzinfo=timezone.utc),
        subject_type="care_change", subject_id="change-3", target_type="change",
        target_id="change-3", verdict="significant", evidence_status="reported",
        explanation="A relevant care change", dimensions=[],
        algorithm_version="v1", version=1, reassessment_reason="initial_assessment",
    )
    link = SimpleNamespace(
        assessment_id="assessment-3", person_id="person-1",
        source_type="care_event", source_id="event-3",
        evidence_role="contributing_event", source_status="recorded",
        occurred_at=None, recorded_at=None, temporal_precision="unknown",
    )
    context = {"sources": {"events": {"items": [{
        "id": "event-3", "status": "recorded",
    }]}}}
    result = load_relevant_significance_assessments(
        _SignificanceDB(assessment, link), "person-1", context,
        "What has changed recently?",
    )
    assert len(result) == 1
    lineage = result[0]["record"]["evidence_lineage"][0]
    assert lineage["assessment_source_status"] == "recorded"
    assert lineage["current_source_status"] == "recorded"



def test_phase4_response_sections_are_extracted_only_from_explicit_headings():
    from app.services.companion_phase4 import extract_companion_response_sections

    reply = """Recorded evidence:
A caregiver recorded a change on Tuesday.

Interpretation:
This may represent a change from the usual routine.

Uncertainty:
The reason is not established.

Suggested follow-up:
Ask the caregiver who was present what they observed."""
    sections = extract_companion_response_sections(reply)
    assert "change on Tuesday" in sections["recorded_evidence"]
    assert "may represent" in sections["interpretation"]
    assert "not established" in sections["uncertainty"]
    assert "Ask the caregiver" in sections["suggested_follow_up"]


def test_phase4_response_metadata_reports_missing_sections_without_inventing_them():
    from app.services.companion_phase4 import build_companion_phase4_response_metadata

    metadata = build_companion_phase4_response_metadata(
        "What has changed recently?", "Recorded evidence:\nOne entry was saved."
    )
    assert metadata["structure_status"] == "partial"
    assert metadata["present_sections"] == ["recorded_evidence"]
    assert set(metadata["missing_sections"]) == {"interpretation", "uncertainty", "suggested_follow_up"}


def test_phase4_response_metadata_is_not_applied_to_general_chat():
    from app.services.companion_phase4 import build_companion_phase4_response_metadata

    assert build_companion_phase4_response_metadata("Hello", "Hello there") is None



def test_phase4_response_parser_accepts_markdown_and_numbered_headings():
    from app.services.companion_phase4 import extract_companion_response_sections

    reply = """### 1. Recorded evidence:
A caregiver recorded a preference.

**2. Interpretation**
This may reflect a choice.

### 3. Uncertainty:
The record does not establish whether it remains current.

**4. Suggested follow-up**
Confirm the preference with the person when appropriate."""
    sections = extract_companion_response_sections(reply)
    assert "recorded a preference" in sections["recorded_evidence"]
    assert "may reflect" in sections["interpretation"]
    assert "does not establish" in sections["uncertainty"]
    assert "Confirm the preference" in sections["suggested_follow_up"]



def test_person_voice_labels_caregiver_entered_expression_as_reported_not_direct():
    context = {"sources": {"assertions": {"items": [{
        "id": "assertion-caregiver-recorded",
        "field": "personal_preference",
        "asserted_value": "Prefers familiar music",
        "source_speaker": "person",
        "assertion_status": "accepted",
        "created_by_caregiver_id": "caregiver-1",
    }]}}}
    result = extract_explicit_person_voice_records(context)
    assert len(result) == 1
    assert result[0]["record"]["person_voice_status"] == "caregiver_recorded_person_expression"


def test_person_voice_rejects_conflicting_or_withdrawn_lifecycle_status():
    context = {"sources": {"assertions": {"items": [{
        "id": "assertion-conflicting-status",
        "field": "personal_wish",
        "asserted_value": "Wants to remain at home",
        "source_speaker": "person",
        "assertion_status": "accepted",
        "record_status": "withdrawn",
    }]}}}
    assert extract_explicit_person_voice_records(context) == []


def test_phase4_response_structure_is_a_required_validation_gate():
    from app.services.companion_phase4 import companion_phase4_response_is_incomplete

    assert companion_phase4_response_is_incomplete(
        "What has changed recently?", "A change was recorded last week."
    )
    complete = """Recorded evidence:
A change was recorded last week.

Interpretation:
This may be different from the earlier routine.

Uncertainty:
The reason is not established.

Suggested follow-up:
Ask the caregiver who was present."""
    assert not companion_phase4_response_is_incomplete("What has changed recently?", complete)
    assert not companion_phase4_response_is_incomplete("Hello", "Hello there")



def test_patient_reported_source_label_is_attributed_but_not_direct_capture():
    context = {"sources": {"assertions": {"items": [{
        "id": "assertion-patient-reported",
        "field": "personal_preference",
        "asserted_value": "Prefers familiar music",
        "source_label": "patient_reported",
        "assertion_status": "accepted",
        "created_by_caregiver_id": "caregiver-2",
    }]}}}
    result = extract_explicit_person_voice_records(context)
    assert len(result) == 1
    assert result[0]["record"]["person_voice_attribution"] == "explicit_person_speaker_field:source_label"
    assert result[0]["record"]["person_voice_status"] == "caregiver_recorded_person_expression"



def test_nested_patient_reported_document_attribution_is_preserved_as_caregiver_reported():
    context = {"sources": {"assertions": {"items": [{
        "id": "assertion-document-person-voice",
        "field": "personal_preference",
        "asserted_value": "Prefers a quiet evening routine",
        "source_label": "Person's own words, recorded in a caregiver-reviewed document",
        "assertion_status": "accepted",
        "epistemic_state": "reported",
        "created_by_caregiver_id": "caregiver-3",
        "source_context": {
            "kind": "caregiver_reviewed_document_candidate",
            "authority": "caregiver_reviewed_report_not_independently_verified",
            "document_candidate": {"source_attribution": "patient_reported"},
        },
    }]}}}
    result = extract_explicit_person_voice_records(context)
    assert len(result) == 1
    record = result[0]["record"]
    assert record["person_voice_attribution"] == (
        "explicit_person_speaker_field:source_context.document_candidate.source_attribution"
    )
    assert record["person_voice_status"] == "caregiver_recorded_person_expression"
    assert record["source_attribution"] == "patient_reported"
    assert "source_context" not in record
    assert "created_by_caregiver_id" not in record


def test_significance_assessment_is_excluded_when_any_linked_source_is_missing_from_retrieval():
    assessment = SimpleNamespace(
        id="assessment-partial", created_at=datetime(2026, 12, 1, tzinfo=timezone.utc),
        subject_type="care_change", subject_id="change-partial", target_type="change",
        target_id="change-partial", verdict="significant", evidence_status="reported",
        explanation="A multi-source care change", dimensions=[],
        algorithm_version="v1", version=1, reassessment_reason="initial_assessment",
    )
    links = [
        SimpleNamespace(
            assessment_id="assessment-partial", person_id="person-1",
            source_type="care_event", source_id="event-present",
            evidence_role="supporting", source_status="recorded",
            occurred_at=None, recorded_at=None, temporal_precision="unknown",
        ),
        SimpleNamespace(
            assessment_id="assessment-partial", person_id="person-1",
            source_type="care_event", source_id="event-not-retrieved",
            evidence_role="contradicting", source_status="recorded",
            occurred_at=None, recorded_at=None, temporal_precision="unknown",
        ),
    ]
    context = {"sources": {"events": {"items": [{
        "id": "event-present", "status": "recorded",
    }]}}}
    records, coverage = load_relevant_significance_assessments_with_coverage(
        _SignificanceDB(assessment, links), "person-1", context,
        "What has changed recently?",
    )
    assert records == []
    assert coverage["status"] == "incomplete_lineage"
    assert coverage["excluded_incomplete_lineage_assessments"] == 1
    assert "does not prove" in coverage["interpretation_limit"]



def test_assessment_dimension_evidence_is_limited_to_its_own_complete_lineage():
    assessment = SimpleNamespace(
        id="assessment-dimension", created_at=datetime(2026, 12, 1, tzinfo=timezone.utc),
        subject_type="care_change", subject_id="change-dimension", target_type="change",
        target_id="change-dimension", verdict="significant", evidence_status="reported",
        explanation="A relevant care change",
        dimensions=[{"name": "recurrence", "evidence_ids": ["event-linked", "event-unrelated"]}],
        algorithm_version="v1", version=1, reassessment_reason="initial_assessment",
    )
    link = SimpleNamespace(
        assessment_id="assessment-dimension", person_id="person-1",
        source_type="care_event", source_id="event-linked",
        evidence_role="supporting", source_status="recorded",
        occurred_at=None, recorded_at=None, temporal_precision="unknown",
    )
    context = {"sources": {"events": {"items": [
        {"id": "event-linked", "status": "recorded"},
        {"id": "event-unrelated", "status": "recorded"},
    ]}}}
    result = load_relevant_significance_assessments(
        _SignificanceDB(assessment, link), "person-1", context,
        "What patterns have been recorded?",
    )
    assert len(result) == 1
    assert result[0]["record"]["dimensions"][0]["evidence_ids"] == ["event-linked"]



def test_phase4_context_builder_skips_engine_queries_for_general_chat():
    class _UnexpectedDB:
        def query(self, model):
            raise AssertionError("Phase 4 engines must not query for general chat")

    assert build_companion_phase4_context_lines(
        db=_UnexpectedDB(),
        person_id="person-1",
        shared_lcr_context={"sources": {}},
        question="Hello there",
    ) == []


def test_care_journey_recall_includes_latest_lineage_checked_significance_candidates():
    from app.services.companion_phase4 import _assessment_relevance

    assessment = SimpleNamespace(
        subject_type="care_change",
        target_type="change",
        explanation="Appetite and mobility observations were recorded.",
        dimensions=[],
    )
    assert _assessment_relevance(
        assessment, "What's been happening with Mum?", "care_journey",
    ) == 1


def test_broad_care_journey_questions_trigger_historical_projection():
    from app.services.companion_phase4 import (
        classify_companion_question_intent,
        phase4_intent_requires_historical_scan,
    )

    for question in (
        "What's been happening with Mum?",
        "What has been going on with Mom recently?",
        "How has she been doing lately?",
        "I need the overall care picture.",
        "Help me understand the care journey.",
        "She's been having another difficult week.",
        "It's been a hard week again.",
        "This is similar to the previous time.",
    ):
        assert classify_companion_question_intent(question) == "care_journey", question
        assert phase4_intent_requires_historical_scan(question) is True, question

    for question in (
        "What have I told you about her sleep?",
        "What did we discuss about Mum's appetite?",
    ):
        assert classify_companion_question_intent(question) == "conversation_history"
        assert phase4_intent_requires_historical_scan(question) is True


def test_caregiver_updates_trigger_longitudinal_retrieval_across_multi_day_changes():
    cases = [
        "Mum hasn't been feeling well today. She's unusually tired.",
        "She barely ate anything today. She also spent most of the afternoon sleeping.",
        "She didn't want to get out of bed this morning. She's still very weak.",
        "Getting her to walk around the house has become difficult.",
        "Mum seems a little better today, but she's still not eating properly.",
    ]
    for update in cases:
        assert classify_companion_question_intent(update) == "care_update", update
        assert phase4_intent_requires_historical_scan(update) is True, update


def test_vague_recurrence_retrieves_prior_episode_without_assuming_it_has_returned(monkeypatch):
    import json
    import app.services.companion_phase4 as phase4

    monkeypatch.setattr(
        phase4, "_augment_person_voice_context_from_database",
        lambda *args, **kwargs: {},
    )
    monkeypatch.setattr(
        phase4, "load_relevant_significance_assessments_with_coverage",
        lambda *args, **kwargs: ([], {"status": "not_assessed"}),
    )
    import app.services.cide_decision_engine as cide
    monkeypatch.setattr(
        cide, "load_current_cide_decision_context",
        lambda *args, **kwargs: {
            "status": "available",
            "decisions": [{
                "classification": "attention_candidate",
                "urgency": "prompt",
                "title": "Repeated changes need review",
                "finding": "Several dated observations are present.",
                "recommended_action": "Review the observations with the care team.",
            }],
            "review_required_decision_count": 0,
            "source_scan_truncated": False,
            "interpretation_limit": "Advisory only; not a diagnosis or accepted LCR fact.",
        },
    )
    shared = {
        "retrieval_contract": {"person_scope": "person-1"},
        "historical_understanding": {
            "retrieval_status": "available",
            "event_range": {"from": "2026-11-20", "to": "2026-11-22", "precision": "date"},
            "coverage": {
                "history_coverage": "complete",
                "retrieval_scan_complete": True,
                "retrieval_projection_complete": True,
                "historical_projection_complete": True,
                "truncated_sections": [],
            },
            "evidence": [{
                "record_id": "prior-sleep-change",
                "source_type": "assertions",
                "field": "sleep",
                "content": "Mother was sleeping more than usual.",
                "event_time": "2026-11-20",
                "event_time_precision": "date",
                "recorded_at": "2026-11-20T18:00:00+00:00",
                "epistemic_status": "reported",
                "information_status": "reported",
            }],
            "patterns": [], "changes": [], "conflicts": [],
            "corrections": [], "missing_information": [],
            "trajectory_candidates": [],
        },
    }
    question = "She's been having another difficult week."
    lines = phase4.build_companion_phase4_context_lines(
        db=object(), person_id="person-1", shared_lcr_context=shared,
        question=question,
    )
    joined = "\n".join(lines)
    assert "prior-sleep-change" in joined
    assert "Care intelligence decision context (advisory; not an LCR fact or diagnosis)" in joined
    assert "Repeated changes need review" in joined
    cide_line = next(
        line for line in lines
        if line.startswith("Care intelligence decision context")
    )
    cide_payload = json.loads(cide_line[cide_line.index("{"):])["record"]
    assert "source_snapshot" not in str(cide_payload)
    assert "decision_id" not in str(cide_payload)
    assert len(cide_payload["decisions"][0]["finding"]) <= 280
    communication_line = next(
        line for line in lines if line.startswith("Care journey communication rules:")
    )
    payload = json.loads(communication_line[communication_line.index("{"):])
    assert "same-person time window is a timeline grouping, not proof" in payload["record"]["rules"]
    assert "No candidate does not prove the events are independent." in payload["record"]["rules"]
    recurrence = payload["record"]["vague_recurrence_handling"]
    assert recurrence["triggered"] is True
    assert "Never assume that the same problem has returned." in recurrence["when_triggered"]
    assert "no relevant earlier episode" in recurrence["if_no_relevant_history"]
    assert "retrieved history is incomplete" in recurrence["if_history_is_incomplete"]
    manifest = phase4.build_companion_phase4_context_manifest(question, lines)
    assert manifest["manifest_version"] == "phase4-context-manifest-v2"
    assert manifest["care_intelligence_decisions"]["retrieval_coverage"]["status"] == "available"
    assert manifest["care_intelligence_decisions"]["retrieval_coverage"]["decision_count"] == 1


def test_care_update_detection_wins_when_the_same_message_also_asks_about_a_doctor():
    cases = [
        "Mum has been much weaker this morning. Should I call her doctor?",
        "Mom is off her food again and I want to ask the nurse about it.",
        "She's been acting differently and sleeping all day.",
        "Getting her dressed has become much harder this week.",
    ]
    for message in cases:
        assert is_care_update_message(message), message
        assert classify_companion_question_intent(message) == "care_update", message
        assert phase4_intent_requires_historical_scan(message) is True, message


def test_longitudinal_context_exposes_dated_lcr_history_and_its_limits():
    import json

    shared = {
        "retrieval_contract": {"person_scope": "person-1"},
        "historical_understanding": {
            "retrieval_status": "available",
            "event_range": {"from": "2026-12-01", "to": "2026-12-03", "precision": "date_bounds_only_or_mixed"},
            "coverage": {
                "history_coverage": "complete",
                "retrieval_scan_complete": True,
                "retrieval_projection_complete": True,
                "historical_projection_complete": True,
                "truncated_sections": [],
                "projection_counts": {"trajectory_candidates": 1},
                "projection_limits": {"trajectory_candidates": 12},
            },
            "evidence": [{
                "record_id": "assertion-sleep-1",
                "source_type": "assertions",
                "field": "sleep",
                "content": "Sleeping more than usual.",
                "event_time": "2026-12-01",
                "event_time_precision": "date",
                "recorded_at": "2026-12-01T18:00:00+00:00",
                "epistemic_status": "reported",
                "information_status": "reported",
                "reporter_attributed": True,
                "source_status": "accepted",
                "confidence": 0.82,
                "chronology_order": "date_group_only",
            }],
            "patterns": [{
                "subject": "person",
                "attribute": "sleep",
                "value": "sleeping more than usual",
                "occurrence_count": 3,
                "event_dates": ["2026-12-01", "2026-12-02", "2026-12-03"],
                "supporting_record_ids": ["assertion-sleep-1", "assertion-sleep-2", "assertion-sleep-3"],
                "status": "documented_recurrence_candidate",
                "interpretation_limit": "Repeated reports do not establish cause.",
            }],
            "changes": [{
                "source_type": "observed_value_comparison",
                "subject": "person",
                "attribute": "appetite",
                "earlier_record_ids": ["assertion-appetite-1"],
                "later_record_ids": ["assertion-appetite-2"],
                "event_dates": ["2026-12-01", "2026-12-03"],
                "status": "documented_value_change_candidate",
            }],
            "trajectory_candidates": [{
                "subject_type": "person",
                "subject_id": "person-1",
                "start_event_day": "2026-12-01",
                "end_event_day": "2026-12-03",
                "event_day_span": 2,
                "maximum_adjacent_gap_days": 14,
                "maximum_window_span_days": 90,
                "distinct_attributes": ["appetite", "sleep"],
                "supporting_record_ids": ["assertion-sleep-1", "assertion-appetite-1"],
                "supporting_records": [{
                    "record_id": "assertion-sleep-1",
                    "source_type": "assertions",
                    "attribute": "sleep",
                    "content": "Sleeping more than usual.",
                    "event_day": "2026-12-01",
                    "event_time": "2026-12-01T08:00:00+00:00",
                    "event_time_precision": "exact",
                    "event_timezone": "UTC",
                    "recorded_at": "2026-12-01T18:00:00+00:00",
                    "chronology_order": "exact_timestamp",
                    "epistemic_status": "reported",
                    "information_status": "reported",
                }],
                "status": "multi_domain_change_window_candidate",
                "direction": "not_established",
                "direction_sequence": [
                    {"event_day": "2026-12-01", "reported_directions": ["improvement"]},
                    {"event_day": "2026-12-02", "reported_directions": ["worsening"]},
                ],
                "direction_sequence_count": 2,
                "direction_sequence_truncated": False,
                "relationship_established": False,
                "causation_established": False,
                "interpretation_limit": "Temporal co-occurrence does not establish causation.",
            }],
            "conflicts": [],
            "corrections": [],
            "missing_information": [],
            "interpretation_boundary": "Derived from linked LCR records only.",
        },
    }
    line = build_longitudinal_care_context_line(person_id="person-1", shared_lcr_context=shared)
    assert line is not None
    payload = json.loads(line[line.index("{"):])
    assert payload["source_type"] == "longitudinal_care_understanding"
    record = payload["record"]
    assert record["current_message_is_lcr_evidence"] is False
    assert record["retrieved_historical_evidence"][0]["event_time"] == "2026-12-01"
    assert record["retrieved_historical_evidence"][0]["recorded_at"].startswith("2026-12-01T18")
    assert record["retrieved_historical_evidence"][0]["reporter_attributed"] is True
    assert record["retrieved_historical_evidence"][0]["source_status"] == "accepted"
    assert record["retrieved_historical_evidence"][0]["confidence"] == 0.82
    assert record["documented_recurrence_candidates"][0]["supporting_record_ids"] == [
        "assertion-sleep-1", "assertion-sleep-2", "assertion-sleep-3"
    ]
    assert record["documented_value_change_candidates"][0]["earlier_record_ids"] == ["assertion-appetite-1"]
    assert record["multi_day_trajectory_candidates"][0]["direction"] == "not_established"
    assert record["multi_day_trajectory_candidates"][0]["direction_sequence"] == [
        {"event_day": "2026-12-01", "reported_directions": ["improvement"]},
        {"event_day": "2026-12-02", "reported_directions": ["worsening"]},
    ]
    assert record["multi_day_trajectory_candidates"][0]["direction_sequence_count"] == 2
    assert record["multi_day_trajectory_candidates"][0]["direction_sequence_truncated"] is False
    assert record["multi_day_trajectory_candidates"][0]["event_day_span"] == 2
    assert record["multi_day_trajectory_candidates"][0]["maximum_adjacent_gap_days"] == 14
    assert record["multi_day_trajectory_candidates"][0]["maximum_window_span_days"] == 90
    trajectory_support = record["multi_day_trajectory_candidates"][0]["supporting_records"][0]
    assert trajectory_support["event_time"] == "2026-12-01T08:00:00+00:00"
    assert trajectory_support["event_timezone"] == "UTC"
    assert trajectory_support["recorded_at"] == "2026-12-01T18:00:00+00:00"
    assert trajectory_support["chronology_order"] == "exact_timestamp"
    assert record["multi_day_trajectory_candidates"][0]["causation_established"] is False
    assert any("maximum 90-day window" in rule for rule in record["interpretation_rules"])
    proactive_rule = next(
        rule for rule in record["interpretation_rules"]
        if "proactively bring the specific observations and dates together" in rule
    )
    assert "established personal baseline" in proactive_rule
    assert "never infer urgency from timing alone" in proactive_rule
    assert record["coverage"]["retrieval_scan_complete"] is True
    assert record["coverage"]["trajectory_candidate_count"] == 1
    assert record["coverage"]["trajectory_candidate_limit"] == 12
    assert record["coverage"]["trajectory_candidates_truncated"] is False
    assert any("does not establish cause" in rule for rule in record["interpretation_rules"])
    assert "do not invent an exact within-day sequence" in record["interpretation_rules"][1]
    assert "not a probability of diagnosis" in record["interpretation_rules"][2]
    from app.services.companion_phase4 import build_companion_phase4_context_manifest
    manifest = build_companion_phase4_context_manifest(
        "Mum has been sleeping more and eating less.", [line],
    )
    assert manifest["longitudinal_care_understanding"]["retrieval_coverage"]["coverage"]["trajectory_candidate_count"] == 1
    assert manifest["longitudinal_care_understanding"]["retrieval_coverage"]["coverage"]["trajectory_candidates_truncated"] is False
    assert build_longitudinal_care_context_line(
        person_id="another-person", shared_lcr_context=shared
    ) is None


def test_longitudinal_context_manifest_tracks_only_included_source_records():
    import json
    from app.services.companion_phase4 import build_companion_phase4_context_manifest

    shared = {
        "retrieval_contract": {"person_scope": "person-1"},
        "historical_understanding": {
            "retrieval_status": "insufficient",
            "coverage": {"retrieval_scan_complete": False, "retrieval_projection_complete": False},
            "evidence": [{"record_id": "source-1", "source_type": "assertions"}],
            "patterns": [{
                "supporting_record_ids": ["source-1", "source-2"],
            }],
            "trajectory_candidates": [{
                "supporting_record_ids": ["source-3", "source-4"],
                "direction": "not_established",
                "relationship_established": False,
                "causation_established": False,
            }],
            "changes": [],
            "conflicts": [{
                "record_id": "conflict-source",
                "source_type": "same_day_caregiver_report_disagreement",
                "attribute": "appetite",
                "reports": [{
                    "record_id": "conflict-report-source",
                    "value": "ate half the meal",
                    "reported_by": "caregiver-account-one",
                }],
            }],
            "corrections": [{
                "record_id": "correction-source",
                "source_type": "corrections",
                "target_type": "assertion",
                "status": "processed",
                "original_text": "ate most of lunch",
                "corrected_text": "ate only a few bites",
            }],
            "missing_information": [],
        },
    }
    line = build_longitudinal_care_context_line(person_id="person-1", shared_lcr_context=shared)
    manifest = build_companion_phase4_context_manifest(
        "Mum is not well today.", [line] if line else []
    )
    assert manifest["longitudinal_care_understanding"]["source_ids"] == [
        "source-1", "source-2", "source-3", "source-4",
        "correction-source", "conflict-source", "conflict-report-source",
    ]
    assert manifest["longitudinal_care_understanding"]["retrieval_coverage"]["projection_status"] == "insufficient"
    assert manifest["longitudinal_care_understanding"]["retrieval_coverage"]["coverage"]["retrieval_scan_complete"] is False


def test_ordinary_care_update_receives_current_lineage_checked_significance_context():
    assessment = SimpleNamespace(
        id="assessment-care-update",
        created_at=datetime(2026, 12, 1, tzinfo=timezone.utc),
        subject_type="care_change",
        subject_id="change-care-update",
        target_type="change",
        target_id="change-care-update",
        verdict="significant",
        evidence_status="reported",
        explanation="Several recorded changes may deserve caregiver attention.",
        dimensions=[],
        algorithm_version="v1",
        version=1,
        reassessment_reason="source_review",
    )
    link = SimpleNamespace(
        assessment_id="assessment-care-update",
        person_id="person-1",
        source_type="assertion",
        source_id="assertion-care-update",
        evidence_role="supporting",
        source_status="accepted",
        occurred_at=None,
        recorded_at=None,
        temporal_precision="unknown",
    )
    shared_context = {
        "retrieval_contract": {"person_scope": "person-1"},
        "semantic_relationship_evaluation": {
            "status": "candidate_evaluation_complete",
            "candidate_count": 1,
            "truncated": False,
            "candidates": [{
                "candidate_id": "possible-appetite-link",
                "left_assertion_id": "assertion-left",
                "right_assertion_id": "assertion-right",
                "candidate_relation": "possible_related_reports",
                "temporal_status": "within_observation_window",
                "reporter_relation": "different_reporters",
                "context_status": "context_not_comparable",
                "requires_human_review": True,
                "does_not_establish_truth_or_causation": True,
            }],
        },
        "historical_understanding": {
            "retrieval_status": "available",
            "event_range": {"from": "2026-12-01", "to": "2026-12-02", "precision": "date_bounds_only_or_mixed"},
            "coverage": {
                "history_coverage": "complete",
                "retrieval_scan_complete": True,
                "retrieval_projection_complete": True,
                "historical_projection_complete": True,
                "truncated_sections": [],
            },
            "evidence": [{
                "record_id": "assertion-prior-sleep",
                "source_type": "assertions",
                "field": "sleep",
                "content": "Sleeping more than usual.",
                "event_time": "2026-12-01",
                "event_time_precision": "date",
                "recorded_at": "2026-12-01T18:00:00+00:00",
                "epistemic_status": "reported",
                "information_status": "reported",
            }],
            "patterns": [], "changes": [], "conflicts": [],
            "corrections": [], "missing_information": [],
        },
        "person_understanding": {
            "person_id": "person-1",
            "status": "partial",
            "engine_version": "person-understanding-test",
            "policy_version": "policy-test",
            "source_snapshot_sha256": "projection-fingerprint",
            "dependency_manifest": {"status": "partial"},
            "dimensions": {
                "physical_condition": {
                    "status": "partial",
                    "baseline_status": "unknown",
                    "evidence_record_count": 1,
                    "reporting_activity": {
                        "record_count": 1, "distinct_event_days": 1,
                        "distinct_reporters": 1,
                    },
                    "interpretation_limit": "Only part of the available history was retrieved.",
                },
            },
            "wellbeing_intelligence": {
                "status": "partial",
                "history_complete": False,
                "eligible_observations_count": 1,
                "observations": [{
                    "record_id": "wellbeing-sleep",
                    "title": "Sleeping more",
                    "domain": "sleep",
                    "attribute": "sleep",
                    "value": "increased",
                    "occurred_at": "2026-12-01",
                    "evidence_ids": ["evidence-sleep"],
                }],
                "patterns": [],
                "interpretation_limit": "The observation history is incomplete.",
            },
            "functional_ability_intelligence": {
                "status": "partial",
                "retrieval_status": "partial",
                "history_complete": False,
                "history_truncated": True,
                "currentness_check_complete": False,
                "profiles": [{
                    "activity": "walking",
                    "activity_label": "Walking",
                    "change": "unknown",
                    "evidence_ids": ["evidence-walking"],
                    "baseline": {
                        "label": "Usually walks independently",
                        "status": "established",
                        "evidence_ids": ["baseline-private-id"],
                    },
                    "current": {
                        "assistance_required_label": "Needs some help",
                        "status": "observed",
                        "evidence_ids": ["current-private-id"],
                    },
                    "measure_profiles": {},
                }],
                "caregiver_follow_up_candidates": [],
                "overall_interpretation": "The available activity records are incomplete.",
                "unobserved_activities_are_unknown": True,
                "causation_assessed": False,
            },
            "relationships": {"source_relationship_count": 0, "suspected_context_association_count": 0},
            "quality": {
                "retrieval_complete": False,
                "baseline_retrieval_complete": False,
                "behavioural_retrieval_complete": False,
                "history_coverage": "partial_source_history",
                "baseline_status": "unknown",
            },
            "personhood": {},
            "interpretation_boundary": "Partial projection only.",
        },
        "sources": {"assertions": {"items": [
            {
                "id": "assertion-care-update",
                "person_id": "person-1",
                "record_status": "accepted",
            },
            {
                "id": "assertion-left",
                "person_id": "person-1",
                "field": "appetite",
                "source_text": "Mum ate half her lunch.",
                "assertion_status": "accepted",
                "epistemic_state": "reported",
                "created_by_caregiver_id": "caregiver-one",
            },
            {
                "id": "assertion-right",
                "person_id": "person-1",
                "field": "appetite",
                "source_text": "Mum barely ate lunch.",
                "assertion_status": "accepted",
                "epistemic_state": "reported",
                "created_by_caregiver_id": "caregiver-two",
            },
        ]}}
    }

    class _CareUpdateDB(_SignificanceDB):
        def query(self, model):
            if model is CareAssertion:
                raise AssertionError("Care updates must not trigger an unrelated Person's Voice scan")
            return super().query(model)

    lines = build_companion_phase4_context_lines(
        db=_CareUpdateDB(assessment, link),
        person_id="person-1",
        shared_lcr_context=shared_context,
        question="Mum is not well today.",
    )
    joined = "\n".join(lines)
    assert "assessment-care-update" in joined
    assert "Persisted Care Significance assessment" in joined
    assert "Care Significance assessment retrieval coverage" in joined
    assert "Longitudinal care understanding from retrieved Living Care Record history" in joined
    assert "assertion-prior-sleep" in joined
    assert "Person Understanding projection" in joined
    assert "person_understanding_context" in joined
    assert "Possible relationships between recorded reports" in joined
    assert "possible-appetite-link" in joined
    assert "projection_status" in joined
    assert "evidence-sleep" in joined
    assert "evidence-walking" in joined
    assert "Person's Voice retrieval boundary" not in joined
    from app.services.companion_phase4 import build_companion_phase4_context_manifest
    manifest = build_companion_phase4_context_manifest("Mum is not well today.", lines)
    assert manifest["person_understanding"]["projection_status"] == "partial"
    assert set(manifest["person_understanding"]["supporting_source_ids"]) == {
        "evidence-sleep", "evidence-walking",
    }
    assert manifest["semantic_relationships"]["evaluation_status"] == "candidate_evaluation_complete"
    assert set(manifest["semantic_relationships"]["source_ids"]) == {
        "assertion-left", "assertion-right",
    }


def test_phase4_claim_provenance_maps_statements_to_explicit_sections_without_upgrading_support():
    from app.services.companion_phase4 import annotate_phase4_claim_provenance

    reply = """Recorded evidence:
The caregiver recorded that breakfast was partly eaten.

Interpretation:
This may be a change from the usual routine.

Uncertainty:
The reason is not recorded.

Suggested follow-up:
Ask whether the meal was typical."""
    provenance = {"claims": [
        {"claim_id": "c1", "text": "The caregiver recorded that breakfast was partly eaten.", "support_status": "matched_saved_wording"},
        {"claim_id": "c2", "text": "This may be a change from the usual routine.", "support_status": "not_matched_to_saved_wording"},
        {"claim_id": "c3", "text": "The reason is not recorded.", "support_status": "not_matched_to_saved_wording"},
        {"claim_id": "c4", "text": "Ask whether the meal was typical.", "support_status": "not_matched_to_saved_wording"},
    ]}
    result = annotate_phase4_claim_provenance("What has changed recently?", reply, provenance)
    mapped = {claim["claim_id"]: claim["response_section"] for claim in result["claims"]}
    assert mapped == {
        "c1": "recorded_evidence", "c2": "interpretation",
        "c3": "uncertainty", "c4": "suggested_follow_up",
    }
    assert result["claims"][1]["support_status"] == "not_matched_to_saved_wording"
    assert result["phase4_section_coverage"]["sections"]["interpretation"]["unsupported_statement_count"] == 1


def test_phase4_claim_provenance_does_not_invent_section_for_unheaded_text():
    from app.services.companion_phase4 import annotate_phase4_claim_provenance

    result = annotate_phase4_claim_provenance(
        "What has changed recently?", "A caregiver recorded a change.",
        {"claims": [{"claim_id": "c1", "text": "A caregiver recorded a change.", "support_status": "not_matched_to_saved_wording"}]},
    )
    assert result["claims"][0]["response_section"] == "unclassified"
    assert result["phase4_section_coverage"]["unclassified_statement_count"] == 1


def test_phase4_context_manifest_records_only_supplied_source_ids_and_lineage():
    from app.services.companion_phase4 import build_companion_phase4_context_manifest
    import json

    lines = [
        "Person's Voice boundary: " + json.dumps({
            "source_type": "person_voice_context",
            "record": {"status": "explicit_person_attributed_records_found", "records": [
                {"source_type": "assertions", "source_id": "assertion-voice-1"},
            ]},
        }),
        "Care Significance coverage: " + json.dumps({
            "source_type": "significance_assessment_coverage",
            "record": {"status": "complete", "included_assessments": 1},
        }),
        "Persisted assessment: " + json.dumps({
            "source_type": "significance_assessments",
            "source_id": "assessment-1",
            "record": {"id": "assessment-1", "evidence_lineage": [{
                "source_type": "care_event", "source_id": "event-1",
                "evidence_role": "supporting", "assessment_source_status": "recorded",
                "current_source_status": "recorded", "occurred_at": "2026-12-01T00:00:00+00:00",
                "recorded_at": "2026-12-02T00:00:00+00:00", "temporal_precision": "exact",
            }]},
        }),
    ]
    manifest = build_companion_phase4_context_manifest("What has changed recently?", lines)
    assert manifest["person_voice"]["source_ids"] == ["assertion-voice-1"]
    assert manifest["care_significance"]["assessment_ids"] == ["assessment-1"]
    assert manifest["care_significance"]["evidence_lineage"][0]["source_id"] == "event-1"
    assert manifest["care_significance"]["retrieval_coverage"]["status"] == "complete"
    assert "explanation" not in manifest["care_significance"]


def test_phase4_context_manifest_does_not_create_sources_from_unstructured_text():
    from app.services.companion_phase4 import build_companion_phase4_context_manifest

    manifest = build_companion_phase4_context_manifest(
        "What does the person prefer?", ["No structured Phase 4 source envelope here."]
    )
    assert manifest["person_voice"]["source_ids"] == []
    assert manifest["care_significance"]["assessment_ids"] == []
    assert manifest["care_significance"]["evidence_lineage"] == []


def test_phase4_context_lines_survive_lexical_selection_without_duplicates():
    from app.services.companion_phase4 import merge_companion_phase4_context_lines

    phase4 = ["Person's Voice boundary: {\"source_type\":\"person_voice_context\"}"]
    selected = ["LCR event: {\"source_type\":\"events\"}", phase4[0]]
    result = merge_companion_phase4_context_lines(selected, phase4)
    assert result.count(phase4[0]) == 1
    assert result[0] == selected[0]


def test_significance_source_status_lookup_is_type_scoped_for_colliding_ids():
    from app.services.companion_phase4 import _retrieved_source_statuses

    collision = "same-polymorphic-id"
    context = {"sources": {
        "events": {"items": [{"id": collision, "status": "withdrawn"}]},
        "evidence": {"items": [{"id": collision, "evidence_status": "recorded"}]},
    }}
    statuses = _retrieved_source_statuses(context)
    assert statuses[("care_event", collision)] == "withdrawn"
    assert statuses[("evidence", collision)] == "recorded"


def test_significance_source_status_lookup_does_not_accept_unknown_source_type():
    from app.services.companion_phase4 import _retrieved_source_statuses

    context = {"sources": {
        "events": {"items": [{"id": "event-1", "status": "recorded"}]},
    }}
    statuses = _retrieved_source_statuses(context)
    assert ("unknown_polymorphic_table", "event-1") not in statuses


def test_significance_retrieval_maps_review_and_conflict_source_types():
    from app.services.companion_phase4 import _retrieved_source_statuses

    context = {"sources": {
        "evidence_reviews": {"items": [{"id": "review-1", "outcome": "supported"}]},
        "contradictions": {"items": [{"id": "conflict-1", "resolution_status": "unresolved"}]},
        "contradiction_resolution_events": {"items": [{"id": "resolution-1", "new_status": "partially_resolved"}]},
    }}
    statuses = _retrieved_source_statuses(context)
    assert statuses[("evidence_review_record", "review-1")] == "supported"
    assert statuses[("contradiction", "conflict-1")] == "unresolved"
    assert statuses[("contradiction_resolution_event", "resolution-1")] == "partially_resolved"


def test_significance_baseline_lineage_is_checked_against_immutable_assessment_snapshot():
    assessment = SimpleNamespace(
        id="assessment-baseline", created_at=datetime(2026, 12, 1, tzinfo=timezone.utc),
        subject_type="care_change", subject_id="change-baseline", target_type="change",
        target_id="change-baseline", verdict="significant", evidence_status="reported",
        explanation="A relevant care change", dimensions=[], algorithm_version="v1",
        version=1, reassessment_reason="initial_assessment",
        source_snapshot={"baseline": {
            "id": "baseline-1", "coverage_status": "covered",
            "window_start": "2026-10-01T00:00:00+00:00",
            "window_end": "2026-10-31T23:59:59+00:00",
        }},
    )
    event_link = SimpleNamespace(
        assessment_id="assessment-baseline", person_id="person-1",
        source_type="care_event", source_id="event-baseline",
        evidence_role="contributing_event", source_status="recorded",
        occurred_at=None, recorded_at=None, temporal_precision="unknown",
    )
    baseline_link = SimpleNamespace(
        assessment_id="assessment-baseline", person_id="person-1",
        source_type="baseline", source_id="baseline-1",
        evidence_role="comparison_baseline", source_status="covered",
        occurred_at=None, recorded_at=None, temporal_precision="date",
    )
    context = {"sources": {"events": {"items": [{
        "id": "event-baseline", "status": "recorded",
    }]}}}
    result = load_relevant_significance_assessments(
        _SignificanceDB(assessment, [event_link, baseline_link]),
        "person-1", context, "What has changed recently?",
    )
    assert len(result) == 1
    lineage = result[0]["record"]["evidence_lineage"]
    baseline = next(item for item in lineage if item["source_type"] == "baseline")
    assert baseline["lineage_validation"] == "immutable_assessment_baseline_snapshot"
    assert baseline["current_source_status"] == "snapshot:covered"


def test_significance_lineage_preserves_inferred_and_unknown_evidence_states():
    assessment = SimpleNamespace(
        id="assessment-epistemic", created_at=datetime(2026, 12, 1, tzinfo=timezone.utc),
        subject_type="care_change", subject_id="change-epistemic", target_type="change",
        target_id="change-epistemic", verdict="insufficient_evidence", evidence_status="unknown",
        explanation="The available information is uncertain", dimensions=[],
        algorithm_version="v1", version=1, reassessment_reason="initial_assessment",
        source_snapshot={},
    )
    event = SimpleNamespace(
        assessment_id="assessment-epistemic", person_id="person-1",
        source_type="care_event", source_id="event-epistemic",
        evidence_role="contributing_event", source_status="recorded",
        occurred_at=None, recorded_at=None, temporal_precision="unknown",
    )
    inferred = SimpleNamespace(
        assessment_id="assessment-epistemic", person_id="person-1",
        source_type="evidence", source_id="evidence-inferred",
        evidence_role="supporting_evidence", source_status="inferred",
        occurred_at=None, recorded_at=None, temporal_precision="unknown",
    )
    unknown = SimpleNamespace(
        assessment_id="assessment-epistemic", person_id="person-1",
        source_type="evidence", source_id="evidence-unknown",
        evidence_role="supporting_evidence", source_status="unknown",
        occurred_at=None, recorded_at=None, temporal_precision="unknown",
    )
    context = {"sources": {
        "events": {"items": [{"id": "event-epistemic", "status": "recorded"}]},
        "evidence": {"items": [
            {"id": "evidence-inferred", "evidence_status": "inferred"},
            {"id": "evidence-unknown", "evidence_status": "unknown"},
        ]},
    }}
    result = load_relevant_significance_assessments(
        _SignificanceDB(assessment, [event, inferred, unknown]),
        "person-1", context, "What remains uncertain?",
    )
    assert len(result) == 1
    by_id = {item["source_id"]: item for item in result[0]["record"]["evidence_lineage"]}
    assert by_id["evidence-inferred"]["lineage_validation"] == "live_epistemic_status_preserved"
    assert by_id["evidence-unknown"]["lineage_validation"] == "live_epistemic_status_preserved"
    assert by_id["evidence-inferred"]["current_source_status"] == "inferred"


def test_evidence_lifecycle_status_takes_precedence_over_epistemic_status():
    from app.services.companion_phase4 import _retrieved_source_statuses

    context = {"sources": {"evidence": {"items": [{
        "id": "evidence-dimensions-differ",
        "evidence_status": "accepted",
        "epistemic_status": "reported",
    }]}}}
    statuses = _retrieved_source_statuses(context)
    assert statuses[("evidence", "evidence-dimensions-differ")] == "accepted"


def test_evidence_status_falls_back_to_epistemic_status_when_lifecycle_missing():
    from app.services.companion_phase4 import _retrieved_source_statuses

    context = {"sources": {"evidence": {"items": [{
        "id": "evidence-no-lifecycle",
        "evidence_status": None,
        "epistemic_status": "inferred",
    }]}}}
    statuses = _retrieved_source_statuses(context)
    assert statuses[("evidence", "evidence-no-lifecycle")] == "inferred"


def test_document_review_event_lineage_is_loaded_from_person_scoped_append_only_table():
    from app.models.capture_analysis import DocumentReviewEvent

    assessment = SimpleNamespace(
        id="assessment-document-review", created_at=datetime(2026, 12, 1, tzinfo=timezone.utc),
        subject_type="care_change", subject_id="change-document-review", target_type="change",
        target_id="change-document-review", verdict="significant", evidence_status="reported",
        explanation="A relevant care change", dimensions=[], algorithm_version="v1",
        version=1, reassessment_reason="initial_assessment", source_snapshot={},
    )
    event_link = SimpleNamespace(
        assessment_id="assessment-document-review", person_id="person-1",
        source_type="care_event", source_id="event-document-review",
        evidence_role="contributing_event", source_status="recorded",
        occurred_at=None, recorded_at=None, temporal_precision="unknown",
    )
    review_link = SimpleNamespace(
        assessment_id="assessment-document-review", person_id="person-1",
        source_type="document_review_event", source_id="review-event-1",
        evidence_role="document_review_decision", source_status="accepted",
        occurred_at=None, recorded_at=None, temporal_precision="unknown",
    )
    review = SimpleNamespace(id="review-event-1", decision="accepted", person_id="person-1")

    class _ReviewDB(_SignificanceDB):
        def query(self, model):
            if model is DocumentReviewEvent:
                return _QueryResult([review])
            return super().query(model)

    context = {"sources": {"events": {"items": [{
        "id": "event-document-review", "status": "recorded",
    }]}}}
    result = load_relevant_significance_assessments(
        _ReviewDB(assessment, [event_link, review_link]),
        "person-1", context, "What has changed recently?",
    )
    assert len(result) == 1
    lineage = result[0]["record"]["evidence_lineage"]
    review_lineage = next(item for item in lineage if item["source_type"] == "document_review_event")
    assert review_lineage["current_source_status"] == "append_only_review_decision:accepted"
    assert review_lineage["lineage_validation"] == "person_scoped_append_only_document_review_event"


def test_person_voice_rejects_conflicting_explicit_speaker_attribution():
    context = {"sources": {"assertions": {"items": [{
        "id": "conflicting-speaker",
        "field": "personal_preference",
        "asserted_value": "Prefers a quiet room",
        "source_speaker": "caregiver",
        "source_label": "person",
        "assertion_status": "accepted",
    }]}}}
    assert extract_explicit_person_voice_records(context) == []


def test_person_voice_does_not_call_an_unbounded_assertion_current():
    context = {"sources": {"assertions": {"items": [{
        "id": "historical-validity-unknown",
        "field": "personal_preference",
        "asserted_value": "Prefers familiar music",
        "source_speaker": "person",
        "assertion_status": "accepted",
    }]}}}
    result = extract_explicit_person_voice_records(context)
    assert len(result) == 1
    assert result[0]["record"]["preference_currentness"] == "currentness_not_established"


def test_person_voice_rejects_conflicting_lifecycle_fields():
    context = {"sources": {"assertions": {"items": [{
        "id": "conflicting-lifecycle",
        "field": "personal_preference",
        "asserted_value": "Prefers familiar music",
        "source_speaker": "person",
        "assertion_status": "accepted",
        "record_status": "superseded",
    }]}}}
    assert extract_explicit_person_voice_records(context) == []


def test_significance_lineage_validates_source_document_role_without_misreading_link_status():
    assessment = SimpleNamespace(
        id="assessment-source-document", created_at=datetime(2026, 12, 1, tzinfo=timezone.utc),
        subject_type="care_change", subject_id="change-source-document", target_type="change",
        target_id="change-source-document", verdict="significant", evidence_status="reported",
        explanation="A relevant care change", dimensions=[], algorithm_version="v1",
        version=1, reassessment_reason="initial_assessment", source_snapshot={},
    )
    event = SimpleNamespace(
        assessment_id="assessment-source-document", person_id="person-1",
        source_type="care_event", source_id="event-source-document",
        evidence_role="contributing_event", source_status="recorded",
        occurred_at=None, recorded_at=None, temporal_precision="unknown",
    )
    document = SimpleNamespace(
        assessment_id="assessment-source-document", person_id="person-1",
        source_type="evidence", source_id="evidence-source-document",
        evidence_role="observation_source_document", source_status="source_document",
        occurred_at=None, recorded_at=None, temporal_precision="unknown",
    )
    context = {"sources": {
        "events": {"items": [{"id": "event-source-document", "status": "recorded"}]},
        "evidence": {"items": [{"id": "evidence-source-document", "evidence_status": "accepted"}]},
    }}
    result = load_relevant_significance_assessments(
        _SignificanceDB(assessment, [event, document]),
        "person-1", context, "What has changed recently?",
    )
    assert len(result) == 1
    item = next(
        row for row in result[0]["record"]["evidence_lineage"]
        if row["source_id"] == "evidence-source-document"
    )
    assert item["current_source_status"] == "accepted"
    assert item["lineage_validation"] == "live_source_document_status_checked"


def test_significance_contextual_association_keeps_non_causal_role_and_checks_event_status():
    assessment = SimpleNamespace(
        id="assessment-context-link", created_at=datetime(2026, 12, 1, tzinfo=timezone.utc),
        subject_type="care_change", subject_id="change-context-link", target_type="change",
        target_id="change-context-link", verdict="significant", evidence_status="reported",
        explanation="A relevant care change", dimensions=[], algorithm_version="v1",
        version=1, reassessment_reason="initial_assessment", source_snapshot={},
    )
    primary = SimpleNamespace(
        assessment_id="assessment-context-link", person_id="person-1",
        source_type="care_event", source_id="event-primary",
        evidence_role="contributing_event", source_status="recorded",
        occurred_at=None, recorded_at=None, temporal_precision="unknown",
    )
    associated = SimpleNamespace(
        assessment_id="assessment-context-link", person_id="person-1",
        source_type="care_event", source_id="event-associated",
        evidence_role="contextual_association", source_status="associated_not_causal",
        occurred_at=None, recorded_at=None, temporal_precision="unknown",
    )
    context = {"sources": {"events": {"items": [
        {"id": "event-primary", "status": "recorded"},
        {"id": "event-associated", "status": "recorded"},
    ]}}}
    result = load_relevant_significance_assessments(
        _SignificanceDB(assessment, [primary, associated]),
        "person-1", context, "What has changed recently?",
    )
    assert len(result) == 1
    item = next(
        row for row in result[0]["record"]["evidence_lineage"]
        if row["source_id"] == "event-associated"
    )
    assert item["assessment_source_status"] == "associated_not_causal"
    assert item["current_source_status"] == "recorded"
    assert item["lineage_validation"] == "live_contextual_event_status_checked"


def test_person_voice_retrieval_coverage_surfaces_bounded_history_and_truncation():
    from app.services.companion_phase4 import build_person_voice_retrieval_coverage

    context = {"sources": {"assertions": {
        "status": "partial",
        "items": [{"id": f"assertion-{i}"} for i in range(20)],
        "returned_count": 20,
        "candidate_count": 47,
        "candidate_scan_complete": False,
        "returned_history_complete": False,
        "has_more": True,
        "limit": 20,
    }}}
    coverage = build_person_voice_retrieval_coverage(context, [{"source_id": "assertion-1"}], limit=8)
    assert coverage["assertion_rows_returned"] == 20
    assert coverage["candidate_count"] == 47
    assert coverage["coverage"] == "potentially_incomplete"
    assert coverage["has_more"] is True


def test_person_voice_multiple_preferences_are_not_silently_collapsed_to_latest():
    from app.services.companion_phase4 import summarize_person_voice_expressions

    records = [
        {"source_id": "voice-1", "record": {"field": "personal_preference", "person_voice_expression": "Prefers quiet meals."}},
        {"source_id": "voice-2", "record": {"field": "personal_preference", "person_voice_expression": "Enjoys meals with family."}},
    ]
    summary = summarize_person_voice_expressions(records)
    assert len(summary) == 1
    assert summary[0]["source_record_count"] == 2
    assert summary[0]["distinct_recorded_expressions"] == [
        "Prefers quiet meals.", "Enjoys meals with family.",
    ]
    assert summary[0]["interpretation"] == "multiple_recorded_expressions_currentness_unresolved"


def test_phase4_intent_classifier_handles_natural_caregiver_phrasings():
    cases = {
        "What is different from before?": "recent_changes",
        "How often does this keep happening?": "recorded_patterns",
        "What remains unclear?": "uncertainty",
        "How sure are we about this report?": "uncertainty",
        "What else do we need to know?": "missing_information",
        "What does she want?": "person_wishes",
        "What would make her feel comfortable?": "person_preferences",
        "What should we check with the family?": "caregiver_clarification",
        "What should I ask the nurse at the visit?": "professional_discussion",
    }
    for question, expected in cases.items():
        assert classify_companion_question_intent(question) == expected, question


def test_person_voice_wording_is_not_assumed_to_be_a_verbatim_quote():
    context = {"sources": {"assertions": {"items": [{
        "id": "person-wording",
        "field": "personal_preference",
        "asserted_value": "Prefers quiet meals",
        "source_text": "Caregiver recorded that the person prefers quiet meals.",
        "source_speaker": "person",
        "assertion_status": "accepted",
    }]}}}
    result = extract_explicit_person_voice_records(context)
    assert len(result) == 1
    assert result[0]["record"]["person_voice_expression_form"] == "recorded_wording_not_verified_verbatim"

    context["sources"]["assertions"]["items"][0]["source_context"] = {"quotation_status": "verbatim"}
    result = extract_explicit_person_voice_records(context)
    assert result[0]["record"]["person_voice_expression_form"] == "explicitly_marked_verbatim"


def test_person_voice_unavailable_assertion_source_is_reported_as_incomplete():
    from app.services.companion_phase4 import build_person_voice_retrieval_coverage

    coverage = build_person_voice_retrieval_coverage(
        {"sources": {"assertions": {"status": "unavailable_schema", "items": []}}},
        [],
    )
    assert coverage["coverage"] == "potentially_incomplete"
    assert coverage["source_status"] == "unavailable_schema"


def test_significance_assessment_query_truncation_is_explicit():
    from app.services.companion_phase4 import load_relevant_significance_assessments_with_coverage

    assessments = [
        SimpleNamespace(
            id=f"assessment-{i}",
            created_at=datetime(2026, 12, 1, tzinfo=timezone.utc),
            subject_type="care_change",
            target_type="change",
            explanation="A care change was recorded",
            dimensions=[],
        )
        for i in range(21)
    ]
    db = _SignificanceDB(assessments, [])
    context = {"sources": {"events": {"items": [{"id": "event-1", "status": "recorded"}]}}}
    _, coverage = load_relevant_significance_assessments_with_coverage(
        db, "person-1", context, "What has changed recently?",
    )
    assert coverage["active_assessments_considered"] == 20
    assert coverage["assessment_query_truncated"] is True
    assert coverage["status"] == "assessment_query_truncated"


def test_significance_assessment_is_excluded_when_linked_event_content_changed_without_status_change():
    assessment = SimpleNamespace(
        id="assessment-stale-event", created_at=datetime(2026, 12, 1, tzinfo=timezone.utc),
        subject_type="care_change", subject_id="change-stale-event", target_type="change",
        target_id="change-stale-event", verdict="significant", evidence_status="reported",
        explanation="A relevant care change", dimensions=[], algorithm_version="v1",
        version=1, reassessment_reason="initial_assessment",
        source_snapshot={"events": [{
            "id": "event-stale", "event_type": "mobility", "title": "Unsteady near kitchen",
            "description": "Caregiver recorded unsteadiness.", "status": "recorded",
            "occurred_at": None, "precision": "unknown", "timezone": None,
            "recorded_at": None, "evidence_ids": [], "reporter_id": "caregiver-1",
        }]},
    )
    link = SimpleNamespace(
        assessment_id="assessment-stale-event", person_id="person-1",
        source_type="care_event", source_id="event-stale",
        evidence_role="contributing_event", source_status="recorded",
        occurred_at=None, recorded_at=None, temporal_precision="unknown",
    )
    context = {"sources": {"events": {"items": [{
        "id": "event-stale", "event_type": "mobility", "title": "Unsteady near stairs",
        "description": "Caregiver recorded unsteadiness.", "status": "recorded",
        "occurred_at": None, "occurred_at_precision": None, "occurred_at_timezone": None,
        "recorded_at": None, "evidence_ids": [], "created_by_caregiver_id": "caregiver-1",
    }]}}}
    result, coverage = load_relevant_significance_assessments_with_coverage(
        _SignificanceDB(assessment, link), "person-1", context,
        "What has changed recently?",
    )
    assert result == []
    assert coverage["excluded_incomplete_lineage_assessments"] == 1


def test_significance_assessment_is_retained_when_linked_event_matches_immutable_snapshot():
    assessment = SimpleNamespace(
        id="assessment-current-event", created_at=datetime(2026, 12, 1, tzinfo=timezone.utc),
        subject_type="care_change", subject_id="change-current-event", target_type="change",
        target_id="change-current-event", verdict="significant", evidence_status="reported",
        explanation="A relevant care change", dimensions=[], algorithm_version="v1",
        version=1, reassessment_reason="initial_assessment",
        source_snapshot={"events": [{
            "id": "event-current", "event_type": "mobility", "title": "Unsteady near kitchen",
            "description": "Caregiver recorded unsteadiness.", "status": "recorded",
            "occurred_at": None, "precision": "unknown", "timezone": None,
            "recorded_at": None, "evidence_ids": [], "reporter_id": "caregiver-1",
        }]},
    )
    link = SimpleNamespace(
        assessment_id="assessment-current-event", person_id="person-1",
        source_type="care_event", source_id="event-current",
        evidence_role="contributing_event", source_status="recorded",
        occurred_at=None, recorded_at=None, temporal_precision="unknown",
    )
    context = {"sources": {"events": {"items": [{
        "id": "event-current", "event_type": "mobility", "title": "Unsteady near kitchen",
        "description": "Caregiver recorded unsteadiness.", "status": "recorded",
        "occurred_at": None, "occurred_at_precision": None, "occurred_at_timezone": None,
        "recorded_at": None, "evidence_ids": [], "created_by_caregiver_id": "caregiver-1",
    }]}}}
    result = load_relevant_significance_assessments(
        _SignificanceDB(assessment, link), "person-1", context,
        "What has changed recently?",
    )
    assert len(result) == 1
    lineage = result[0]["record"]["evidence_lineage"][0]
    assert lineage["lineage_validation"] == "live_source_status_and_immutable_snapshot_match"


def test_significance_evidence_snapshot_is_checked_against_live_source_text_hash():
    assessment = SimpleNamespace(
        id="assessment-evidence-snapshot", created_at=datetime(2026, 12, 1, tzinfo=timezone.utc),
        subject_type="care_change", subject_id="change-evidence-snapshot", target_type="change",
        target_id="change-evidence-snapshot", verdict="significant", evidence_status="accepted",
        explanation="A relevant care change", dimensions=[], algorithm_version="v1",
        version=1, reassessment_reason="initial_assessment",
        source_snapshot={"source_reference_snapshot": [{
            "record_type": "evidence", "id": "evidence-snapshot",
            "status": "accepted", "epistemic_status": "reported",
            "evidence_kind": "caregiver_report", "source_type": "caregiver",
            "reported_by_caregiver_id": "caregiver-1", "uploaded_by_caregiver_id": None,
            "occurred_at": None, "precision": "unknown", "ingested_at": None,
            "source_text_sha256": __import__("hashlib").sha256(b"Original report").hexdigest(),
        }]},
    )
    event = SimpleNamespace(
        assessment_id="assessment-evidence-snapshot", person_id="person-1",
        source_type="care_event", source_id="event-evidence-snapshot",
        evidence_role="contributing_event", source_status="recorded",
        occurred_at=None, recorded_at=None, temporal_precision="unknown",
    )
    evidence = SimpleNamespace(
        assessment_id="assessment-evidence-snapshot", person_id="person-1",
        source_type="evidence", source_id="evidence-snapshot",
        evidence_role="supporting_evidence", source_status="accepted",
        occurred_at=None, recorded_at=None, temporal_precision="unknown",
    )
    context = {"sources": {
        "events": {"items": [{
            "id": "event-evidence-snapshot", "status": "recorded",
        }]},
        "evidence": {"items": [{
            "id": "evidence-snapshot", "evidence_status": "accepted",
            "epistemic_status": "reported", "evidence_kind": "caregiver_report",
            "source_type": "caregiver", "reported_by_caregiver_id": "caregiver-1",
            "uploaded_by_caregiver_id": None, "occurred_at": None,
            "occurred_at_precision": None, "ingested_at": None,
            "source_text_sha256": __import__("hashlib").sha256(b"Changed report").hexdigest(),
        }]},
    }}
    result, coverage = load_relevant_significance_assessments_with_coverage(
        _SignificanceDB(assessment, [event, evidence]),
        "person-1", context, "What has changed recently?",
    )
    assert result == []
    assert coverage["excluded_incomplete_lineage_assessments"] == 1


def test_significance_evidence_snapshot_match_allows_assessment_lineage():
    import hashlib

    source_text = "Original report"
    assessment = SimpleNamespace(
        id="assessment-evidence-snapshot-match", created_at=datetime(2026, 12, 1, tzinfo=timezone.utc),
        subject_type="care_change", subject_id="change-evidence-snapshot-match", target_type="change",
        target_id="change-evidence-snapshot-match", verdict="significant", evidence_status="accepted",
        explanation="A relevant care change", dimensions=[], algorithm_version="v1",
        version=1, reassessment_reason="initial_assessment",
        source_snapshot={"source_reference_snapshot": [{
            "record_type": "evidence", "id": "evidence-snapshot-match",
            "status": "accepted", "epistemic_status": "reported",
            "evidence_kind": "caregiver_report", "source_type": "caregiver",
            "reported_by_caregiver_id": "caregiver-1", "uploaded_by_caregiver_id": None,
            "occurred_at": None, "precision": "unknown", "ingested_at": None,
            "source_text_sha256": hashlib.sha256(source_text.encode()).hexdigest(),
        }]},
    )
    event = SimpleNamespace(
        assessment_id="assessment-evidence-snapshot-match", person_id="person-1",
        source_type="care_event", source_id="event-evidence-snapshot-match",
        evidence_role="contributing_event", source_status="recorded",
        occurred_at=None, recorded_at=None, temporal_precision="unknown",
    )
    evidence = SimpleNamespace(
        assessment_id="assessment-evidence-snapshot-match", person_id="person-1",
        source_type="evidence", source_id="evidence-snapshot-match",
        evidence_role="supporting_evidence", source_status="accepted",
        occurred_at=None, recorded_at=None, temporal_precision="unknown",
    )
    context = {"sources": {
        "events": {"items": [{
            "id": "event-evidence-snapshot-match", "status": "recorded",
        }]},
        "evidence": {"items": [{
            "id": "evidence-snapshot-match", "evidence_status": "accepted",
            "epistemic_status": "reported", "evidence_kind": "caregiver_report",
            "source_type": "caregiver", "reported_by_caregiver_id": "caregiver-1",
            "uploaded_by_caregiver_id": None, "occurred_at": None,
            "occurred_at_precision": None, "ingested_at": None,
            "source_text": source_text,
            "source_text_sha256": hashlib.sha256(source_text.encode()).hexdigest(),
        }]},
    }}
    result = load_relevant_significance_assessments(
        _SignificanceDB(assessment, [event, evidence]),
        "person-1", context, "What has changed recently?",
    )
    assert len(result) == 1


def test_phase4_lcr_query_terms_treat_intent_words_as_broad_retrieval():
    from app.services.lcr_context import _expanded_search_terms, _query_search_terms

    assert _query_search_terms("What has changed recently?") == []
    assert _query_search_terms("How often does this keep happening?") == []
    assert _query_search_terms("What remains unclear?") == []
    assert _query_search_terms("What should I ask the doctor?") == []
    assert _query_search_terms("What should we check with the family?") == []
    assert _query_search_terms("What has changed in sleep recently?") == ["sleep"]
    expanded = _expanded_search_terms(_query_search_terms("What does she want about meals?"))
    assert "preference" in expanded
    assert "wish" in expanded
    assert "meals" in expanded


def test_phase4_significance_lineage_respects_noncurrent_information_status():
    from app.services.companion_phase4 import _retrieved_source_statuses

    context = {"sources": {
        "events": {"items": [{
            "id": "event-correction-pending",
            "status": "recorded",
            "information_status": "event_correction_pending",
        }]},
        "evidence": {"items": [{
            "id": "evidence-superseded",
            "evidence_status": "accepted",
            "information_status": "superseded",
        }]},
        "assertions": {"items": [{
            "id": "assertion-withdrawn",
            "assertion_status": "accepted",
            "information_status": "withdrawn",
        }]},
    }}
    statuses = _retrieved_source_statuses(context)
    assert statuses[("care_event", "event-correction-pending")] == "event_correction_pending"
    assert statuses[("evidence", "evidence-superseded")] == "superseded"
    assert statuses[("care_assertion", "assertion-withdrawn")] == "withdrawn"


def test_person_voice_excludes_superseded_information_status_even_if_assertion_status_is_accepted():
    context = {"sources": {"assertions": {"items": [{
        "id": "voice-superseded",
        "field": "personal_preference",
        "asserted_value": "Prefers quiet meals",
        "source_speaker": "person",
        "assertion_status": "accepted",
        "information_status": "superseded",
    }]}}}
    assert extract_explicit_person_voice_records(context) == []


def test_document_review_dependency_is_rejected_when_a_later_candidate_decision_exists():
    assessment = SimpleNamespace(
        id="assessment-document-review", created_at=datetime(2026, 12, 1, tzinfo=timezone.utc),
        subject_type="care_change", subject_id="change-document", target_type="change",
        target_id="change-document", verdict="meaningful_candidate", evidence_status="supported",
        explanation="Document review dependency", dimensions=[], algorithm_version="v1",
        version=1, reassessment_reason="document_review",
        source_snapshot={}, is_active=True, superseded_by_assessment_id=None,
    )
    link = SimpleNamespace(
        assessment_id=assessment.id, person_id="person-review",
        source_type="document_review_event", source_id="review-event-old",
        evidence_role="document_review_decision", source_status="accept",
        occurred_at=None, recorded_at=None, temporal_precision="unknown",
    )
    old = SimpleNamespace(
        id="review-event-old", person_id="person-review", analysis_id="analysis-1",
        candidate_index=0, decision_version=1, decision="accept",
    )
    latest = SimpleNamespace(
        id="review-event-new", person_id="person-review", analysis_id="analysis-1",
        candidate_index=0, decision_version=2, decision="reject",
    )
    context = {"sources": {"document_review_events": {"items": [
        {"id": old.id, "decision": old.decision},
    ]}}}
    db = _SignificanceDB(assessment, link, document_reviews=[old, latest])

    result = load_relevant_significance_assessments(
        db, "person-review", context, "What has changed recently?",
    )
    assert result == []


def test_document_review_dependency_can_use_latest_candidate_decision():
    assessment = SimpleNamespace(
        id="assessment-document-review-latest", created_at=datetime(2026, 12, 1, tzinfo=timezone.utc),
        subject_type="care_change", subject_id="change-document", target_type="change",
        target_id="change-document", verdict="meaningful_candidate", evidence_status="supported",
        explanation="Document review dependency", dimensions=[], algorithm_version="v1",
        version=1, reassessment_reason="document_review",
        source_snapshot={}, is_active=True, superseded_by_assessment_id=None,
    )
    link = SimpleNamespace(
        assessment_id=assessment.id, person_id="person-review",
        source_type="document_review_event", source_id="review-event-current",
        evidence_role="document_review_decision", source_status="accept",
        occurred_at=None, recorded_at=None, temporal_precision="unknown",
    )
    current = SimpleNamespace(
        id="review-event-current", person_id="person-review", analysis_id="analysis-2",
        candidate_index=1, decision_version=3, decision="accept",
    )
    context = {"sources": {"document_review_events": {"items": [
        {"id": current.id, "decision": current.decision},
    ]}}}
    db = _SignificanceDB(assessment, link, document_reviews=[current])

    result = load_relevant_significance_assessments(
        db, "person-review", context, "What has changed recently?",
    )
    assert len(result) == 1
    lineage = result[0]["record"]["evidence_lineage"][0]
    assert lineage["lineage_validation"] == "person_scoped_latest_document_candidate_review_event"
    assert lineage["current_source_status"] == "latest_append_only_review_decision:accept"



def test_structured_person_voice_direct_expression_reaches_companion_with_caregiver_provenance():
    context = {
        "sources": {
            "assertions": {
                "items": [
                    {
                        "id": "person-voice-direct",
                        "field": "persons_voice.personal_preferences",
                        "subject_type": "person",
                        "assertion_kind": "current_state",
                        "asserted_value": "I prefer breakfast after getting dressed.",
                        "source_label": "Person's Voice",
                        "source_context": {
                            "kind": "persons_voice",
                            "category": "personal_preferences",
                            "source_kind": "direct_expression",
                            "contributor_label": "Daughter",
                            "communication_method": "supported_communication",
                            "support_used": "Picture choices and extra time.",
                        },
                        "created_by_caregiver_id": "caregiver-1",
                        "assertion_status": "reported",
                        "epistemic_state": "reported",
                        "recorded_at": "2026-12-05T10:00:00+00:00",
                    },
                    {
                        "id": "person-voice-observation",
                        "field": "persons_voice.comfort_distress",
                        "asserted_value": "Seems calmer with music.",
                        "source_label": "Person's Voice",
                        "source_context": {
                            "kind": "persons_voice",
                            "category": "comfort_distress",
                            "source_kind": "caregiver_observation",
                        },
                        "source_speaker": "person",
                        "assertion_status": "reported",
                    },
                    {
                        "id": "person-voice-interpretation",
                        "field": "persons_voice.expressed_wishes",
                        "asserted_value": "May want to stay at home.",
                        "source_label": "Person's Voice",
                        "source_context": {
                            "kind": "persons_voice",
                            "category": "expressed_wishes",
                            "source_kind": "caregiver_interpretation",
                        },
                        "source_speaker": "person",
                        "assertion_status": "reported",
                        "epistemic_state": "uncertain",
                    },
                    {
                        "id": "person-voice-conflicting-speaker",
                        "field": "persons_voice.expressed_wishes",
                        "asserted_value": "I want to stay at home.",
                        "source_label": "Person's Voice",
                        "source_speaker": "daughter",
                        "source_context": {
                            "kind": "persons_voice",
                            "category": "expressed_wishes",
                            "source_kind": "direct_expression",
                        },
                        "assertion_status": "reported",
                        "epistemic_state": "reported",
                    },
                ]
            }
        }
    }

    result = extract_explicit_person_voice_records(context)
    assert [item["source_id"] for item in result] == ["person-voice-direct"]
    record = result[0]["record"]
    assert record["person_voice_attribution"] == "explicit_person_speaker_field:source_context.source_kind"
    assert record["person_voice_status"] == "caregiver_recorded_person_expression"
    assert record["person_voice_expression_form"] == "recorded_wording_not_verified_verbatim"
    assert record["person_voice_category"] == "personal_preferences"
    assert record["person_voice_contributor_label"] == "Daughter"
    assert record["person_voice_communication_method"] == "supported_communication"
    assert record["person_voice_support_used"] == "Picture choices and extra time."
    assert record["preference_currentness"] == "currentness_not_established"


def test_person_voice_topic_filter_includes_identity_routines_priorities_and_decision_participation():
    categories = [
        ("identity_individuality", "Gardening and old jazz records have always mattered to this person."),
        ("daily_routines", "I prefer a quiet pause before morning activities."),
        ("personal_priorities", "Spending time with family matters most to me."),
        ("decision_participation", "I want to choose which activities I take part in."),
    ]
    items = []
    for index, (category, value) in enumerate(categories):
        items.append({
            "id": f"person-voice-category-{index}",
            "field": f"persons_voice.{category}",
            "asserted_value": value,
            "source_label": "Person's Voice",
            "source_context": {
                "kind": "persons_voice",
                "category": category,
                "source_kind": "direct_expression",
            },
            "created_by_caregiver_id": "caregiver-1",
            "assertion_status": "reported",
            "dependency_currentness": "current",
            "epistemic_state": "reported",
        })
    result = extract_explicit_person_voice_records({"sources": {"assertions": {"items": items}}})
    assert [item["source_id"] for item in result] == [
        "person-voice-category-0",
        "person-voice-category-1",
        "person-voice-category-2",
        "person-voice-category-3",
    ]



def test_database_identity_scan_finds_older_identity_beyond_newest_general_person_voice_slice():
    from app.services.companion_phase4 import _augment_person_voice_context_from_database

    rows = [
        SimpleNamespace(
            id="new-pref-1", person_id="person-1", subject_type="person", subject_id="person-1",
            field="persons_voice.personal_preferences", assertion_kind="current_state",
            asserted_value="Prefers tea.", source_label="Person's Voice", source_text="Prefers tea.",
            source_context={"kind": "persons_voice", "category": "personal_preferences", "source_kind": "direct_expression"},
            event_time_text=None, observed_at=None, recorded_at=datetime(2026, 12, 6, tzinfo=timezone.utc),
            assertion_status="reported", epistemic_state="reported", created_by_caregiver_id="caregiver-1",
            updated_by_caregiver_id=None, evidence_ids=[], source_proposal_id=None,
            source_conversation_id=None, source_message_id=None,
        ),
        SimpleNamespace(
            id="old-identity", person_id="person-1", subject_type="person", subject_id="person-1",
            field="persons_voice.identity_individuality", assertion_kind="current_state",
            asserted_value="Gardening and jazz music have been lifelong interests.",
            source_label="Daughter's account",
            source_text="Her daughter reports that gardening and jazz music have mattered to her for decades.",
            source_context={"kind": "persons_voice", "category": "identity_individuality", "source_kind": "third_party_report", "contributor_label": "Daughter"},
            event_time_text=None, observed_at=None, recorded_at=datetime(2024, 1, 1, tzinfo=timezone.utc),
            assertion_status="reported", epistemic_state="reported", created_by_caregiver_id="caregiver-1",
            updated_by_caregiver_id=None, evidence_ids=[], source_proposal_id=None,
            source_conversation_id=None, source_message_id=None,
        ),
    ]

    class Query:
        def __init__(self):
            self.selected = rows
            self.limit_value = None
        def filter(self, *criteria):
            for criterion in criteria:
                if getattr(getattr(criterion, "left", None), "name", None) == "field":
                    value = getattr(getattr(criterion, "right", None), "value", None)
                    if value == "persons_voice.identity_individuality":
                        self.selected = [row for row in rows if row.field == value]
            return self
        def order_by(self, *args):
            self.selected = sorted(self.selected, key=lambda row: row.recorded_at, reverse=True)
            return self
        def limit(self, value):
            self.limit_value = value
            return self
        def all(self):
            return self.selected[:self.limit_value]

    class FakeDB:
        def query(self, model):
            return Query()
        def rollback(self):
            raise AssertionError("Identity retrieval unexpectedly rolled back the read session")

    result = _augment_person_voice_context_from_database(FakeDB(), "person-1", None, limit=1)
    items = result["sources"]["assertions"]["items"]
    assert [item["id"] for item in items] == ["new-pref-1", "old-identity"]
    scan = result["sources"]["assertions"]["person_voice_database_scan"]
    assert scan["identity_scan_returned_count"] == 1
    assert scan["identity_scan_has_more"] is False


def test_caregiver_reported_identity_context_is_retrieved_without_becoming_persons_own_words():
    from app.services.companion_phase4 import extract_person_identity_context_records

    item = {
        "id": "identity-reported-by-daughter",
        "field": "persons_voice.identity_individuality",
        "asserted_value": "Gardening and old jazz records have been important interests.",
        "source_text": "Her daughter reports that she has always enjoyed gardening and old jazz records.",
        "source_label": "Daughter's account",
        "assertion_status": "reported",
        "dependency_currentness": "current",
        "epistemic_state": "reported",
        "recorded_at": "2026-12-01T10:00:00+00:00",
        "source_context": {
            "kind": "persons_voice",
            "category": "identity_individuality",
            "source_kind": "third_party_report",
            "contributor_label": "Daughter",
        },
    }
    speculative = {
        **item,
        "id": "identity-caregiver-interpretation",
        "asserted_value": "May prefer staying at home.",
        "source_context": {
            "kind": "persons_voice",
            "category": "identity_individuality",
            "source_kind": "caregiver_interpretation",
            "contributor_label": "Daughter",
        },
    }
    withdrawn = {
        **item,
        "id": "identity-withdrawn",
        "assertion_status": "withdrawn",
    }
    inferred = {
        **item,
        "id": "identity-inferred",
        "epistemic_state": "inferred",
        "source_context": {
            "kind": "persons_voice",
            "category": "identity_individuality",
            "source_kind": "ai_interpretation",
            "contributor_label": "SolenOS AI",
        },
    }
    historical_person_statement = {
        **item,
        "id": "identity-historical-person-statement",
        "asserted_value": "I always enjoyed tending the garden.",
        "event_time_text": "A conversation in 2019",
        "source_context": {
            "kind": "persons_voice",
            "category": "identity_individuality",
            "source_kind": "historical_person_statement",
            "contributor_label": "Daughter recalling a prior conversation",
        },
    }
    context = {"sources": {"assertions": {"items": [item, historical_person_statement, speculative, withdrawn, inferred]}}}
    identity_records = extract_person_identity_context_records(context)
    explicit_voice = extract_explicit_person_voice_records(context)

    assert len(identity_records) == 2
    record = identity_records[0]["record"]
    assert record["identity_detail"] == item["asserted_value"]
    assert record["source_kind"] == "third_party_report"
    assert record["contributor_label"] == "Daughter"
    assert record["currentness"] == "not_established"
    assert "not the person's own words" in record["attribution_limit"]
    historical_record = identity_records[1]["record"]
    assert historical_record["source_kind"] == "historical_person_statement"
    assert historical_record["event_time_text"] == "A conversation in 2019"
    assert historical_record["currentness"] == "not_established"
    assert "not automatically a current wish" in historical_record["attribution_limit"]
    assert explicit_voice == []


def test_historical_person_voice_retrieval_preserves_all_domains_without_currentness_inference():
    from app.services.companion_phase4 import extract_historical_person_voice_context_records

    historical_preference = {
        "id": "historical-preference-1",
        "field": "persons_voice.personal_preferences",
        "asserted_value": "I used to prefer quiet breakfasts before getting dressed.",
        "source_text": "The person said this in a conversation in 2021.",
        "event_time_text": "A conversation in 2021",
        "assertion_status": "reported",
        "dependency_currentness": "current",
        "epistemic_state": "reported",
        "recorded_at": "2026-12-01T10:00:00+00:00",
        "source_context": {
            "kind": "persons_voice",
            "category": "personal_preferences",
            "source_kind": "historical_person_statement",
            "contributor_label": "Daughter",
            "communication_method": "spoken",
        },
    }
    ai_interpretation = {
        **historical_preference,
        "id": "ai-preference-inference",
        "epistemic_state": "inferred",
        "source_context": {
            "kind": "persons_voice",
            "category": "personal_preferences",
            "source_kind": "ai_interpretation",
        },
    }
    missing_time = {
        **historical_preference,
        "id": "historical-without-time",
        "event_time_text": None,
    }
    context = {"sources": {"assertions": {"items": [
        historical_preference, ai_interpretation, missing_time,
    ]}}}
    records = extract_historical_person_voice_context_records(context)
    assert len(records) == 1
    record = records[0]["record"]
    assert record["category"] == "personal_preferences"
    assert record["historical_statement"] == historical_preference["asserted_value"]
    assert record["event_time_text"] == "A conversation in 2021"
    assert record["currentness"] == "not_established"
    assert "not automatically a current wish" in record["interpretation_limit"]


def test_person_voice_retrieval_keeps_older_identity_when_newer_preferences_fill_the_limit():
    items = []
    for index in range(9):
        items.append({
            "id": f"new-preference-{index}",
            "field": "persons_voice.personal_preferences",
            "asserted_value": f"I prefer option {index}.",
            "recorded_at": f"2026-12-{6-index:02d}T10:00:00+00:00",
            "source_context": {
                "kind": "persons_voice",
                "category": "personal_preferences",
                "source_kind": "direct_expression",
            },
            "assertion_status": "reported",
            "epistemic_state": "reported",
        })
    items.append({
        "id": "older-identity",
        "field": "persons_voice.identity_individuality",
        "asserted_value": "Gardening and old jazz records have always mattered to this person.",
        "recorded_at": "2024-01-01T10:00:00+00:00",
        "source_context": {
            "kind": "persons_voice",
            "category": "identity_individuality",
            "source_kind": "direct_expression",
        },
        "assertion_status": "reported",
        "epistemic_state": "reported",
    })
    result = extract_explicit_person_voice_records(
        {"sources": {"assertions": {"items": items}}},
        limit=8,
    )
    result_ids = [item["source_id"] for item in result]
    assert len(result) == 8
    assert "older-identity" in result_ids
    assert "new-preference-8" not in result_ids


def test_companion_phase4_context_includes_caregiver_recorded_person_expression_and_communication_support():
    shared_context = {
        "sources": {
            "assertions": {
                "status": "available",
                "items": [{
                    "id": "person-voice-context-record",
                    "field": "persons_voice.communication",
                    "asserted_value": "I need more time to answer questions.",
                    "source_label": "Person's Voice",
                    "source_context": {
                        "kind": "persons_voice",
                        "category": "communication",
                        "source_kind": "direct_expression",
                        "contributor_label": "Daughter",
                        "communication_method": "supported_communication",
                        "support_used": "One question at a time and extra response time.",
                        "correction_reason": "Private correction note should not be copied into Companion context.",
                        "unrelated_private_field": "private-context-leak-sentinel",
                    },
                    "created_by_caregiver_id": "caregiver-1",
                    "assertion_status": "reported",
                    "epistemic_state": "reported",
                    "recorded_at": "2026-12-05T10:00:00+00:00",
                }],
                "has_more": False,
                "candidate_scan_complete": True,
                "returned_history_complete": True,
                "candidate_count": 1,
                "limit": 100,
            }
        }
    }
    db = _SignificanceDB([], [])

    lines = build_companion_phase4_context_lines(
        db=db,
        person_id="person-1",
        shared_lcr_context=shared_context,
        question="What does the person prefer about communication?",
    )
    joined = "\n".join(lines)
    assert "caregiver_recorded_person_expression" in joined
    assert "supported_communication" in joined
    assert "One question at a time and extra response time." in joined
    assert "currentness_not_established" in joined
    assert "Caregiver-recorded report of the person's expression" in joined
    assert "not direct capture" in joined
    assert "not verified verbatim" in joined
    assert "private-context-leak-sentinel" not in joined
    assert "Private correction note should not be copied" not in joined
    assert "correction_reason" not in joined



def test_companion_person_voice_database_scan_finds_older_records_outside_general_lcr_slice():
    from types import SimpleNamespace

    older_expression = SimpleNamespace(
        id="older-person-voice",
        person_id="person-1",
        subject_type="person",
        subject_id="person-1",
        field="persons_voice.personal_preferences",
        assertion_kind="current_state",
        asserted_value="I prefer to take a quiet pause before morning activities.",
        source_label="Person's Voice",
        source_text="I prefer to take a quiet pause before morning activities.",
        source_context={
            "kind": "persons_voice",
            "category": "daily_routines",
            "source_kind": "direct_expression",
            "contributor_label": "Son",
            "communication_method": "spoken",
            "support_used": None,
        },
        event_time_text="2026-05-01",
        observed_at=None,
        recorded_at=datetime(2026, 5, 1, tzinfo=timezone.utc),
        assertion_status="reported",
        epistemic_state="reported",
        created_by_caregiver_id="caregiver-1",
        updated_by_caregiver_id=None,
        evidence_ids=[],
        source_proposal_id=None,
        source_conversation_id=None,
        source_message_id=None,
    )
    shared_context = {
        "sources": {
            "assertions": {
                "status": "available",
                "items": [
                    {"id": f"recent-generic-{index}", "field": "caregiver_report.note", "asserted_value": "Recent generic report"}
                    for index in range(100)
                ],
                "has_more": True,
                "candidate_scan_complete": False,
                "returned_history_complete": False,
                "candidate_count": 101,
                "limit": 100,
            }
        }
    }
    db = _SignificanceDB([], [], person_voice_rows=[older_expression])

    lines = build_companion_phase4_context_lines(
        db=db,
        person_id="person-1",
        shared_lcr_context=shared_context,
        question="What does the person prefer about daily routines?",
    )
    joined = "\n".join(lines)
    assert "older-person-voice" in joined
    assert "quiet pause before morning activities" in joined
    assert "person_voice_database_scan" in joined
    assert "potentially_incomplete" in joined



def test_companion_context_preserves_caregiver_correction_without_rewriting_assessment():
    assessment = SimpleNamespace(
        id="assessment-reviewed", created_at=datetime(2026, 12, 1, tzinfo=timezone.utc),
        subject_type="care_change", subject_id="change-reviewed", target_type="change",
        target_id="change-reviewed", verdict="significant", evidence_status="supported",
        explanation="Generated interpretation based on the recorded change.", dimensions=[],
        algorithm_version="v1", version=1, reassessment_reason="source_review",
        source_snapshot={},
    )
    link = SimpleNamespace(
        assessment_id="assessment-reviewed", person_id="person-1",
        source_type="assertion", source_id="assertion-reviewed",
        evidence_role="supporting", source_status="accepted",
        occurred_at=None, recorded_at=None, temporal_precision="unknown",
    )
    review = SimpleNamespace(
        id="review-1", assessment_id="assessment-reviewed", person_id="person-1",
        actor_caregiver_id="caregiver-1", action="correct",
        reason="The comparison period omitted a documented routine change.",
        corrected_interpretation="The available records do not establish that the change is persistent.",
        evidence_ids=["assertion-reviewed", "foreign-source-id"],
        created_at=datetime(2026, 12, 2, tzinfo=timezone.utc),
    )
    context = {"sources": {"assertions": {"items": [{
        "id": "assertion-reviewed", "record_status": "accepted",
    }]}}}
    result = load_relevant_significance_assessments(
        _SignificanceDB(assessment, link, significance_review_events=[review]),
        "person-1", context, "What has changed recently?",
    )
    assert len(result) == 1
    record = result[0]["record"]
    assert record["explanation"] == "Generated interpretation based on the recorded change."
    assert record["caregiver_review"]["status"] == "correct"
    assert record["caregiver_review"]["corrected_interpretation"] == review.corrected_interpretation
    assert record["caregiver_review"]["evidence_ids"] == ["assertion-reviewed"]


def test_companion_context_does_not_choose_between_tied_latest_caregiver_reviews():
    assessment = SimpleNamespace(
        id="assessment-tied-reviews", created_at=datetime(2026, 12, 1, tzinfo=timezone.utc),
        subject_type="care_change", subject_id="change-tied", target_type="change",
        target_id="change-tied", verdict="significant", evidence_status="supported",
        explanation="Generated interpretation.", dimensions=[],
        algorithm_version="v1", version=1, reassessment_reason="source_review",
        source_snapshot={},
    )
    link = SimpleNamespace(
        assessment_id="assessment-tied-reviews", person_id="person-1",
        source_type="assertion", source_id="assertion-tied",
        evidence_role="supporting", source_status="accepted",
        occurred_at=None, recorded_at=None, temporal_precision="unknown",
    )
    tied_at = datetime(2026, 12, 2, tzinfo=timezone.utc)
    reviews = [
        SimpleNamespace(
            id=f"review-{action}", assessment_id="assessment-tied-reviews",
            person_id="person-1", actor_caregiver_id=f"caregiver-{action}",
            action=action, reason=f"Caregiver {action} review decision.",
            corrected_interpretation=None, evidence_ids=[],
            created_at=tied_at,
        )
        for action in ("acknowledge", "dispute")
    ]
    context = {"sources": {"assertions": {"items": [{
        "id": "assertion-tied", "record_status": "accepted",
    }]}}}
    result = load_relevant_significance_assessments(
        _SignificanceDB(assessment, link, significance_review_events=reviews),
        "person-1", context, "What has changed recently?",
    )
    assert len(result) == 1
    review_context = result[0]["record"]["caregiver_review"]
    assert review_context["status"] == "conflicting_review_history"
    assert "does not choose between them" in review_context["interpretation"]



def test_companion_person_voice_decision_context_preserves_participation_without_inventing_assent():
    shared_context = {
        "sources": {
            "assertions": {
                "status": "available",
                "items": [{
                    "id": "person-voice-decision-context",
                    "field": "persons_voice.decision_participation",
                    "asserted_value": "Decision considered: whether to change the morning routine.",
                    "source_label": "Person's Voice — decision participation",
                    "source_context": {
                        "kind": "persons_voice",
                        "category": "decision_participation",
                        "record_kind": "care_decision_participation",
                        "source_kind": "direct_expression",
                        "contributor_label": "Family caregiver",
                        "communication_method": "supported_communication",
                        "support_used": "Picture choices and extra time.",
                        "decision_under_consideration": "Whether to change the morning routine",
                        "decision_context": "The person was offered two options.",
                        "participation": "shared_preference",
                        "person_expression": "I prefer the current routine.",
                        "support_provided": "Picture choices and extra time.",
                        "outcome": "deferred",
                        "relationship_to_wishes": "not_assessed",
                        "rationale": "The family agreed to revisit the question.",
                        "unresolved_questions": "Whether the preference is consistent across the week.",
                        "assent_inferred": False,
                        "decision_record_version": "person-voice-decision.v1",
                        "private_field": "must-not-enter-context",
                    },
                    "created_by_caregiver_id": "caregiver-1",
                    "assertion_status": "reported",
                    "epistemic_state": "reported",
                    "recorded_at": "2026-12-06T10:00:00+00:00",
                }],
                "has_more": False,
                "candidate_scan_complete": True,
                "returned_history_complete": True,
                "candidate_count": 1,
                "limit": 100,
            }
        }
    }
    lines = build_companion_phase4_context_lines(
        db=_SignificanceDB([], []),
        person_id="person-1",
        shared_lcr_context=shared_context,
        question="How was the person involved in this care decision?",
    )
    joined = "\n".join(lines)
    assert "care_decision_participation" in joined
    assert "Whether to change the morning routine" in joined
    assert "shared_preference" in joined
    assert "I prefer the current routine." in joined
    assert "deferred" in joined
    assert "not_assessed" in joined
    assert '"assent_inferred":false' in joined
    assert "must-not-enter-context" not in joined


def test_companion_person_voice_context_rejects_stale_incomplete_and_unreviewed_semantic_claims():
    from app.services.companion_phase4 import extract_person_identity_context_records

    base = {
        "field": "persons_voice.identity_individuality",
        "asserted_value": "Enjoys gardening.",
        "source_text": "A caregiver reports an interest in gardening.",
        "source_label": "Daughter",
        "assertion_status": "accepted",
        "epistemic_state": "reported",
        "dependency_currentness": "current",
        "source_context": {
            "kind": "persons_voice",
            "category": "identity_individuality",
            "source_kind": "third_party_report",
        },
    }
    context = {"sources": {"assertions": {"items": [
        {**base, "id": "voice-current"},
        {**base, "id": "voice-stale", "information_status": "evidence_freshness_stale"},
        {**base, "id": "voice-incomplete", "dependency_currentness": "unknown"},
        {**base, "id": "voice-semantic-pending", "semantic_relationship_review_required": True},
        {**base, "id": "voice-uncertain", "information_status": "uncertain"},
    ]}}}
    result = extract_person_identity_context_records(context)
    assert [item["source_id"] for item in result] == ["voice-current"]



def test_person_understanding_context_rejects_mismatched_recipient_scope():
    from app.services.companion_phase4 import build_person_understanding_context_line

    projection = {
        "person_id": "person-b",
        "status": "partial",
        "dimensions": {},
        "wellbeing_intelligence": {},
        "functional_ability_intelligence": {},
    }
    assert build_person_understanding_context_line(
        person_id="person-a",
        shared_lcr_context={
            "retrieval_contract": {"person_scope": "person-a"},
            "person_understanding": projection,
        },
    ) is None
    assert build_person_understanding_context_line(
        person_id="person-b",
        shared_lcr_context={
            "retrieval_contract": {"person_scope": "person-a"},
            "person_understanding": projection,
        },
    ) is None




def test_person_understanding_companion_context_carries_trajectory_provenance():
    import json
    from app.services.companion_phase4 import build_person_understanding_context_line

    projection = {
        "person_id": "person-1",
        "status": "partial",
        "engine_version": "person-understanding.v15-trajectory-status-order",
        "dimensions": {},
        "wellbeing_intelligence": {},
        "functional_ability_intelligence": {},
        "relationships": {"causation_established": False},
        "quality": {
            "retrieval_complete": False,
            "trajectory_projection": {
                "status": "partial",
                "authenticated_subject_scope_applied": True,
                "out_of_scope_candidates_excluded": 1,
                "history_scan_complete": True,
                "source_projection_complete": True,
                "trajectory_section_complete": False,
                "candidate_projection_truncated": False,
                "supporting_record_projection_truncated": False,
                "direction_sequence_truncated": False,
                "source_truth_independently_verified": False,
                "clinical_accuracy_validated": False,
                "causation_assessed": False,
            },
        },
        "dependency_manifest": {"status": "partial"},
        "longitudinal_trajectory_understanding": {
            "status": "partial",
            "history_complete": False,
            "candidate_count": 1,
            "returned_candidate_count": 1,
            "truncated": False,
            "candidates": [{
                "status": "multi_domain_change_window_candidate",
                "direction": "mixed_or_uncertain",
                "direction_basis": "explicit_direction_changed_over_time",
                "direction_sequence": [
                    {"event_day": "2026-12-01", "reported_directions": ["improvement"]},
                    {"event_day": "2026-12-21", "reported_directions": ["worsening"]},
                ],
                "direction_sequence_count": 2,
                "direction_sequence_truncated": False,
                "start_event_day": "2026-12-01",
                "end_event_day": "2026-12-21",
                "event_day_span": 20,
                "maximum_adjacent_gap_days": 14,
                "maximum_window_span_days": 90,
                "distinct_attributes": ["appetite", "mobility", "sleep"],
                "supporting_record_ids": ["sleep-1", "appetite-2", "mobility-3"],
                "supporting_records": [{
                    "record_id": "sleep-1",
                    "source_type": "events",
                    "attribute": "sleep",
                    "content": "Sleeping much more than usual.",
                    "event_day": "2026-12-01",
                    "epistemic_status": "reported",
                    "reporter_attributed": True,
                }],
                "relationship_established": False,
                "causation_established": False,
            }],
            "interpretation_limit": "Temporal grouping does not establish cause.",
        },
    }
    line = build_person_understanding_context_line(
        person_id="person-1",
        shared_lcr_context={
            "retrieval_contract": {"person_scope": "person-1"},
            "person_understanding": projection,
        },
    )
    payload = json.loads(line[line.index("{"):])
    record = payload["record"]
    trajectory = record["longitudinal_trajectory_understanding"]
    assert trajectory["status"] == "partial"
    assert trajectory["candidates"][0]["direction"] == "mixed_or_uncertain"
    assert trajectory["candidates"][0]["direction_sequence"] == [
        {"event_day": "2026-12-01", "reported_directions": ["improvement"]},
        {"event_day": "2026-12-21", "reported_directions": ["worsening"]},
    ]
    assert trajectory["candidates"][0]["direction_sequence_count"] == 2
    assert trajectory["candidates"][0]["direction_sequence_truncated"] is False
    assert trajectory["candidates"][0]["relationship_established"] is False
    trajectory_quality = record["quality"]["trajectory_projection"]
    assert trajectory_quality["status"] == "partial"
    assert trajectory_quality["authenticated_subject_scope_applied"] is True
    assert trajectory_quality["out_of_scope_candidates_excluded"] == 1
    assert trajectory_quality["clinical_accuracy_validated"] is False
    assert trajectory_quality["causation_assessed"] is False
    assert {"sleep-1", "appetite-2", "mobility-3"}.issubset(
        set(record["supporting_source_ids"])
    )
    from app.services.companion_phase4 import build_companion_phase4_context_manifest
    manifest = build_companion_phase4_context_manifest(
        "Mum has been sleeping more and eating less.", [line],
    )
    assert manifest["person_understanding"]["projection_status"] == "partial"
    assert {"sleep-1", "appetite-2", "mobility-3"}.issubset(
        set(manifest["person_understanding"]["supporting_source_ids"])
    )


def test_longitudinal_conflicts_preserve_distinct_reporters_without_account_ids():
    import json
    from app.services.companion_phase4 import build_longitudinal_care_context_line

    line = build_longitudinal_care_context_line(
        person_id="person-1",
        shared_lcr_context={
            "retrieval_contract": {"person_scope": "person-1"},
            "historical_understanding": {
                "retrieval_status": "available",
                "coverage": {"history_complete": True},
                "conflicts": [{
                    "source_type": "same_day_caregiver_report_disagreement",
                    "attribute": "appetite",
                    "event_date": "2026-12-02",
                    "status": "unresolved_report_disagreement",
                    "reports": [
                        {
                            "value": "ate half the meal",
                            "reported_by": "caregiver-account-one",
                            "event_time_precision": "exact",
                        },
                        {
                            "value": "ate none of the meal",
                            "reported_by": "caregiver-account-two",
                            "event_time_precision": "exact",
                        },
                    ],
                }],
            },
        },
    )
    payload = json.loads(line[line.index("{"):])
    reports = payload["record"]["recorded_conflicts"][0]["reports"]
    assert [item["reporter_label"] for item in reports] == [
        "Caregiver 1", "Caregiver 2",
    ]
    assert "caregiver-account-one" not in line
    assert "caregiver-account-two" not in line





def test_semantic_relationship_context_connects_reports_without_promoting_them_to_facts():
    import json
    from app.services.companion_phase4 import (
        build_companion_phase4_context_manifest,
        build_semantic_relationship_context_line,
    )

    shared = {
        "retrieval_contract": {"person_scope": "person-1"},
        "semantic_relationship_evaluation": {
            "status": "candidate_evaluation_complete",
            "candidate_count": 2,
            "truncated": False,
            "candidates": [{
                "candidate_id": "candidate-hash",
                "left_assertion_id": "assertion-left",
                "right_assertion_id": "assertion-right",
                "candidate_relation": "possible_contradiction",
                "temporal_status": "overlapping_observation_windows",
                "reporter_relation": "different_reporters",
                "context_status": "context_differs",
                "uncertainty_present": True,
                "negation_mismatch": True,
                "matched_concepts": ["eating", "meal"],
                "requires_human_review": True,
                "does_not_establish_truth_or_causation": True,
            }, {
                "candidate_id": "candidate-blocked",
                "left_assertion_id": "assertion-left",
                "right_assertion_id": "assertion-blocked",
                "candidate_relation": "possible_related_reports",
                "temporal_status": "within_observation_window",
                "reporter_relation": "different_reporters",
                "context_status": "context_agrees_on_shared_fields",
            }],
        },
        "sources": {
            "assertions": {
                "items": [
                    {
                        "id": "assertion-left",
                        "person_id": "person-1",
                        "field": "appetite",
                        "asserted_value": "ate half the meal",
                        "source_text": "Mum ate half the meal.",
                        "source_label": "Companion",
                        "observed_at": "2026-12-01T12:00:00+00:00",
                        "recorded_at": "2026-12-02T09:00:00+00:00",
                        "epistemic_state": "reported",
                        "assertion_status": "accepted",
                        "created_by_caregiver_id": "caregiver-account-one",
                    },
                    {
                        "id": "assertion-blocked",
                        "person_id": "person-1",
                        "field": "appetite",
                        "asserted_value": "ate most of the meal",
                        "source_text": "Mum ate most of the meal.",
                        "source_label": "Daily Care",
                        "observed_at": "2026-12-01T13:00:00+00:00",
                        "recorded_at": "2026-12-02T11:00:00+00:00",
                        "epistemic_state": "reported",
                        "assertion_status": "accepted",
                        "dependency_currentness": "blocked",
                        "created_by_caregiver_id": "caregiver-account-three",
                    },
                    {
                        "id": "assertion-right",
                        "person_id": "person-1",
                        "field": "appetite",
                        "asserted_value": "ate none of the meal",
                        "source_text": "Mum did not eat any of the meal.",
                        "source_label": "Daily Care",
                        "observed_at": "2026-12-01T12:00:00+00:00",
                        "recorded_at": "2026-12-02T10:00:00+00:00",
                        "epistemic_state": "reported",
                        "assertion_status": "accepted",
                        "created_by_caregiver_id": "caregiver-account-two",
                    },
                ],
            },
        },
    }
    line = build_semantic_relationship_context_line(
        person_id="person-1",
        shared_lcr_context=shared,
    )
    assert build_semantic_relationship_context_line(
        person_id="person-2",
        shared_lcr_context=shared,
    ) is None
    assert line is not None
    payload = json.loads(line[line.index("{"):])
    candidate = payload["record"]["review_candidates"][0]
    assert candidate["candidate_relation"] == "These two reports may disagree."
    assert (
        candidate["reporter_comparison"]
        == "The reports have different reporter or source attribution."
    )
    assert candidate["left_report"]["reporter_label"] == "Caregiver 1"
    assert candidate["right_report"]["reporter_label"] == "Caregiver 2"
    assert candidate["left_report"]["observed_at"] != candidate["left_report"]["recorded_at"]
    assert candidate["requires_human_review"] is True
    assert candidate["does_not_establish_truth_or_causation"] is True
    assert payload["record"]["candidate_count"] == 2
    assert payload["record"]["available_candidate_count"] == 1
    assert payload["record"]["omitted_missing_or_retired_source_count"] == 1
    assert "caregiver-account-one" not in line
    assert "caregiver-account-two" not in line

    manifest = build_companion_phase4_context_manifest(
        "What's been happening with Mum?", [line],
    )
    assert (
        manifest["semantic_relationships"]["evaluation_status"]
        == "candidate_evaluation_complete"
    )
    assert manifest["semantic_relationships"]["scan_complete"] is True
    assert set(manifest["semantic_relationships"]["source_ids"]) == {
        "assertion-left", "assertion-right",
    }

    not_evaluated_line = build_semantic_relationship_context_line(
        person_id="person-1",
        shared_lcr_context={
            "retrieval_contract": {"person_scope": "person-1"},
            "semantic_relationship_evaluation": {
                "status": "not_evaluated",
                "candidate_count": 0,
                "candidates": [],
                "truncated": False,
            },
            "sources": {"assertions": {"items": []}},
        },
    )
    not_evaluated = json.loads(not_evaluated_line[not_evaluated_line.index("{"):])
    assert not_evaluated["record"]["scan_complete"] is False

def test_longitudinal_context_line_keeps_more_than_six_historical_reports():
    evidence = [
        {
            "record_id": f"historical-report-{index}",
            "source_type": "events",
            "content": f"Caregiver historical report {index}",
            "event_day": f"2026-12-{index:02d}",
            "event_time": f"2026-12-{index:02d}",
            "epistemic_status": "reported",
            "information_status": "caregiver_report",
            "reported_by": "caregiver-1",
        }
        for index in range(1, 13)
    ]
    line = build_longitudinal_care_context_line(
        person_id="person-1",
        shared_lcr_context={
            "retrieval_contract": {"person_scope": "person-1"},
            "historical_understanding": {
                "retrieval_status": "available",
                "evidence": evidence,
                "coverage": {
                    "retrieval_scan_complete": True,
                    "retrieval_projection_complete": True,
                },
            },
        },
    )

    assert line is not None
    payload = json.loads(line[line.index("{"):])
    assert len(payload["record"]["retrieved_historical_evidence"]) == 12
    assert payload["record"]["retrieved_historical_evidence"][0]["reporter_attributed"] is True
