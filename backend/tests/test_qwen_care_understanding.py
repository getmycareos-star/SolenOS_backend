import json

import pytest
from fastapi import HTTPException

from app.api import collaboration


def _request():
    return collaboration.QwenCareUnderstandingRequest(
        evidence_id="evidence-1",
        raw_text="Mom fell yesterday. Her daughter called the clinic.",
    )


def _allow(monkeypatch):
    monkeypatch.setattr(collaboration, "_scope", lambda *_args: ("person-1", "caregiver-1"))
    monkeypatch.setattr(collaboration, "_require_owned_qwen_source", lambda *_args: None)


def test_care_understanding_returns_source_grounded_review_only_proposal(monkeypatch):
    _allow(monkeypatch)
    model_output = {
        "observations": [{
            "description": "Mom fell yesterday",
            "approximate_time": "yesterday",
            "raw_fragment": "Mom fell yesterday",
        }],
        "events": [],
        "decisions": [],
        "outcomes": [],
        "unknowns": [],
        "non_care_facts": [],
        "possible_links": [],
    }
    calls = []
    monkeypatch.setattr(
        collaboration,
        "qwen_chat",
        lambda messages, **kwargs: calls.append((messages, kwargs)) or json.dumps(model_output),
    )

    result = collaboration.qwen_care_understanding(_request(), request=None, db=None)

    assert len(calls) == 1
    assert result["evidence_id"] == "evidence-1"
    assert result["understanding"]["observations"][0]["raw_fragment"] == "Mom fell yesterday"
    assert result["provider"] == "private_ollama_qwen"
    assert result["written_to_lcr"] is False
    assert result["review_required"] is True



def test_care_understanding_discards_unverifiable_fragments_and_links(monkeypatch):
    _allow(monkeypatch)
    model_output = {
        "observations": [{
            "description": "Invented event",
            "approximate_time": None,
            "raw_fragment": "not present in the original source",
        }],
        "events": [],
        "decisions": [],
        "outcomes": [],
        "unknowns": [],
        "non_care_facts": [],
        "possible_links": [
            {"text": "Her daughter called the clinic.", "causation_claimed": False},
            {"text": "The fall caused the call.", "causation_claimed": False},
        ],
    }
    monkeypatch.setattr(collaboration, "qwen_workflow_chat", lambda *_args, **_kwargs: json.dumps(model_output))

    result = collaboration.qwen_care_understanding(_request(), request=None, db=None)

    assert result["understanding"]["observations"] == []
    assert result["understanding"]["possible_links"][0]["text"] == "Her daughter called the clinic."
    assert result["understanding"]["possible_links"][0]["candidate_type"] == "possible_links"
    assert result["understanding"]["possible_links"][0]["epistemic_status"] == "inferred"


def test_care_understanding_rejects_unauthorized_request_before_qwen(monkeypatch):
    monkeypatch.setattr(collaboration, "_scope", lambda *_args: (_ for _ in ()).throw(HTTPException(status_code=403)))
    called = False

    def fake_qwen(*_args, **_kwargs):
        nonlocal called
        called = True
        return "{}"

    monkeypatch.setattr(collaboration, "qwen_workflow_chat", fake_qwen)
    with pytest.raises(HTTPException) as error:
        collaboration.qwen_care_understanding(_request(), request=None, db=None)

    assert error.value.status_code == 403
    assert called is False


def test_care_understanding_fails_closed_on_malformed_qwen_output(monkeypatch):
    _allow(monkeypatch)
    monkeypatch.setattr(collaboration, "qwen_workflow_chat", lambda *_args, **_kwargs: "not-json")

    with pytest.raises(HTTPException) as error:
        collaboration.qwen_care_understanding(_request(), request=None, db=None)

    assert error.value.status_code == 503


def test_care_understanding_does_not_accept_unverifiable_fragments(monkeypatch):
    _allow(monkeypatch)
    model_output = {
        "observations": [{
            "description": "Invented observation",
            "approximate_time": None,
            "raw_fragment": "This text is not in the source",
        }],
        "events": [],
        "decisions": [],
        "outcomes": [],
        "unknowns": [],
        "non_care_facts": [],
        "possible_links": [],
    }
    monkeypatch.setattr(collaboration, "qwen_workflow_chat", lambda *_args, **_kwargs: json.dumps(model_output))

    result = collaboration.qwen_care_understanding(_request(), request=None, db=None)

    assert result["understanding"]["observations"] == []


