"""SolenOS-owned, provider-neutral boundary for synchronous Companion inference.

This module owns provider selection and capability checks. Provider adapters own only
transport translation; they do not own dialogue policy, context, permissions, or LCR writes.
"""
from __future__ import annotations

import math
import os
from dataclasses import asdict, dataclass, field
from typing import Any, Literal, Mapping, Protocol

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
        if len(self.messages) > 100:
            raise ValueError("A model request cannot contain more than 100 messages")
        if self.requested_model is not None and (
            not isinstance(self.requested_model, str)
            or not self.requested_model.strip()
            or len(self.requested_model) > 256
        ):
            raise ValueError("requested_model must be a non-empty model label of at most 256 characters")
        total_message_chars = 0
        for label, value in (
            ("timeout_seconds", self.timeout_seconds),
            ("queue_timeout_seconds", self.queue_timeout_seconds),
        ):
            if value is not None and (
                not isinstance(value, (int, float))
                or not math.isfinite(float(value))
                or float(value) <= 0
            ):
                raise ValueError(f"{label} must be a positive finite number")
        for message in self.messages:
            if not isinstance(message, Mapping):
                raise ValueError("Model messages must be mappings")
            if message.get("role") not in {"system", "user", "assistant", "tool"}:
                raise ValueError("Model message role is not supported")
            content = message.get("content")
            if not isinstance(content, str):
                raise ValueError("Model message content must be text")
            if len(content) > 64_000:
                raise ValueError("A model message exceeds the allowed content size")
            total_message_chars += len(content)
            if total_message_chars > 200_000:
                raise ValueError("A model request exceeds the allowed total content size")
        inferred = set(self.required_capabilities)
        if any(message.get("role") == "tool" for message in self.messages):
            inferred.add("tool_calling")
        if self.response_format is not None:
            inferred.add("structured_output")
        if isinstance(self.response_format, dict):
            inferred.add("json_schema")
        if inferred != set(self.required_capabilities):
            object.__setattr__(self, "required_capabilities", frozenset(inferred))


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
    solenos_policy_handling: Literal["adapter", "orchestrator"]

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
    solenos_policy_handling = "adapter"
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

        # Keep configuration validation and its durable failure receipt inside
        # the existing gateway. A second preflight here would bypass that audit
        # path when Ollama configuration is missing or invalid.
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
        try:
            _, configured_model, _ = get_ollama_config()
        except Exception:
            configured_model = request.requested_model or os.getenv("OLLAMA_MODEL", "qwen3.5:4b").strip()
        return ModelResponse(content=raw, provider=self.provider_id, model=configured_model)




class _HTTPModelProvider:
    """Shared bounded HTTP transport and normalized error handling."""

    def __init__(self, *, transport: Any = None) -> None:
        self._transport = transport

    def _post_json(
        self, url: str, *, headers: Mapping[str, str], payload: Mapping[str, Any],
        timeout_seconds: float | None,
    ) -> Mapping[str, Any]:
        import httpx

        timeout = httpx.Timeout(timeout_seconds or 45.0, connect=min(timeout_seconds or 45.0, 10.0))
        try:
            with httpx.Client(timeout=timeout, transport=self._transport) as client:
                response = client.post(url, headers=dict(headers), json=dict(payload))
                response.raise_for_status()
                data = response.json()
        except httpx.TimeoutException as exc:
            raise HTTPException(
                status_code=503,
                detail={"code": "conversation_provider_timeout", "message": "The selected AI service did not respond in time."},
            ) from exc
        except httpx.HTTPStatusError as exc:
            status = exc.response.status_code
            safe_status = 503 if status in {408, 409, 425, 429} or status >= 500 else 502
            raise HTTPException(
                status_code=safe_status,
                detail={
                    "code": "conversation_provider_rejected_request",
                    "message": "The selected AI service could not complete this request.",
                    "provider_status": status,
                },
            ) from exc
        except (httpx.HTTPError, ValueError) as exc:
            raise HTTPException(
                status_code=503,
                detail={"code": "conversation_provider_transport_error", "message": "The selected AI service is temporarily unavailable."},
            ) from exc
        if not isinstance(data, Mapping):
            raise HTTPException(
                status_code=502,
                detail={"code": "conversation_provider_malformed_response", "message": "The selected AI service returned an invalid response."},
            )
        return data


