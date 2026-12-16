"""SolenOS-owned, provider-neutral boundary for synchronous Companion inference.

This module owns provider selection and capability checks. Provider adapters own only
transport translation; they do not own dialogue policy, context, permissions, or LCR writes.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import Any, Mapping, Protocol

from fastapi import HTTPException


@dataclass(frozen=True)
class ProviderCapabilities:
    structured_output: bool = False
    json_schema: bool = False
    tool_calling: bool = False
    streaming: bool = False
    vision: bool = False
    audio_input: bool = False
    audio_output: bool = False


@dataclass(frozen=True)
class ModelRequest:
    messages: tuple[Mapping[str, Any], ...] | list[Mapping[str, Any]]
    requested_model: str | None = None
    timeout_seconds: float | None = None
    queue_timeout_seconds: float | None = None
    response_format: dict | str | None = None
    options: Mapping[str, Any] = field(default_factory=dict)
    audit_context: Mapping[str, Any] = field(default_factory=dict)
    required_capabilities: frozenset[str] = frozenset()

    def __post_init__(self) -> None:
        if not self.messages:
            raise ValueError("A model request requires at least one message")
        for message in self.messages:
            if not isinstance(message, Mapping):
                raise ValueError("Model messages must be mappings")
            if message.get("role") not in {"system", "user", "assistant", "tool"}:
                raise ValueError("Model message role is not supported")
            if not isinstance(message.get("content"), str):
                raise ValueError("Model message content must be text")
        if self.response_format is not None and "structured_output" not in self.required_capabilities:
            object.__setattr__(
                self, "required_capabilities",
                self.required_capabilities | frozenset({"structured_output"}),
            )


@dataclass(frozen=True)
class ModelResponse:
    content: str
    provider: str
    model: str
    usage: Mapping[str, int] = field(default_factory=dict)
    finish_reason: str | None = None


class ConversationModelProvider(Protocol):
    provider_id: str
    capabilities: ProviderCapabilities

    def complete(self, request: ModelRequest) -> ModelResponse:
        """Complete one bounded request or raise a normalized provider error."""


_CAPABILITY_FIELDS = {
    "structured_output": "structured_output",
    "json_schema": "json_schema",
    "tool_calling": "tool_calling",
    "streaming": "streaming",
    "vision": "vision",
    "audio_input": "audio_input",
    "audio_output": "audio_output",
}


def validate_provider_capabilities(
    provider: ConversationModelProvider, required: frozenset[str]
) -> None:
    unknown = required - _CAPABILITY_FIELDS.keys()
    if unknown:
        raise HTTPException(
            status_code=503,
            detail={
                "code": "conversation_capability_unknown",
                "message": "SolenOS cannot safely establish a required model capability.",
            },
        )
    missing = [
        name for name in sorted(required)
        if not getattr(provider.capabilities, _CAPABILITY_FIELDS[name], False)
    ]
    if missing:
        raise HTTPException(
            status_code=503,
            detail={
                "code": "conversation_capability_unavailable",
                "message": "The selected AI service cannot perform a required operation. No substitute operation was attempted.",
                "missing_capabilities": missing,
                "provider": provider.provider_id,
            },
        )


class ProviderRegistry:
    def __init__(self) -> None:
        self._providers: dict[str, ConversationModelProvider] = {}

    def register(self, provider: ConversationModelProvider) -> None:
        key = provider.provider_id.strip().casefold()
        if not key or key in self._providers:
            raise ValueError("Provider identifiers must be unique and non-empty")
        self._providers[key] = provider

    def resolve(self, provider_id: str) -> ConversationModelProvider:
        provider = self._providers.get(provider_id.strip().casefold())
        if provider is None:
            raise HTTPException(
                status_code=503,
                detail={
                    "code": "conversation_provider_unavailable",
                    "message": "The configured AI service is unavailable or not installed. SolenOS did not silently switch providers.",
                },
            )
        return provider


class QwenConversationProvider:
    """Adapter to the existing audited Qwen gateway; no dialogue policy lives here."""

    provider_id = "qwen"
    capabilities = ProviderCapabilities(
        structured_output=True,
        json_schema=True,
        tool_calling=False,
        streaming=False,
        vision=False,
        audio_input=False,
        audio_output=False,
    )

    def complete(self, request: ModelRequest) -> ModelResponse:
        from app.services.qwen_gateway import get_ollama_config, qwen_chat

        _, configured_model, _ = get_ollama_config()
        if request.requested_model and request.requested_model != configured_model:
            raise HTTPException(
                status_code=503,
                detail={
                    "code": "conversation_model_configuration_changed",
                    "message": "The selected AI model changed during this request. No response was generated.",
                },
            )
        raw = qwen_chat(
            [dict(message) for message in request.messages],
            timeout=request.timeout_seconds,
            queue_timeout=request.queue_timeout_seconds,
            response_format=request.response_format,
            options=dict(request.options),
            audit_context=dict(request.audit_context),
        )
        if not isinstance(raw, str) or not raw.strip():
            raise HTTPException(
                status_code=503,
                detail={
                    "code": "conversation_provider_empty_response",
                    "message": "The AI service did not return a usable response.",
                },
            )
        return ModelResponse(content=raw, provider=self.provider_id, model=configured_model)


_REGISTRY = ProviderRegistry()
_REGISTRY.register(QwenConversationProvider())


def get_conversation_provider() -> ConversationModelProvider:
    """Resolve only an explicitly registered provider; never silently fall back."""
    provider_id = os.getenv("SOLENOS_CONVERSATION_PROVIDER", "qwen").strip().casefold()
    return _REGISTRY.resolve(provider_id)


def complete_conversation_request(request: ModelRequest) -> ModelResponse:
    provider = get_conversation_provider()
    validate_provider_capabilities(provider, request.required_capabilities)
    return provider.complete(request)
