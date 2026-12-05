"""Unit tests for source-grounded Qwen capture candidate validation.

These tests exercise the gateway's deterministic acceptance boundary without
pretending that mocked output proves live model quality.
"""
import json

import pytest
from fastapi import HTTPException

from app.services import qwen_gateway


def test_capture_candidates_keep_only_verbatim_source_grounded_observations(monkeypatch):
    source = (
        "Caregiver report: Mum slept badly last night. "
        "She ate half of breakfast this morning."
    )
    model_output = {
        "observations": [
            {
                "subject": "Mum",
                "observation": "Mum slept badly last night.",
                "source_quote": "Mum slept badly last night.",
            },
            {
                "subject": "She",
                "observation": "She ate half of breakfast this morning.",
                "source_quote": "She ate half of breakfast this morning.",
            },
            {
                "subject": "Mum",
                "observation": "Mum has dementia.",
                "source_quote": "Mum has dementia.",
            },
            {
                "subject": "Mum",
                "observation": "Mum slept well last night.",
                "source_quote": "Mum slept badly last night.",
            },
            {
                "subject": "Mum",
                "observation": "The poor sleep was caused by pain.",
                "source_quote": "Mum slept badly last night.",
            },
        ],
        "open_questions": [
            "The LCR Delta Engine found two open loops.",
            "Was this unusual?",
            "Was breakfast completed?",
            "Is there more context?",
            "This fourth question must be discarded.",
        ],
    }
    captured = {}

    def fake_qwen_chat(messages, **kwargs):
        captured["messages"] = messages
        captured["kwargs"] = kwargs
        return json.dumps(model_output)

    monkeypatch.setattr(qwen_gateway, "qwen_chat", fake_qwen_chat)

    result = qwen_gateway.extract_review_candidates(
        source,
        source_event_id="event-123",
        source_evidence_id="evidence-456",
    )

    assert len(result["observations"]) == 1
    assert [item["observation"] for item in result["observations"]] == [
        "Mum slept badly last night.",
    ]
    assert any("Who does “She” refer to" in question for question in result["open_questions"])
    assert all(item["review_status"] == "pending_review" for item in result["observations"])
    assert captured["kwargs"]["audit_context"]["source_event_ids"] == ["event-123"]
    assert captured["kwargs"]["audit_context"]["source_evidence_ids"] == ["evidence-456"]
    assert all(item["source_event_id"] == "event-123" for item in result["observations"])
    assert all(item["source_evidence_id"] == "evidence-456" for item in result["observations"])
    assert all(item["source_quote"] in source for item in result["observations"])
    assert len(result["open_questions"]) == 3
    assert all("LCR" not in question and "Delta Engine" not in question for question in result["open_questions"])
    assert captured["kwargs"]["response_format"] == "json"
    assert captured["kwargs"]["options"]["temperature"] == 0
    assert "SOLENOS_WORKFLOW_ID: care_claim_extraction." in captured["messages"][0]["content"]


def test_document_candidate_extraction_activates_document_specialist(monkeypatch):
    captured = {}

    def fake_qwen_chat(messages, **kwargs):
        captured["messages"] = messages
        return json.dumps({"observations": [], "open_questions": []})

    monkeypatch.setattr(qwen_gateway, "qwen_chat", fake_qwen_chat)
    result = qwen_gateway.extract_review_candidates(
        "The discharge summary records a historical medication list.",
        source_event_id="",
        source_evidence_id="evidence-document",
        workflow_id="document_candidate_extraction",
    )

    assert result["observations"] == []
    assert "SOLENOS_WORKFLOW_ID: document_candidate_extraction." in captured["messages"][0]["content"]


def test_daily_capture_extraction_activates_daily_capture_workflow_specialist(monkeypatch):
    captured = {}

    def fake_qwen_chat(messages, **kwargs):
        captured["messages"] = messages
        return json.dumps({"observations": [], "open_questions": []})

    monkeypatch.setattr(qwen_gateway, "qwen_chat", fake_qwen_chat)
    result = qwen_gateway.extract_review_candidates(
        "Caregiver reported that Mum left most of breakfast untouched.",
        source_event_id="daily-event",
        source_evidence_id="daily-evidence",
        workflow_id="daily_capture",
    )

    assert result["observations"] == []
    assert "SOLENOS_WORKFLOW_ID: daily_capture." in captured["messages"][0]["content"]


