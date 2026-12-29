import json

from app.services import handoff_language_summary as summary_service


def _generation():
    return {
        "sections": [
            {
                "section": "Recent observations",
                "source_ref": "care_events:event-1",
                "summary": "The caregiver reported that Maya slept poorly on Monday.",
                "supporting_quote": "The caregiver reported that Maya slept poorly on Monday.",
                "epistemic_status": "caregiver_reported",
                "record_status": "recorded",
                "event_at": "2026-12-28T08:00:00Z",
                "recorded_at": "2026-12-28T08:30:00Z",
            },
            {
                "section": "What needs to happen next",
                "source_ref": "actions:action-1",
                "summary": "A call with the clinic is still waiting to be made.",
                "supporting_quote": "A call with the clinic is still waiting to be made.",
                "epistemic_status": "reported",
                "record_status": "open",
                "event_at": None,
                "recorded_at": "2026-12-28T09:00:00Z",
            },
        ]
    }


def _context():
    return {
        "audience": "family",
        "purpose": "family_transition",
        "person_id": "person-1",
        "caregiver_id": "caregiver-1",
        "request_id": "request-1",
    }


def test_plain_language_summary_is_source_linked_and_requires_caregiver_review(monkeypatch):
    monkeypatch.setenv("SOLENOS_TEST_DISABLE_QWEN", "0")
    monkeypatch.setenv("SOLENOS_TEST_ALLOW_QWEN_SUMMARY", "1")
    captured = {}

    def fake_qwen(messages, **kwargs):
        captured.update(kwargs)
        captured["messages"] = messages
        return json.dumps({
            "overview": "Recent notes mention poor sleep, and a call with the clinic still needs to be made.",
            "overview_source_refs": ["care_events:event-1", "actions:action-1"],
            "key_points": [
                {
                    "text": "The caregiver reported poor sleep on Monday.",
                    "source_refs": ["care_events:event-1"],
                }
            ],
        })

    monkeypatch.setattr(summary_service, "qwen_chat", fake_qwen)
    result = summary_service.build_plain_language_handoff_summary(
        generation=_generation(), **_context()
    )

    assert result["status"] == "ready_for_caregiver_review"
    assert result["review_required"] is True
    assert result["authority"] == "source_linked_language_only"
    assert result["overview_source_refs"] == ["care_events:event-1", "actions:action-1"]
    assert result["key_points"][0]["source_refs"] == ["care_events:event-1"]
    assert captured["audit_context"]["person_id"] == "person-1"
    assert captured["audit_context"]["caregiver_id"] == "caregiver-1"
    assert captured["response_format"] == "json"
    assert "For a family caregiver" in captured["messages"][0]["content"]
    supplied = json.loads(captured["messages"][1]["content"])
    assert "reported_status" not in supplied["source_entries"][0]
    assert "record_status" not in supplied["source_entries"][0]


def test_plain_language_summary_rejects_unknown_sources_and_technical_language(monkeypatch):
    monkeypatch.setenv("SOLENOS_TEST_DISABLE_QWEN", "0")
    monkeypatch.setattr(
        summary_service,
        "qwen_chat",
        lambda *args, **kwargs: json.dumps({
            "overview": "The clinical baseline is uncertain.",
            "overview_source_refs": ["care_events:invented"],
            "key_points": [],
        }),
    )
    result = summary_service.build_plain_language_handoff_summary(
        generation=_generation(), **_context()
    )
    assert result["status"] == "not_available"
    assert "original care entries" in result["reason"]


def test_large_handoff_keeps_all_sources_without_requesting_a_partial_summary(monkeypatch):
    generation = {
        "sections": [
            {
                "section": "Recent observations",
                "source_ref": f"care_events:event-{index}",
                "summary": "A saved care detail.",
                "supporting_quote": "A saved care detail.",
            }
            for index in range(summary_service.MAX_SUMMARY_SOURCES + 1)
        ]
    }
    monkeypatch.setattr(
        summary_service,
        "qwen_chat",
        lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("must not summarize a partial source set")),
    )
    result = summary_service.build_plain_language_handoff_summary(
        generation=generation, **_context()
    )
    assert result["status"] == "not_generated_for_large_record_set"
    assert result["source_count"] == summary_service.MAX_SUMMARY_SOURCES + 1


def test_summary_falls_back_when_private_qwen_is_disabled(monkeypatch):
    monkeypatch.setenv("SOLENOS_TEST_DISABLE_QWEN", "1")
    monkeypatch.setattr(
        summary_service,
        "qwen_chat",
        lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("Qwen must not run in test mode")),
    )
    result = summary_service.build_plain_language_handoff_summary(
        generation=_generation(), **_context()
    )
    assert result["status"] == "not_available"
    assert result["source_count"] == 2



