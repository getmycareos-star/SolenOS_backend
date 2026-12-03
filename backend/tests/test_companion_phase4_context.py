"""Phase 4 Companion context tests: attribution, intent and derived assessment boundaries."""
from app.services.companion_phase4 import (
    classify_companion_question_intent,
    extract_explicit_person_voice_records,
    phase4_intent_requires_historical_scan,
    _source_is_currently_usable,
)


def test_question_intents_cover_phase_four_questions():
    cases = {
        "What has changed recently?": "recent_changes",
        "What patterns have been recorded?": "recorded_patterns",
        "What information is uncertain?": "uncertainty",
        "What information is missing?": "missing_information",
        "What does the person prefer?": "person_preferences",
        "Which wishes should caregivers consider?": "person_wishes",
        "What should be clarified with another caregiver?": "caregiver_clarification",
        "What may be useful to discuss with a healthcare professional?": "professional_discussion",
    }
    for question, expected in cases.items():
        assert classify_companion_question_intent(question) == expected
        assert phase4_intent_requires_historical_scan(question) is True
    assert phase4_intent_requires_historical_scan("Hello there") is False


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
            "facts": {
                "items": [{
                    "id": "fact-1",
                    "fact_type": "personal_preference",
                    "fact_value": "Enjoys familiar music",
                    "reported_by_role": "patient",
                }]
            }
        }
    }
    result = extract_explicit_person_voice_records(context)
    assert len(result) == 1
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