def test_candidate_extraction_rejects_unknown_workflow_before_model_call(monkeypatch):
    monkeypatch.setattr(
        qwen_gateway,
        "qwen_chat",
        lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("unsupported workflow must not invoke model")),
    )
    with pytest.raises(ValueError, match="unsupported_candidate_extraction_workflow"):
        qwen_gateway.extract_review_candidates(
            "Caregiver reports poor sleep.",
            source_event_id="event-unknown",
            workflow_id="invented_workflow",
        )


def test_capture_candidates_reject_oversized_source_without_truncating(monkeypatch):
    monkeypatch.setattr(
        qwen_gateway,
        "qwen_chat",
        lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("oversized source must not invoke Qwen")),
    )
    with pytest.raises(HTTPException) as error:
        qwen_gateway.extract_review_candidates(
            "care evidence " * 1000,
            source_event_id="event-too-large",
        )
    assert error.value.status_code == 413
    assert error.value.detail["code"] == "candidate_source_exceeds_limit"


def test_companion_update_rejects_oversized_message_without_truncating(monkeypatch):
    monkeypatch.setattr(
        qwen_gateway,
        "qwen_chat",
        lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("oversized message must not invoke Qwen")),
    )
    with pytest.raises(HTTPException) as error:
        qwen_gateway.extract_companion_care_candidates("care information " * 300)
    assert error.value.status_code == 413
    assert error.value.detail["code"] == "companion_update_source_exceeds_limit"


def test_capture_candidates_fail_closed_on_invalid_json(monkeypatch):
    monkeypatch.setattr(qwen_gateway, "qwen_chat", lambda *args, **kwargs: "not-json")

    with pytest.raises(HTTPException) as error:
        qwen_gateway.extract_review_candidates(
            "Caregiver reports poor sleep.",
            source_event_id="event-123",
        )

    assert error.value.status_code == 503
    assert "invalid candidate structure" in error.value.detail


def test_capture_candidates_return_empty_for_blank_source_without_calling_model(monkeypatch):
    monkeypatch.setattr(
        qwen_gateway,
        "qwen_chat",
        lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("blank source must not invoke Qwen")),
    )

    assert qwen_gateway.extract_review_candidates("   ", source_event_id="event-123") == {
        "observations": [],
        "open_questions": [],
    }


def test_explicit_diagnosis_cause_and_medication_transitions_remain_reviewable(monkeypatch):
    source = (
        "The discharge summary states the patient was previously diagnosed with Parkinson's disease. "
        "It records that reduced intake was caused by nausea. "
        "The medication dosage changed from 500 mg once daily to 1000 mg twice daily on 2026-10-16. "
        "Current medication differs from discharge medication."
    )
    model_output = {
        "observations": [
            {
                "subject": "Parkinson's disease",
                "observation": "previously diagnosed with Parkinson's disease",
                "source_quote": "The discharge summary states the patient was previously diagnosed with Parkinson's disease.",
            },
            {
                "subject": "reduced intake",
                "observation": "reduced intake was caused by nausea",
                "source_quote": "It records that reduced intake was caused by nausea.",
            },
            {
                "subject": "medication",
                "observation": "dosage changed from 500 mg once daily to 1000 mg twice daily",
                "source_quote": "The medication dosage changed from 500 mg once daily to 1000 mg twice daily on 2026-10-16.",
            },
            {
                "subject": "medication",
                "observation": "Current medication differs from discharge medication.",
                "source_quote": "Current medication differs from discharge medication.",
            },
        ],
        "open_questions": [],
    }
    captured = {}

    def fake_qwen_chat(messages, **kwargs):
        captured["messages"] = messages
        return json.dumps(model_output)

    monkeypatch.setattr(qwen_gateway, "qwen_chat", fake_qwen_chat)

    result = qwen_gateway.extract_review_candidates(
        source,
        source_event_id="document-event-123",
        source_evidence_id="document-evidence-456",
    )

    assert len(result["observations"]) == 4
    assert all(item["review_status"] == "pending_review" for item in result["observations"])
    assert all(item["source_quote"] in source for item in result["observations"])
    assert result["observations"][0]["observation"] == "previously diagnosed with Parkinson's disease"
    assert result["observations"][1]["observation"] == "reduced intake was caused by nausea"
    assert result["observations"][2]["observation"] == "dosage changed from 500 mg once daily to 1000 mg twice daily"
    assert result["observations"][3]["observation"] == "Current medication differs from discharge medication."
    prompt = captured["messages"][0]["content"]
    assert "do extract a diagnosis, medication discontinuation, dosage transition" in prompt.casefold()
    assert "Never turn these statements into a clinical conclusion" in prompt