def test_care_understanding_rejects_invalid_field_types_enums_and_oversized_values(monkeypatch):
    _allow(monkeypatch)
    model_output = {
        "observations": [{
            "description": 42,
            "approximate_time": "yesterday",
            "raw_fragment": "Mom fell yesterday",
        }],
        "events": [{
            "description": "Mom fell yesterday",
            "time": None,
            "participants": "daughter",
            "raw_fragment": "Mom fell yesterday",
        }],
        "decisions": [{
            "description": "The family decided to call the clinic",
            "who": ["daughter"],
            "why": None,
            "reason_unknown": False,
            "status": "verified",
            "raw_fragment": "Her daughter called the clinic.",
        }],
        "outcomes": [{
            "description": "The call was successful",
            "status": "confirmed",
            "raw_fragment": "Her daughter called the clinic.",
        }],
        "unknowns": [{
            "question": 42,
            "raw_fragment": "Mom fell yesterday",
        }],
        "non_care_facts": [{
            "layer": "diagnosis",
            "text": "The caregiver is overwhelmed",
            "raw_fragment": "Her daughter called the clinic.",
        }],
        "possible_links": [{
            "text": "Her daughter called the clinic.",
            "causation_claimed": True,
        }],
    }
    monkeypatch.setattr(collaboration, "qwen_workflow_chat", lambda *_args, **_kwargs: json.dumps(model_output))

    result = collaboration.qwen_care_understanding(_request(), request=None, db=None)

    assert result["understanding"] == {
        "observations": [],
        "events": [],
        "decisions": [],
        "outcomes": [],
        "unknowns": [],
        "non_care_facts": [],
        "possible_links": [],
    }
    assert result["written_to_lcr"] is False
    assert result["review_required"] is True

def test_care_understanding_rejects_paraphrases_even_with_a_valid_raw_fragment(monkeypatch):
    _allow(monkeypatch)
    model_output = {
        "observations": [
            {
                "description": "She experienced a fall yesterday",
                "approximate_time": "yesterday",
                "raw_fragment": "Mom fell yesterday",
            },
            {
                "description": "Mom fell",
                "approximate_time": "yesterday",
                "raw_fragment": "Mom fell yesterday",
            },
        ],
        "events": [],
        "decisions": [],
        "outcomes": [],
        "unknowns": [{
            "question": "What happened to her after she fell?",
            "raw_fragment": "Mom fell yesterday",
        }],
        "non_care_facts": [],
        "possible_links": [],
    }
    monkeypatch.setattr(collaboration, "qwen_workflow_chat", lambda *_args, **_kwargs: json.dumps(model_output))

    result = collaboration.qwen_care_understanding(_request(), request=None, db=None)

    observation = result["understanding"]["observations"][0]
    assert observation["description"] == "Mom fell"
    assert observation["approximate_time"] == "yesterday"
    assert observation["confidence"] == "unavailable"
    assert observation["candidate_id"]
    assert observation["source_id"] == "evidence-1"
    assert observation["recorded_at"] is None
    assert observation["recorded_time_status"] == "unavailable"
    assert observation["event_time"] == "yesterday"
    assert observation["event_time_resolution"] == "unresolved"
    unknown = result["understanding"]["unknowns"][0]
    assert unknown["question"] == "What happened to her after she fell?"
    assert unknown["status"] == "open"
    assert unknown["candidate_type"] == "unknowns"
    assert unknown["epistemic_status"] == "missing"
    assert unknown["review_state"] == "pending"
    assert result["written_to_lcr"] is False
    assert result["review_required"] is True



def test_care_understanding_does_not_label_explicit_causal_source_as_noncausal_link(monkeypatch):
    _allow(monkeypatch)
    payload = collaboration.QwenCareUnderstandingRequest(
        evidence_id="evidence-1",
        raw_text="Mom fell yesterday. The fall caused the call.",
    )
    model_output = {
        "observations": [],
        "events": [],
        "decisions": [],
        "outcomes": [],
        "unknowns": [],
        "non_care_facts": [],
        "possible_links": [{
            "text": "The fall caused the call.",
            "causation_claimed": False,
        }],
    }
    monkeypatch.setattr(collaboration, "qwen_workflow_chat", lambda *_args, **_kwargs: json.dumps(model_output))
    result = collaboration.qwen_care_understanding(payload, request=None, db=None)
    assert result["understanding"]["possible_links"] == []