def _provider_usage(value: Any) -> dict[str, int]:
    if not isinstance(value, Mapping):
        return {}
    normalized: dict[str, int] = {}
    for source, target in (
        ("prompt_tokens", "input_tokens"),
        ("completion_tokens", "output_tokens"),
        ("input_tokens", "input_tokens"),
        ("output_tokens", "output_tokens"),
    ):
        raw = value.get(source)
        if isinstance(raw, int) and raw >= 0:
            normalized[target] = raw
    return normalized


class OpenAIConversationProvider(_HTTPModelProvider):
    """OpenAI Chat Completions adapter; no SolenOS dialogue policy is hosted here."""

    provider_id = "openai"
    solenos_policy_handling = "orchestrator"
    capabilities = ProviderCapabilities(
        structured_output=True,
        json_schema=False,
        tool_calling=False,
        streaming=False,
    )

    def complete(self, request: ModelRequest) -> ModelResponse:
        api_key = os.getenv("OPENAI_API_KEY", "").strip()
        model = os.getenv("OPENAI_MODEL", "").strip()
        if not api_key or not model:
            raise HTTPException(
                status_code=503,
                detail={"code": "conversation_provider_not_configured", "message": "The selected AI service is not configured."},
            )
        if any(message.get("role") == "tool" for message in request.messages):
            raise HTTPException(
                status_code=503,
                detail={"code": "conversation_capability_unavailable", "message": "This provider adapter does not support tool-result turns.", "missing_capabilities": ["tool_calling"], "provider": self.provider_id},
            )
        payload: dict[str, Any] = {
            "model": model,
            "messages": [dict(message) for message in request.messages],
            "temperature": request.options.get("temperature", 0.2),
            "max_completion_tokens": request.options.get("num_predict", 700),
        }
        if request.response_format is not None:
            if not isinstance(request.response_format, str) or request.response_format not in {"json", "json_object"}:
                raise HTTPException(
                    status_code=503,
                    detail={"code": "conversation_capability_unavailable", "message": "This OpenAI adapter currently supports JSON-object mode, not arbitrary JSON Schema output.", "missing_capabilities": ["json_schema"], "provider": self.provider_id},
                )
            payload["response_format"] = {"type": "json_object"}
        data = self._post_json(
            os.getenv("OPENAI_BASE_URL", "https://api.openai.com/v1").rstrip("/") + "/chat/completions",
            headers={"Authorization": "Bearer " + api_key, "Content-Type": "application/json"},
            payload=payload,
            timeout_seconds=request.timeout_seconds,
        )
        choices = data.get("choices")
        choice = choices[0] if isinstance(choices, list) and choices else None
        message = choice.get("message") if isinstance(choice, Mapping) else None
        content = message.get("content") if isinstance(message, Mapping) else None
        if not isinstance(content, str) or not content.strip():
            raise HTTPException(
                status_code=502,
                detail={"code": "conversation_provider_empty_response", "message": "The selected AI service returned no usable text."},
            )
        return ModelResponse(
            content=content,
            provider=self.provider_id,
            model=str(data.get("model") or model),
            usage=_provider_usage(data.get("usage")),
            finish_reason=str(choice.get("finish_reason")) if isinstance(choice, Mapping) and choice.get("finish_reason") else None,
        )


