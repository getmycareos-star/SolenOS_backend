from __future__ import annotations

import pytest
from fastapi import HTTPException

from app.services import conversation_provider


def test_registry_rejects_unknown_provider_without_fallback(monkeypatch):
    monkeypatch.setenv("SOLENOS_CONVERSATION_PROVIDER", "anthropic")
    with pytest.raises(HTTPException) as error:
        conversation_provider.get_conversation_provider()
    assert error.value.status_code == 503
    assert error.value.detail["code"] == "conversation_provider_unavailable"


def test_provider_capability_mismatch_fails_closed():
    provider = conversation_provider.QwenConversationProvider()
    with pytest.raises(HTTPException) as error:
        conversation_provider.validate_provider_capabilities(
            provider, frozenset({"audio_input"})
        )
    assert error.value.status_code == 503
    assert error.value.detail["code"] == "conversation_capability_unavailable"
    assert error.value.detail["missing_capabilities"] == ["audio_input"]


def test_model_request_rejects_invalid_message_contract():
    with pytest.raises(ValueError):
        conversation_provider.ModelRequest(messages=[{"role": "developer", "content": "x"}])


def test_model_request_marks_structured_output_as_required():
    request = conversation_provider.ModelRequest(
        messages=[{"role": "user", "content": "Return JSON"}],
        response_format="json",
    )
    assert "structured_output" in request.required_capabilities

    schema_request = conversation_provider.ModelRequest(
        messages=[{"role": "user", "content": "Return schema-constrained JSON"}],
        response_format={"type": "object", "properties": {"answer": {"type": "string"}}},
    )
    assert schema_request.required_capabilities == frozenset({"structured_output", "json_schema"})


def test_qwen_adapter_preserves_existing_audited_gateway_contract(monkeypatch):
    observed = {}

    monkeypatch.setenv("OLLAMA_MODEL", "qwen3.5:4b")

    def complete(messages, **kwargs):
        observed["messages"] = messages
        observed.update(kwargs)
        return "Grounded response"

    monkeypatch.setattr("app.services.qwen_gateway.qwen_chat", complete)
    request = conversation_provider.ModelRequest(
        messages=[{"role": "user", "content": "What is known?"}],
        requested_model="qwen3.5:4b",
        timeout_seconds=8,
        queue_timeout_seconds=1,
        options={"temperature": 0.2},
        audit_context={"request_id": "test-request"},
    )
    response = conversation_provider.QwenConversationProvider().complete(request)

    assert response.content == "Grounded response"
    assert response.provider == "qwen"
    assert response.model == "qwen3.5:4b"
    assert observed["timeout"] == 8
    assert observed["queue_timeout"] == 1
    assert observed["audit_context"] == {"request_id": "test-request"}
