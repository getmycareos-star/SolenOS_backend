from __future__ import annotations

import pytest
from fastapi import HTTPException

from app.services import conversation_provider


def test_registry_rejects_unknown_provider_without_fallback(monkeypatch):
    monkeypatch.setenv("SOLENOS_CONVERSATION_PROVIDER", "unregistered-provider")
    with pytest.raises(HTTPException) as error:
        conversation_provider.get_conversation_provider()
    assert error.value.status_code == 503
    assert error.value.detail["code"] == "conversation_provider_unavailable"


def test_registry_resolves_registered_anthropic_provider(monkeypatch):
    monkeypatch.setenv("SOLENOS_CONVERSATION_PROVIDER", "anthropic")
    provider = conversation_provider.get_conversation_provider()
    assert isinstance(provider, conversation_provider.AnthropicConversationProvider)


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


def test_openai_adapter_translates_messages_and_normalizes_usage(monkeypatch):
    import httpx

    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    monkeypatch.setenv("OPENAI_MODEL", "gpt-test")
    observed = {}

    def handler(request):
        observed["url"] = str(request.url)
        observed["headers"] = dict(request.headers)
        observed["body"] = __import__("json").loads(request.content)
        return httpx.Response(200, json={
            "model": "gpt-test",
            "choices": [{"message": {"content": "Answer"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 12, "completion_tokens": 7},
        })

    response = conversation_provider.OpenAIConversationProvider(
        transport=httpx.MockTransport(handler)
    ).complete(conversation_provider.ModelRequest(
        messages=[
            {"role": "system", "content": "SolenOS rules"},
            {"role": "user", "content": "Question"},
        ],
        options={"temperature": 0.1, "num_predict": 200},
    ))
    assert response.content == "Answer"
    assert response.provider == "openai"
    assert response.usage == {"input_tokens": 12, "output_tokens": 7}
    assert observed["body"]["model"] == "gpt-test"
    assert observed["headers"]["authorization"] == "Bearer test-key"


def test_anthropic_adapter_separates_system_and_conversation_messages(monkeypatch):
    import httpx

    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    monkeypatch.setenv("ANTHROPIC_MODEL", "claude-test")
    observed = {}

    def handler(request):
        observed["headers"] = dict(request.headers)
        observed["body"] = __import__("json").loads(request.content)
        return httpx.Response(200, json={
            "model": "claude-test",
            "content": [{"type": "text", "text": "Grounded answer"}],
            "stop_reason": "end_turn",
            "usage": {"input_tokens": 15, "output_tokens": 9},
        })

    response = conversation_provider.AnthropicConversationProvider(
        transport=httpx.MockTransport(handler)
    ).complete(conversation_provider.ModelRequest(
        messages=[
            {"role": "system", "content": "SolenOS identity"},
            {"role": "user", "content": "Question"},
        ],
        options={"temperature": 0.2, "num_predict": 250},
    ))
    assert response.content == "Grounded answer"
    assert response.provider == "anthropic"
    assert response.usage == {"input_tokens": 15, "output_tokens": 9}
    assert observed["body"]["system"] == "SolenOS identity"
    assert observed["body"]["messages"] == [{"role": "user", "content": "Question"}]
    assert observed["headers"]["x-api-key"] == "test-key"


def test_provider_http_failure_is_normalized_without_leaking_body(monkeypatch):
    import httpx

    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    monkeypatch.setenv("OPENAI_MODEL", "gpt-test")

    def handler(request):
        return httpx.Response(429, json={"error": {"message": "private provider detail"}})

    provider = conversation_provider.OpenAIConversationProvider(
        transport=httpx.MockTransport(handler)
    )
    with pytest.raises(HTTPException) as error:
        provider.complete(conversation_provider.ModelRequest(
            messages=[{"role": "user", "content": "Question"}]
        ))
    assert error.value.status_code == 503
    assert error.value.detail["code"] == "conversation_provider_rejected_request"
    assert "private provider detail" not in str(error.value.detail)


def test_provider_registry_has_three_explicit_adapters():
    assert isinstance(conversation_provider._REGISTRY.resolve("qwen"), conversation_provider.QwenConversationProvider)
    assert isinstance(conversation_provider._REGISTRY.resolve("openai"), conversation_provider.OpenAIConversationProvider)
    assert isinstance(conversation_provider._REGISTRY.resolve("anthropic"), conversation_provider.AnthropicConversationProvider)


def test_anthropic_and_openai_fail_closed_when_credentials_missing(monkeypatch):
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("OPENAI_MODEL", raising=False)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("ANTHROPIC_MODEL", raising=False)
    request = conversation_provider.ModelRequest(messages=[{"role": "user", "content": "Question"}])
    for provider in (
        conversation_provider.OpenAIConversationProvider(),
        conversation_provider.AnthropicConversationProvider(),
    ):
        with pytest.raises(HTTPException) as error:
            provider.complete(request)
        assert error.value.status_code == 503
        assert error.value.detail["code"] == "conversation_provider_not_configured"


def test_selected_provider_model_label_does_not_probe_qwen_configuration(monkeypatch):
    monkeypatch.setenv("SOLENOS_CONVERSATION_PROVIDER", "anthropic")
    monkeypatch.setenv("ANTHROPIC_MODEL", "claude-configured")
    monkeypatch.setattr(
        "app.services.qwen_gateway.get_ollama_config",
        lambda: (_ for _ in ()).throw(AssertionError("Qwen configuration must not be read")),
    )
    assert conversation_provider.get_conversation_model_label() == "claude-configured"


def test_provider_adapters_reject_tool_turns_instead_of_silently_dropping_them(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    monkeypatch.setenv("OPENAI_MODEL", "gpt-test")
    request = conversation_provider.ModelRequest(
        messages=[
            {"role": "user", "content": "Question"},
            {"role": "tool", "content": "untrusted tool result"},
        ]
    )
    with pytest.raises(HTTPException) as error:
        conversation_provider.OpenAIConversationProvider().complete(request)
    assert error.value.detail["code"] == "conversation_capability_unavailable"


def test_provider_capability_discovery_is_explicit_and_provider_specific():
    qwen = conversation_provider.discover_conversation_provider_capabilities("qwen")
    openai = conversation_provider.discover_conversation_provider_capabilities("openai")
    anthropic = conversation_provider.discover_conversation_provider_capabilities("anthropic")
    assert qwen["capabilities"]["json_schema"] is True
    assert openai["capabilities"]["structured_output"] is True
    assert openai["capabilities"]["json_schema"] is False
    assert anthropic["capabilities"]["structured_output"] is False
    assert anthropic["capabilities"]["audio_input"] is False
    assert qwen["solenos_policy_handling"] == "adapter"
    assert openai["solenos_policy_handling"] == "orchestrator"
    assert anthropic["solenos_policy_handling"] == "orchestrator"


def test_provider_policy_handling_is_an_explicit_contract_not_a_vendor_name_branch():
    assert conversation_provider.QwenConversationProvider().solenos_policy_handling == "adapter"
    assert conversation_provider.OpenAIConversationProvider().solenos_policy_handling == "orchestrator"
    assert conversation_provider.AnthropicConversationProvider().solenos_policy_handling == "orchestrator"


def test_model_request_rejects_non_positive_or_non_finite_timeouts():
    with pytest.raises(ValueError):
        conversation_provider.ModelRequest(
            messages=[{"role": "user", "content": "Question"}],
            timeout_seconds=0,
        )
    with pytest.raises(ValueError):
        conversation_provider.ModelRequest(
            messages=[{"role": "user", "content": "Question"}],
            queue_timeout_seconds=float("inf"),
        )



def test_model_request_enforces_message_count_content_and_model_label_bounds():
    with pytest.raises(ValueError, match="100 messages"):
        conversation_provider.ModelRequest(
            messages=[{"role": "user", "content": "x"}] * 101
        )
    with pytest.raises(ValueError, match="content size"):
        conversation_provider.ModelRequest(
            messages=[{"role": "user", "content": "x" * 64_001}]
        )
    with pytest.raises(ValueError, match="model label"):
        conversation_provider.ModelRequest(
            messages=[{"role": "user", "content": "x"}],
            requested_model="m" * 257,
        )



@pytest.mark.parametrize(
    ("provider_id", "policy_handling"),
    [
        ("qwen", "adapter"),
        ("openai", "orchestrator"),
        ("anthropic", "orchestrator"),
    ],
)
def test_all_providers_share_solenos_identity_and_response_validation(
    monkeypatch, provider_id, policy_handling,
):
    from app.services import conversation_orchestrator
    from app.services.conversation_provider import (
        ModelResponse,
        ProviderCapabilities,
    )
    from app.services.solenos_communication_contract import apply_solenos_system_contract

    observed = {}

    class StubProvider:
        capabilities = ProviderCapabilities()

        def __init__(self):
            self.provider_id = provider_id
            self.solenos_policy_handling = policy_handling

        def complete(self, request):
            messages = [dict(message) for message in request.messages]
            if self.solenos_policy_handling == "adapter":
                messages = apply_solenos_system_contract(messages)
            observed["messages"] = messages
            return ModelResponse(
                content="I'm the Care Assistant from SolenOS. I can help make sense of the care notes.",
                provider=self.provider_id,
                model=f"{self.provider_id}-test",
            )

    monkeypatch.setattr(
        conversation_orchestrator,
        "get_conversation_provider",
        lambda: StubProvider(),
    )
    result = conversation_orchestrator.execute_conversation_turn(
        messages=[
            {"role": "system", "content": "Keep the answer brief and natural."},
            {"role": "user", "content": "Who are you?"},
        ],
    )
    system_text = "\\n".join(
        message["content"] for message in observed["messages"] if message["role"] == "system"
    )
    assert result.content.startswith("I'm the Care Assistant from SolenOS.")
    assert "Never say LCR or Living Care Record to caregivers" in system_text
    assert "Do not expose technical language" in system_text
    assert result.provider == provider_id