class AnthropicConversationProvider(_HTTPModelProvider):
    """Anthropic Messages adapter; provider-specific system/message mapping stays here."""

    provider_id = "anthropic"
    solenos_policy_handling = "orchestrator"
    capabilities = ProviderCapabilities(
        structured_output=False,
        json_schema=False,
        tool_calling=False,
        streaming=False,
    )

    def complete(self, request: ModelRequest) -> ModelResponse:
        api_key = os.getenv("ANTHROPIC_API_KEY", "").strip()
        model = os.getenv("ANTHROPIC_MODEL", "").strip()
        if not api_key or not model:
            raise HTTPException(
                status_code=503,
                detail={"code": "conversation_provider_not_configured", "message": "The selected AI service is not configured."},
            )
        if any(message.get("role") == "tool" for message in request.messages):
            raise HTTPException(
                status_code=503,
                detail={"code": "conversation_capability_unavailable", "message": "This provider adapter does not support tool-result turns.", "missing_capabilities": ["tool_calling"], "provider": self.provider_id},
            )
        system_parts = [
            str(message["content"])
            for message in request.messages
            if message.get("role") == "system"
        ]
        messages = [
            {"role": message["role"], "content": message["content"]}
            for message in request.messages
            if message.get("role") in {"user", "assistant"}
        ]
        if not messages:
            raise ValueError("Anthropic requires at least one user or assistant message")
        payload: dict[str, Any] = {
            "model": model,
            "max_tokens": int(request.options.get("num_predict", 700)),
            "messages": messages,
        }
        if system_parts:
            payload["system"] = "\n\n".join(system_parts)
        if "temperature" in request.options:
            payload["temperature"] = request.options["temperature"]
        if request.response_format is not None:
            raise HTTPException(
                status_code=503,
                detail={"code": "conversation_capability_unavailable", "message": "This Anthropic adapter does not advertise guaranteed structured-output support.", "missing_capabilities": ["structured_output"], "provider": self.provider_id},
            )
        data = self._post_json(
            os.getenv("ANTHROPIC_BASE_URL", "https://api.anthropic.com").rstrip("/") + "/v1/messages",
            headers={
                "x-api-key": api_key,
                "anthropic-version": os.getenv("ANTHROPIC_API_VERSION", "2023-06-01"),
                "Content-Type": "application/json",
            },
            payload=payload,
            timeout_seconds=request.timeout_seconds,
        )
        blocks = data.get("content")
        text_blocks = [
            block.get("text") for block in blocks
            if isinstance(block, Mapping) and block.get("type") == "text" and isinstance(block.get("text"), str)
        ] if isinstance(blocks, list) else []
        content = "\n".join(text_blocks).strip()
        if not content:
            raise HTTPException(
                status_code=502,
                detail={"code": "conversation_provider_empty_response", "message": "The selected AI service returned no usable text."},
            )
        return ModelResponse(
            content=content,
            provider=self.provider_id,
            model=str(data.get("model") or model),
            usage=_provider_usage(data.get("usage")),
            finish_reason=str(data.get("stop_reason")) if data.get("stop_reason") else None,
        )

_REGISTRY = ProviderRegistry()
_REGISTRY.register(QwenConversationProvider())
_REGISTRY.register(OpenAIConversationProvider())
_REGISTRY.register(AnthropicConversationProvider())


def get_conversation_model_label(provider: ConversationModelProvider | None = None) -> str:
    """Return a safe diagnostic model label without probing another provider."""
    selected = provider or get_conversation_provider()
    env_name = {
        "qwen": "OLLAMA_MODEL",
        "openai": "OPENAI_MODEL",
        "anthropic": "ANTHROPIC_MODEL",
    }.get(selected.provider_id)
    configured = os.getenv(env_name, "").strip() if env_name else ""
    return configured or f"{selected.provider_id}:unconfigured"


def get_conversation_provider() -> ConversationModelProvider:
    """Resolve only an explicitly registered provider; never silently fall back."""
    provider_id = os.getenv("SOLENOS_CONVERSATION_PROVIDER", "qwen").strip().casefold()
    return _REGISTRY.resolve(provider_id)


def discover_conversation_provider_capabilities(
    provider_id: str | None = None,
) -> dict[str, Any]:
    """Return the selected/explicit adapter's declared capability contract."""
    provider = (
        get_conversation_provider()
        if provider_id is None
        else _REGISTRY.resolve(provider_id)
    )
    return {
        "provider": provider.provider_id,
        "solenos_policy_handling": provider.solenos_policy_handling,
        "capabilities": asdict(provider.capabilities),
    }


def complete_conversation_request(request: ModelRequest) -> ModelResponse:
    provider = get_conversation_provider()
    validate_provider_capabilities(provider, request.required_capabilities)
    return provider.complete(request)