def test_causal_wording_is_rejected_even_when_model_denies_causation(monkeypatch):
    _allow(monkeypatch)
    source = "The fall caused the clinic call."
    payload = collaboration.QwenCareUnderstandingRequest(
        evidence_id="evidence-1",
        raw_text=source,
    )
    model_output = {
        "observations": [],
        "events": [],
        "decisions": [],
        "outcomes": [],
        "unknowns": [],
        "non_care_facts": [],
        "possible_links": [{
            "text": source,
            "causation_claimed": False,
        }],
    }
    monkeypatch.setattr(collaboration, "qwen_workflow_chat", lambda *_args, **_kwargs: json.dumps(model_output))

    result = collaboration.qwen_care_understanding(payload, request=None, db=None)

    assert result["understanding"]["possible_links"] == []
    assert result["written_to_lcr"] is False
    assert result["review_required"] is True

def test_care_understanding_does_not_drop_source_negation(monkeypatch):
    _allow(monkeypatch)
    payload = collaboration.QwenCareUnderstandingRequest(
        evidence_id="evidence-1",
        raw_text="No fall occurred yesterday.",
    )
    model_output = {
        "observations": [{
            # This is an exact positive substring of the source. The validator
            # must reject it because it drops the source's leading negation.
            "description": "fall occurred yesterday",
            "approximate_time": "yesterday",
            "raw_fragment": "No fall occurred yesterday",
        }],
        "events": [],
        "decisions": [],
        "outcomes": [],
        "unknowns": [],
        "non_care_facts": [],
        "possible_links": [],
    }
    monkeypatch.setattr(collaboration, "qwen_workflow_chat", lambda *_args, **_kwargs: json.dumps(model_output))

    result = collaboration.qwen_care_understanding(payload, request=None, db=None)

    assert result["understanding"]["observations"] == []
    assert result["written_to_lcr"] is False
    assert result["review_required"] is True

def test_care_understanding_preserves_positive_claim_after_unrelated_negated_clause(monkeypatch):
    _allow(monkeypatch)
    source = "No fever was reported, but Mom fell yesterday."
    payload = collaboration.QwenCareUnderstandingRequest(
        evidence_id="evidence-1",
        raw_text=source,
    )
    model_output = {
        "observations": [
            {
                "description": "Mom fell",
                "approximate_time": "yesterday",
                "raw_fragment": source,
            },
            {
                "description": "Mom fell",
                "approximate_time": "yesterday",
                "raw_fragment": source,
            },
        ],
        "events": [],
        "decisions": [],
        "outcomes": [],
        "unknowns": [],
        "non_care_facts": [],
        "possible_links": [],
    }
    monkeypatch.setattr(collaboration, "qwen_workflow_chat", lambda *_args, **_kwargs: json.dumps(model_output))

    result = collaboration.qwen_care_understanding(payload, request=None, db=None)

    observation = result["understanding"]["observations"][0]
    assert observation["description"] == "Mom fell"
    assert observation["approximate_time"] == "yesterday"
    assert observation["confidence"] == "unavailable"
    assert observation["candidate_type"] == "observations"
    assert observation["source_id"] == "evidence-1"
    assert observation["source_fragment"] == source
    assert observation["person"] == {"id": None, "resolution_status": "unresolved"}
    assert observation["care_recipient_id"] == "person-1"
    assert observation["epistemic_status"] == "reported"
    assert observation["review_state"] == "pending"
    assert observation["candidate_id"] == collaboration.uuid.uuid5(
        collaboration.uuid.NAMESPACE_URL,
        f"solenos:qwen-candidate:evidence-1:observations:{source}:Mom fell",
    ).hex
    assert result["written_to_lcr"] is False
    assert result["review_required"] is True

@pytest.mark.parametrize(
    "mutation",
    ["unexpected_top_level_key", "observation_limit_exceeded"],
)
def test_care_understanding_rejects_schema_drift_and_over_limit_output(monkeypatch, mutation):
    _allow(monkeypatch)
    model_output = {
        "observations": [],
        "events": [],
        "decisions": [],
        "outcomes": [],
        "unknowns": [],
        "non_care_facts": [],
        "possible_links": [],
    }
    if mutation == "unexpected_top_level_key":
        model_output["unrequested_actions"] = [{"action": "write_to_lcr"}]
    else:
        model_output["observations"] = [{}] * 21
    monkeypatch.setattr(
        collaboration,
        "qwen_chat",
        lambda *_args, **_kwargs: json.dumps(model_output),
    )

    with pytest.raises(HTTPException) as error:
        collaboration.qwen_care_understanding(_request(), request=None, db=None)

    assert error.value.status_code == 503