def test_qwen_quote_expansion_restores_source_attribution_before_review(monkeypatch):
    from app.services.document_candidate_schema import canonical_candidate

    source = "The caregiver reported that the patient slept for six uninterrupted hours on 14 October."
    model_output = {
        "observations": [
            {
                "subject": "the patient",
                "observation": "slept for six uninterrupted hours",
                "source_quote": "the patient slept for six uninterrupted hours",
            }
        ],
        "open_questions": [],
    }
    monkeypatch.setattr(
        qwen_gateway,
        "qwen_chat",
        lambda *args, **kwargs: json.dumps(model_output),
    )
    result = qwen_gateway.extract_review_candidates(
        source,
        source_event_id="event-attribution",
        source_evidence_id="evidence-attribution",
    )
    assert result["observations"][0]["source_quote"] == source
    canonical = canonical_candidate(
        result["observations"][0],
        document_id="document-attribution",
        source_text=source,
    )
    assert canonical["page_number"] == 1
    assert canonical["source_attribution"] == "caregiver_reported"

def test_background_daily_capture_extraction_uses_internal_care_extraction_specialist(monkeypatch):
    from app.services.qwen_specialized_prompts import apply_specialized_intelligence, INTERNAL_API_WORKFLOWS
    from app.services.qwen_workflows import ENABLED_WORKFLOWS

    captured = {}

    def fake_qwen_chat(messages, **kwargs):
        captured["messages"] = messages
        return json.dumps({"observations": [], "open_questions": []})

    monkeypatch.setattr(qwen_gateway, "qwen_chat", fake_qwen_chat)
    result = qwen_gateway.extract_review_candidates(
        "Caregiver reported that Mum left most of breakfast untouched.",
        source_event_id="daily-event",
        source_evidence_id="daily-evidence",
        workflow_id="daily_capture_extraction",
    )

    assert result["observations"] == []
    assert "daily_capture_extraction" not in ENABLED_WORKFLOWS
    assert "daily_capture_extraction" in INTERNAL_API_WORKFLOWS
    prepared = apply_specialized_intelligence(captured["messages"])
    assert any(
        "SPECIALIST: CARE INFORMATION UNDERSTANDING AND EXTRACTION" in message.get("content", "")
        for message in prepared
    )

def test_capture_candidates_reject_positive_substring_that_drops_source_negation(monkeypatch):
    source = "No fall occurred yesterday."
    model_output = {
        "observations": [{
            "subject": "fall",
            "observation": "fall occurred yesterday",
            "source_quote": source,
        }],
        "open_questions": [],
    }
    monkeypatch.setattr(
        qwen_gateway,
        "qwen_chat",
        lambda *_args, **_kwargs: json.dumps(model_output),
    )

    result = qwen_gateway.extract_review_candidates(
        source,
        source_event_id="event-negated-fall",
        source_evidence_id="evidence-negated-fall",
    )

    assert result["observations"] == []


