import json

from app.services.qwen_background_worker import _daily_capture_candidate_source_text


def test_structured_capture_sends_only_caregiver_note_not_metadata_envelope():
    note = "Caregiver note: she ate less at breakfast."
    original_capture = {
        "capture_kind": "structured_capture",
        "notes": note,
        "structured_fields": [{"key": "field_a", "value": "stored separately"}],
    }
    envelope = json.dumps({"original_capture": original_capture})

    selected = _daily_capture_candidate_source_text(
        original_capture=original_capture,
        evidence_payload={"original_capture": original_capture},
        evidence_payload_is_json=True,
        natural_language_update=False,
        fallback_source_text=envelope,
    )

    assert selected == note
    assert "structured_fields" not in selected


def test_structured_capture_without_free_text_does_not_send_json_to_qwen():
    original_capture = {
        "capture_kind": "structured_capture",
        "structured_fields": [{"key": "field_a", "value": "stored separately"}],
    }
    envelope = json.dumps({"original_capture": original_capture})

    selected = _daily_capture_candidate_source_text(
        original_capture=original_capture,
        evidence_payload={"original_capture": original_capture},
        evidence_payload_is_json=True,
        natural_language_update=False,
        fallback_source_text=envelope,
    )

    assert selected == ""


def test_legacy_plain_text_evidence_remains_available_for_candidate_review():
    note = "Caregiver reports that the person slept poorly."

    selected = _daily_capture_candidate_source_text(
        original_capture=None,
        evidence_payload={},
        evidence_payload_is_json=False,
        natural_language_update=False,
        fallback_source_text=note,
    )

    assert selected == note

def test_deterministic_ci_skips_optional_qwen_but_live_qwen_acceptance_does_not(monkeypatch):
    from app.services.qwen_background_worker import _should_bypass_qwen_inference

    monkeypatch.setenv("APP_ENV", "ci")
    monkeypatch.setenv("SOLENOS_REQUIRE_LIVE_QWEN", "0")
    assert _should_bypass_qwen_inference() is True

    monkeypatch.setenv("SOLENOS_REQUIRE_LIVE_QWEN", "1")
    assert _should_bypass_qwen_inference() is False

    monkeypatch.setenv("APP_ENV", "production")
    monkeypatch.setenv("SOLENOS_REQUIRE_LIVE_QWEN", "0")
    assert _should_bypass_qwen_inference() is False

    monkeypatch.setenv("APP_ENV", "test")
    monkeypatch.setenv("SOLENOS_TEST_DISABLE_QWEN", "true")
    assert _should_bypass_qwen_inference() is True