def test_care_understanding_discards_items_with_unrequested_fields(monkeypatch):
    _allow(monkeypatch)
    model_output = {
        "observations": [{
            "description": "Mom fell yesterday",
            "approximate_time": "yesterday",
            "raw_fragment": "Mom fell yesterday",
            "write_to_lcr": True,
        }],
        "events": [],
        "decisions": [],
        "outcomes": [],
        "unknowns": [],
        "non_care_facts": [],
        "possible_links": [],
    }
    monkeypatch.setattr(
        collaboration,
        "qwen_chat",
        lambda *_args, **_kwargs: json.dumps(model_output),
    )

    result = collaboration.qwen_care_understanding(_request(), request=None, db=None)

    assert result["understanding"]["observations"] == []
    assert result["written_to_lcr"] is False
    assert result["review_required"] is True

def test_care_understanding_does_not_reverse_negation_in_possible_links(monkeypatch):
    _allow(monkeypatch)
    source = "There was no link between the fall and the cough."
    model_output = {
        "observations": [],
        "events": [],
        "decisions": [],
        "outcomes": [],
        "unknowns": [],
        "non_care_facts": [],
        "possible_links": [{
            "text": "link between the fall and the cough",
            "causation_claimed": False,
        }],
    }
    monkeypatch.setattr(
        collaboration,
        "qwen_chat",
        lambda *_args, **_kwargs: json.dumps(model_output),
    )
    payload = collaboration.QwenCareUnderstandingRequest(
        evidence_id="evidence-1",
        raw_text=source,
    )

    result = collaboration.qwen_care_understanding(payload, request=None, db=None)

    assert result["understanding"]["possible_links"] == []

def test_care_understanding_does_not_accept_model_status_without_same_clause_source_cue(monkeypatch):
    _allow(monkeypatch)
    source = "We plan to call the clinic tomorrow. The follow-up call might happen later."
    model_output = {
        "observations": [],
        "events": [],
        "decisions": [{
            "description": "We plan to call the clinic tomorrow",
            "who": ["We"],
            "why": None,
            "reason_unknown": False,
            "status": "completed",
            "raw_fragment": source,
        }],
        "outcomes": [{
            "description": "The follow-up call might happen later",
            "status": "resolved",
            "raw_fragment": source,
        }],
        "unknowns": [],
        "non_care_facts": [],
        "possible_links": [],
    }
    monkeypatch.setattr(
        collaboration,
        "qwen_chat",
        lambda *_args, **_kwargs: json.dumps(model_output),
    )
    payload = collaboration.QwenCareUnderstandingRequest(
        evidence_id="evidence-1",
        raw_text=source,
    )

    result = collaboration.qwen_care_understanding(payload, request=None, db=None)

    assert len(result["understanding"]["decisions"]) == 1
    assert result["understanding"]["decisions"][0]["status"] == "uncertain"
    assert result["understanding"]["decisions"][0]["reason_unknown"] is True
    assert len(result["understanding"]["outcomes"]) == 1
    assert result["understanding"]["outcomes"][0]["status"] == "uncertain"
    assert result["written_to_lcr"] is False

def test_care_understanding_does_not_accept_negated_completion_status(monkeypatch):
    _allow(monkeypatch)
    source = "The caregiver said the follow-up is not completed."
    model_output = {
        "observations": [],
        "events": [],
        "decisions": [{
            "description": "the follow-up is not completed",
            "who": ["caregiver"],
            "why": None,
            "reason_unknown": True,
            "status": "completed",
            "raw_fragment": source,
        }],
        "outcomes": [{
            "description": "the follow-up is not completed",
            "status": "resolved",
            "raw_fragment": source,
        }],
        "unknowns": [],
        "non_care_facts": [],
        "possible_links": [],
    }
    monkeypatch.setattr(
        collaboration,
        "qwen_chat",
        lambda *_args, **_kwargs: json.dumps(model_output),
    )
    payload = collaboration.QwenCareUnderstandingRequest(
        evidence_id="evidence-1",
        raw_text=source,
    )

    result = collaboration.qwen_care_understanding(payload, request=None, db=None)

    assert result["understanding"]["decisions"][0]["status"] == "uncertain"
    assert result["understanding"]["outcomes"][0]["status"] == "uncertain"