def test_saved_plain_language_summary_cannot_reference_sources_outside_the_draft():
    from app.api.handoff_drafts import _draft_quote_validation_error

    source = {
        "source_table": "care_events",
        "source_id": "event-1",
        "text": "The caregiver reported poor sleep.",
    }
    content = {
        "generation": {
            "status": "generated",
            "sections": [{
                "section": "Recent observations",
                "source_ref": "care_events:event-1",
                "summary": "The caregiver reported poor sleep.",
                "supporting_quote": "The caregiver reported poor sleep.",
            }],
            "plain_language_summary": {
                "status": "ready_for_caregiver_review",
                "overview": "A caregiver reported poor sleep.",
                "overview_source_refs": ["care_events:other-person-event"],
                "key_points": [],
                "review_required": True,
            },
        },
    }
    assert _draft_quote_validation_error(content, {"source_records": [source]}) == (
        "plain_language_summary_invalid"
    )


def test_saved_plain_language_summary_accepts_only_included_source_references():
    from app.api.handoff_drafts import _draft_quote_validation_error

    source = {
        "source_table": "care_events",
        "source_id": "event-1",
        "text": "The caregiver reported poor sleep.",
    }
    content = {
        "generation": {
            "status": "generated",
            "sections": [{
                "section": "Recent observations",
                "source_ref": "care_events:event-1",
                "summary": "The caregiver reported poor sleep.",
                "supporting_quote": "The caregiver reported poor sleep.",
            }],
            "plain_language_summary": {
                "status": "ready_for_caregiver_review",
                "overview": "A caregiver reported poor sleep.",
                "overview_source_refs": ["care_events:event-1"],
                "key_points": [{
                    "text": "The caregiver reported poor sleep.",
                    "source_refs": ["care_events:event-1"],
                }],
                "review_required": True,
            },
        },
    }
    assert _draft_quote_validation_error(content, {"source_records": [source]}) is None



def test_plain_language_summary_rejects_a_statement_with_mixed_valid_and_unknown_sources(monkeypatch):
    monkeypatch.setenv("SOLENOS_TEST_DISABLE_QWEN", "0")
    monkeypatch.setattr(
        summary_service,
        "qwen_chat",
        lambda *args, **kwargs: json.dumps({
            "overview": "The caregiver reported poor sleep and a clinic visit.",
            "overview_source_refs": ["care_events:event-1", "appointments:unknown"],
            "key_points": [],
        }),
    )
    result = summary_service.build_plain_language_handoff_summary(
        generation=_generation(), **_context()
    )
    assert result["status"] == "not_available"



def test_professional_overview_uses_neutral_chronological_guidance(monkeypatch):
    monkeypatch.setenv("SOLENOS_TEST_DISABLE_QWEN", "0")
    captured = {}

    def fake_qwen(messages, **kwargs):
        captured["system"] = messages[0]["content"]
        return json.dumps({
            "overview": "The caregiver reported a change in sleep on Monday.",
            "overview_source_refs": ["care_events:event-1"],
            "key_points": [],
        })

    monkeypatch.setattr(summary_service, "qwen_chat", fake_qwen)
    result = summary_service.build_plain_language_handoff_summary(
        generation=_generation(),
        **{**_context(), "audience": "professional"},
    )
    assert result["status"] == "ready_for_caregiver_review"
    assert "neutral and chronological" in captured["system"]
    assert "Never present a caregiver report as a clinician's finding" in captured["system"]



def test_long_source_entry_is_not_silently_truncated_for_summary(monkeypatch):
    generation = {
        "sections": [{
            "section": "Recent observations",
            "source_ref": "care_events:long-1",
            "summary": "A" * 2_001,
            "supporting_quote": "A" * 1_201,
        }]
    }
    monkeypatch.setattr(
        summary_service,
        "qwen_chat",
        lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("must not summarize truncated text")),
    )
    result = summary_service.build_plain_language_handoff_summary(
        generation=generation, **_context()
    )
    assert result["status"] == "not_generated_for_large_record_set"
    assert "too long" in result["reason"]



def test_plain_language_summary_never_exposes_internal_source_identifiers(monkeypatch):
    monkeypatch.setenv("SOLENOS_TEST_DISABLE_QWEN", "0")
    monkeypatch.setenv("SOLENOS_TEST_ALLOW_QWEN_SUMMARY", "1")
    monkeypatch.setattr(
        summary_service,
        "qwen_chat",
        lambda *args, **kwargs: json.dumps({
            "overview": "The care_events:event-1 entry reports poor sleep.",
            "overview_source_refs": ["care_events:event-1"],
            "key_points": [],
        }),
    )
    result = summary_service.build_plain_language_handoff_summary(
        generation=_generation(), **_context()
    )
    assert result["status"] == "not_available"