def test_capture_candidates_keep_positive_claim_after_unrelated_negated_clause(monkeypatch):
    source = "No fever was reported, but Mum fell yesterday."
    model_output = {
        "observations": [{
            "subject": "Mum",
            "observation": "Mum fell yesterday",
            "source_quote": source,
        }],
        "open_questions": [],
    }
    monkeypatch.setattr(
        qwen_gateway,
        "qwen_chat",
        lambda *_args, **_kwargs: json.dumps(model_output),
    )

    result = qwen_gateway.extract_review_candidates(
        source,
        source_event_id="event-positive-after-negation",
        source_evidence_id="evidence-positive-after-negation",
    )

    assert len(result["observations"]) == 1
    assert result["observations"][0]["observation"] == "Mum fell yesterday"

def test_capture_candidates_reject_claim_that_drops_source_uncertainty(monkeypatch):
    source = "The caregiver said Mum may have pneumonia."
    model_output = {
        "observations": [{
            "subject": "Mum",
            "observation": "Mum has pneumonia",
            "source_quote": source,
        }],
        "open_questions": [],
    }
    monkeypatch.setattr(
        qwen_gateway,
        "qwen_chat",
        lambda *_args, **_kwargs: json.dumps(model_output),
    )

    result = qwen_gateway.extract_review_candidates(
        source,
        source_event_id="event-uncertain-condition",
        source_evidence_id="evidence-uncertain-condition",
    )

    assert len(result["observations"]) == 1
    candidate = result["observations"][0]
    assert candidate["observation"] == "may have pneumonia"
    assert candidate["source_quote"] == source
    assert candidate["review_status"] == "pending_review"
    assert candidate["extraction_method"] == "deterministic_explicit_uncertainty_source_match"


def test_capture_candidates_preserve_source_uncertainty_wording(monkeypatch):
    source = "The caregiver said Mum may have pneumonia."
    model_output = {
        "observations": [{
            "subject": "Mum",
            "observation": "Mum may have pneumonia",
            "source_quote": source,
        }],
        "open_questions": [],
    }
    monkeypatch.setattr(
        qwen_gateway,
        "qwen_chat",
        lambda *_args, **_kwargs: json.dumps(model_output),
    )

    result = qwen_gateway.extract_review_candidates(
        source,
        source_event_id="event-uncertain-condition-preserved",
        source_evidence_id="evidence-uncertain-condition-preserved",
    )

    assert len(result["observations"]) == 1
    assert "may have" in result["observations"][0]["observation"]

def test_capture_candidates_never_exceed_twelve_after_deterministic_recovery(monkeypatch):
    statements = [f"Mum reported care detail number {index}." for index in range(12)]
    source = " ".join(statements + ["Mum may have pneumonia."])
    model_output = {
        "observations": [
            {
                "subject": "Mum",
                "observation": statement,
                "source_quote": statement,
            }
            for statement in statements
        ],
        "open_questions": [],
    }
    monkeypatch.setattr(
        qwen_gateway,
        "qwen_chat",
        lambda *_args, **_kwargs: json.dumps(model_output),
    )

    result = qwen_gateway.extract_review_candidates(
        source,
        source_event_id="event-candidate-cap",
        source_evidence_id="evidence-candidate-cap",
    )

    assert len(result["observations"]) == 12


def test_capture_candidates_deduplicate_repeated_model_items(monkeypatch):
    source = "Mum fell yesterday."
    item = {
        "subject": "Mum",
        "observation": "Mum fell yesterday",
        "source_quote": source,
    }
    monkeypatch.setattr(
        qwen_gateway,
        "qwen_chat",
        lambda *_args, **_kwargs: json.dumps({
            "observations": [item, item, item],
            "open_questions": [],
        }),
    )

    result = qwen_gateway.extract_review_candidates(
        source,
        source_event_id="event-candidate-dedup",
        source_evidence_id="evidence-candidate-dedup",
    )

    assert len(result["observations"]) == 1