def test_care_understanding_cannot_close_unknowns_from_model_status_alone(monkeypatch):
    _allow(monkeypatch)
    source = "We still do not know when the fall happened."
    model_output = {
        "observations": [],
        "events": [],
        "decisions": [],
        "outcomes": [],
        "unknowns": [{
            "question": "When did the fall happen?",
            "status": "answered",
            "raw_fragment": source,
        }],
        "non_care_facts": [],
        "possible_links": [],
    }
    monkeypatch.setattr(
        collaboration,
        "qwen_chat",
        lambda *_args, **_kwargs: json.dumps(model_output),
    )
    payload = collaboration.QwenCareUnderstandingRequest(
        evidence_id="evidence-1",
        raw_text=source,
    )

    result = collaboration.qwen_care_understanding(payload, request=None, db=None)

    assert result["understanding"]["unknowns"][0]["status"] == "open"
    assert result["written_to_lcr"] is False
    assert result["review_required"] is True

def test_care_understanding_keeps_status_when_same_source_clause_explicitly_supports_it(monkeypatch):
    _allow(monkeypatch)
    source = "The caregiver completed the clinic call this morning."
    model_output = {
        "observations": [],
        "events": [],
        "decisions": [{
            "description": source,
            "who": ["caregiver"],
            "why": None,
            "reason_unknown": True,
            "status": "completed",
            "raw_fragment": source,
        }],
        "outcomes": [{
            "description": source,
            "status": "resolved",
            "raw_fragment": source,
        }],
        "unknowns": [],
        "non_care_facts": [],
        "possible_links": [],
    }
    monkeypatch.setattr(
        collaboration,
        "qwen_chat",
        lambda *_args, **_kwargs: json.dumps(model_output),
    )
    payload = collaboration.QwenCareUnderstandingRequest(
        evidence_id="evidence-1",
        raw_text=source,
    )

    result = collaboration.qwen_care_understanding(payload, request=None, db=None)

    assert result["understanding"]["decisions"][0]["status"] == "completed"
    assert result["understanding"]["outcomes"][0]["status"] == "resolved"

def test_care_understanding_does_not_promote_uncertain_status_to_completed(monkeypatch):
    _allow(monkeypatch)
    source = "The caregiver thinks the follow-up may have completed."
    model_output = {
        "observations": [],
        "events": [],
        "decisions": [{
            "description": "the follow-up may have completed",
            "who": ["caregiver"],
            "why": None,
            "reason_unknown": True,
            "status": "completed",
            "raw_fragment": source,
        }],
        "outcomes": [{
            "description": "the follow-up may have completed",
            "status": "resolved",
            "raw_fragment": source,
        }],
        "unknowns": [],
        "non_care_facts": [],
        "possible_links": [],
    }
    monkeypatch.setattr(
        collaboration,
        "qwen_chat",
        lambda *_args, **_kwargs: json.dumps(model_output),
    )
    payload = collaboration.QwenCareUnderstandingRequest(
        evidence_id="evidence-1",
        raw_text=source,
    )

    result = collaboration.qwen_care_understanding(payload, request=None, db=None)

    assert result["understanding"]["decisions"][0]["status"] == "uncertain"
    assert result["understanding"]["outcomes"][0]["status"] == "uncertain"

def test_care_understanding_preserves_uncertainty_in_observation_descriptions(monkeypatch):
    _allow(monkeypatch)
    source = "Mum may have pneumonia."
    model_output = {
        "observations": [
            {
                "description": "pneumonia",
                "approximate_time": None,
                "raw_fragment": source,
            },
            {
                "description": "Mum may have pneumonia",
                "approximate_time": None,
                "raw_fragment": source,
            },
        ],
        "events": [],
        "decisions": [],
        "outcomes": [],
        "unknowns": [],
        "non_care_facts": [],
        "possible_links": [],
    }
    monkeypatch.setattr(
        collaboration,
        "qwen_chat",
        lambda *_args, **_kwargs: json.dumps(model_output),
    )
    payload = collaboration.QwenCareUnderstandingRequest(
        evidence_id="evidence-1",
        raw_text=source,
    )

    result = collaboration.qwen_care_understanding(payload, request=None, db=None)

    observations = result["understanding"]["observations"]
    assert len(observations) == 1
    assert observations[0]["description"] == "Mum may have pneumonia"
    assert observations[0]["confidence"] == "unavailable"
    assert observations[0]["epistemic_status"] == "reported"
    assert observations[0]["review_state"] == "pending"