def test_capture_candidates_do_not_resolve_pronouns_without_an_authorized_entity_map(monkeypatch):
    source = "Mum slept badly last night. She ate half of breakfast this morning."
    model_output = {
        "observations": [
            {
                "subject": "Mum",
                "observation": "Mum slept badly last night.",
                "source_quote": "Mum slept badly last night.",
            },
            {
                "subject": "She",
                "observation": "She ate half of breakfast this morning.",
                "source_quote": "She ate half of breakfast this morning.",
            },
        ],
        "open_questions": [],
    }
    monkeypatch.setattr(
        qwen_gateway,
        "qwen_chat",
        lambda *_args, **_kwargs: json.dumps(model_output),
    )

    result = qwen_gateway.extract_review_candidates(
        source,
        source_event_id="event-pronoun-resolution",
    )

    assert [item["subject"] for item in result["observations"]] == ["Mum"]
    assert result["open_questions"] == [
        "Who does “She” refer to in this care update?"
    ]


def test_capture_candidates_preserve_explicit_person_identity_in_same_quote(monkeypatch):
    source = "Mum ate half of breakfast this morning."
    model_output = {
        "observations": [{
            "subject": "Mum",
            "observation": "Mum ate half of breakfast this morning.",
            "source_quote": source,
        }],
        "open_questions": [],
    }
    monkeypatch.setattr(
        qwen_gateway,
        "qwen_chat",
        lambda *_args, **_kwargs: json.dumps(model_output),
    )

    result = qwen_gateway.extract_review_candidates(
        source,
        source_event_id="event-explicit-person",
    )

    assert len(result["observations"]) == 1
    assert result["observations"][0]["subject"] == "Mum"



def test_capture_candidates_keep_exact_relative_event_time_without_inventing_date(monkeypatch):
    from app.services.document_candidate_schema import canonical_candidate

    source = "Mum fell yesterday, but the caregiver entered this note today."
    model_output = {
        "observations": [{
            "subject": "Mum",
            "observation": "Mum fell yesterday",
            "source_quote": "Mum fell yesterday",
            "event_time_quote": "yesterday",
        }],
        "open_questions": [],
    }
    monkeypatch.setattr(
        qwen_gateway,
        "qwen_chat",
        lambda *_args, **_kwargs: json.dumps(model_output),
    )

    result = qwen_gateway.extract_review_candidates(
        source,
        source_event_id="event-relative-time",
    )
    assert len(result["observations"]) == 1
    assert result["observations"][0]["event_time_quote"] == "yesterday"

    canonical = canonical_candidate(
        result["observations"][0],
        document_id="document-relative-time",
        source_text=source,
    )
    assert canonical["event_time_quote"] == "yesterday"
    assert canonical["event_time_kind"] == "relative"
    assert canonical["event_date"] is None
    assert canonical["recorded_date"] is None


def test_capture_candidates_reject_fabricated_event_time_quote(monkeypatch):
    source = "Mum fell yesterday."
    model_output = {
        "observations": [{
            "subject": "Mum",
            "observation": "Mum fell yesterday",
            "source_quote": source,
            "event_time_quote": "2026-11-25",
        }],
        "open_questions": [],
    }
    monkeypatch.setattr(
        qwen_gateway,
        "qwen_chat",
        lambda *_args, **_kwargs: json.dumps(model_output),
    )

    result = qwen_gateway.extract_review_candidates(
        source,
        source_event_id="event-fabricated-date",
    )
    assert result["observations"] == []



def test_behavioural_context_is_extracted_only_when_exactly_quoted(monkeypatch):
    source = (
        "Mum became distressed while bathing in a noisy bathroom. "
        "Her daughter turned on familiar music and she settled."
    )
    model_output = {
        "observations": [{
            "subject": "Mum",
            "observation": "Mum became distressed while bathing in a noisy bathroom.",
            "source_quote": "Mum became distressed while bathing in a noisy bathroom. Her daughter turned on familiar music and she settled.",
            "behavioral_context": {
                "preceding_activity": "bathing",
                "environment": "noisy bathroom",
                "intervention": "familiar music",
                "outcome": "she settled",
                "people_present": "Her daughter",
                "possible_discomfort": "pain that was never mentioned",
                "noise": "noisy",
            },
        }],
        "open_questions": [],
    }
    captured = {}
    def fake_qwen_chat(messages, **kwargs):
        captured["messages"] = messages
        return json.dumps(model_output)
    monkeypatch.setattr(qwen_gateway, "qwen_chat", fake_qwen_chat)
    result = qwen_gateway.extract_review_candidates(
        source, source_event_id="behaviour-event", source_evidence_id="behaviour-evidence",
    )
    context = result["observations"][0]["behavioral_context"]
    assert context == {
        "preceding_activity": "bathing",
        "environment": "noisy bathroom",
        "intervention": "familiar music",
        "outcome": "she settled",
        "people_present": "Her daughter",
        "noise": "noisy",
    }
    assert "Do not label any context as a trigger or cause" in captured["messages"][0]["content"]



def test_companion_care_update_extracts_only_source_quoted_behavioural_context(monkeypatch):
    source = "Mum paced after the visitors left. Her daughter used familiar music and Mum settled."
    output = {
        "observations": [{
            "source_quote": source,
            "event_time_quote": "",
            "behavioral_context": {
                "preceding_activity": "visitors left",
                "intervention": "familiar music",
                "outcome": "Mum settled",
                "people_present": "Her daughter",
                "environment": "dark room that was never mentioned",
            },
        }]
    }
    captured = {}
    def fake_qwen_chat(messages, **kwargs):
        captured["messages"] = messages
        return json.dumps(output)
    monkeypatch.setattr(qwen_gateway, "qwen_chat", fake_qwen_chat)
    result = qwen_gateway.extract_companion_care_candidates(source)
    assert result["observations"][0]["behavioral_context"] == {
        "preceding_activity": "visitors left",
        "intervention": "familiar music",
        "outcome": "Mum settled",
        "people_present": "Her daughter",
    }
    assert "Do not infer triggers or causes" in captured["messages"][0]["content"]



def test_companion_contract_preserves_behavioural_uncertainty_and_medical_boundary():
    from app.services.qwen_system_prompt import apply_solenos_system_contract

    messages = apply_solenos_system_contract([{"role": "system", "content": "Answer the caregiver."}])
    prompt = messages[0]["content"]
    assert "A repeated context association is suspected, not an established trigger or cause." in prompt
    assert "Do not infer a stable personal baseline when observation coverage is unknown" in prompt
    assert "new, sudden, marked or worsening changes may have physical or medical contributors" in prompt
    assert "Never diagnose the contributor." in prompt



def test_companion_caregiver_impact_and_supervision_context_is_exact_source_grounded(monkeypatch):
    source = (
        "Mum became restless overnight. I am exhausted from staying awake. "
        "She now needs someone nearby overnight. Personal care has become difficult for me."
    )
    output = {
        "observations": [{
            "source_quote": source,
            "event_time_quote": "",
            "behavioral_context": {
                "caregiver_impact": "I am exhausted from staying awake",
                "supervision_requirement": "needs someone nearby overnight",
                "care_task_difficulty": "Personal care has become difficult for me",
                "environment": "a dark unfamiliar room that was never mentioned",
            },
        }],
        "open_questions": [],
    }
    captured = {}
    monkeypatch.setattr(
        qwen_gateway,
        "qwen_chat",
        lambda messages, **kwargs: captured.setdefault("prompt", messages[0]["content"]) or json.dumps(output),
    )
    # Return the model payload while retaining the exact prompt for contract assertions.
    def fake_qwen_chat(messages, **kwargs):
        captured["prompt"] = messages[0]["content"]
        return json.dumps(output)
    monkeypatch.setattr(qwen_gateway, "qwen_chat", fake_qwen_chat)
    result = qwen_gateway.extract_companion_care_candidates(source)
    context = result["observations"][0]["behavioral_context"]
    assert context == {
        "caregiver_impact": "I am exhausted from staying awake",
        "supervision_requirement": "needs someone nearby overnight",
        "care_task_difficulty": "Personal care has become difficult for me",
    }
    assert "caregiver impact" in captured["prompt"]
    assert "supervision needs" in captured["prompt"]
