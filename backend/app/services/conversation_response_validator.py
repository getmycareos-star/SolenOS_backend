"""Deterministic validation for untrusted model output before Companion uses it."""
from __future__ import annotations

import json
import math
from typing import Any, Mapping

from fastapi import HTTPException

MAX_COMPANION_OUTPUT_CHARS = 32_000
MAX_JSON_DEPTH = 24
MAX_JSON_NODES = 20_000


class ProviderOutputValidationError(ValueError):
    """Raised when model output violates the requested response contract."""


def _fail(message: str) -> None:
    raise ProviderOutputValidationError(message)


def _json_depth_and_nodes(value: Any, *, depth: int = 0, counter: list[int] | None = None) -> None:
    if counter is None:
        counter = [0]
    counter[0] += 1
    if counter[0] > MAX_JSON_NODES or depth > MAX_JSON_DEPTH:
        _fail("Structured output exceeds the allowed complexity")
    if isinstance(value, dict):
        for key, child in value.items():
            if not isinstance(key, str):
                _fail("Structured output contains a non-text object key")
            _json_depth_and_nodes(child, depth=depth + 1, counter=counter)
    elif isinstance(value, list):
        for child in value:
            _json_depth_and_nodes(child, depth=depth + 1, counter=counter)
    elif isinstance(value, float) and not math.isfinite(value):
        _fail("Structured output contains a non-finite number")
    elif isinstance(value, int) and not isinstance(value, bool) and value.bit_length() > 1024:
        _fail("Structured output contains an oversized integer")


def _matches_type(value: Any, expected: str) -> bool:
    checks = {
        "object": isinstance(value, dict),
        "array": isinstance(value, list),
        "string": isinstance(value, str),
        "number": (
            isinstance(value, int) and not isinstance(value, bool) and value.bit_length() <= 1024
        ) or (
            isinstance(value, float) and math.isfinite(value)
        ),
        "integer": isinstance(value, int) and not isinstance(value, bool),
        "boolean": isinstance(value, bool),
        "null": value is None,
    }
    return checks.get(expected, False)


_SCHEMA_SUPPORTED_KEYWORDS = frozenset({
    "type", "enum", "required", "properties", "additionalProperties",
    "minProperties", "maxProperties", "items", "minItems", "maxItems",
    "minLength", "maxLength", "minimum", "maximum",
})
_SCHEMA_ANNOTATION_KEYWORDS = frozenset({"title", "description", "default", "examples"})
_SCHEMA_TYPES = frozenset({"object", "array", "string", "number", "integer", "boolean", "null"})


def _finite_schema_number(value: Any) -> bool:
    try:
        return math.isfinite(float(value))
    except (OverflowError, TypeError, ValueError):
        return False


def _validate_schema_definition(
    schema: Mapping[str, Any], path: str = "$schema", *, depth: int = 0,
) -> None:
    """Reject schema rules this validator cannot enforce instead of silently ignoring them."""
    if depth > MAX_JSON_DEPTH:
        _fail("The requested response schema is too deeply nested")
    if not isinstance(schema, Mapping):
        _fail("The requested response schema is invalid")
    unsupported = set(schema) - _SCHEMA_SUPPORTED_KEYWORDS - _SCHEMA_ANNOTATION_KEYWORDS
    if unsupported:
        _fail("The requested response schema contains unsupported constraints")
    expected = schema.get("type")
    if "type" in schema and (
        not isinstance(expected, str) or expected not in _SCHEMA_TYPES
    ):
        _fail("The requested response schema uses an unsupported type")
    constraint_groups = (
        ({"required", "properties", "additionalProperties", "minProperties", "maxProperties"}, "object"),
        ({"items", "minItems", "maxItems"}, "array"),
        ({"minLength", "maxLength"}, "string"),
        ({"minimum", "maximum"}, "number"),
    )
    for keywords, required_type in constraint_groups:
        if keywords.intersection(schema):
            compatible = (
                expected in {"number", "integer"}
                if required_type == "number"
                else expected == required_type
            )
            if not compatible:
                _fail("The requested response schema applies a constraint to the wrong type")
    if "enum" in schema and (
        not isinstance(schema["enum"], list) or not schema["enum"]
    ):
        _fail("The requested response schema has an invalid enum")
    if "required" in schema:
        required = schema["required"]
        if (
            not isinstance(required, list)
            or any(not isinstance(item, str) or not item for item in required)
            or len(required) != len(set(required))
        ):
            _fail("The requested response schema has an invalid required list")
    if "properties" in schema:
        properties = schema["properties"]
        if not isinstance(properties, Mapping) or any(
            not isinstance(key, str) or not isinstance(child, Mapping)
            for key, child in properties.items()
        ):
            _fail("The requested response schema has invalid properties")
        for key, child in properties.items():
            _validate_schema_definition(child, f"{path}.{key}", depth=depth + 1)
    if "items" in schema:
        items = schema["items"]
        if not isinstance(items, Mapping):
            _fail("The requested response schema has an invalid items rule")
        _validate_schema_definition(items, f"{path}[]", depth=depth + 1)
    if "additionalProperties" in schema and not isinstance(schema["additionalProperties"], bool):
        _fail("The requested response schema has an unsupported additional-properties rule")
    for name in ("minProperties", "maxProperties", "minItems", "maxItems", "minLength", "maxLength"):
        value = schema.get(name)
        if name in schema and (
            not isinstance(value, int) or isinstance(value, bool) or value < 0
        ):
            _fail("The requested response schema has an invalid size limit")
    for name in ("minimum", "maximum"):
        value = schema.get(name)
        if name in schema and (
            not isinstance(value, (int, float)) or isinstance(value, bool)
            or not _finite_schema_number(value)
        ):
            _fail("The requested response schema has an invalid numeric limit")
    for lower, upper in (
        ("minProperties", "maxProperties"), ("minItems", "maxItems"),
        ("minLength", "maxLength"), ("minimum", "maximum"),
    ):
        if lower in schema and upper in schema and schema[lower] > schema[upper]:
            _fail("The requested response schema has contradictory size limits")


def _validate_schema(value: Any, schema: Mapping[str, Any], path: str = "$") -> None:
    expected = schema.get("type")
    if isinstance(expected, str) and not _matches_type(value, expected):
        _fail(f"{path} does not match the required type")
    if "enum" in schema and value not in schema["enum"]:
        _fail(f"{path} is not an allowed value")
    if isinstance(value, dict):
        required = schema.get("required", [])
        if isinstance(required, list):
            missing = [key for key in required if isinstance(key, str) and key not in value]
            if missing:
                _fail(f"{path} is missing required fields")
        properties = schema.get("properties", {})
        if isinstance(properties, Mapping):
            for key, child in value.items():
                if key in properties and isinstance(properties[key], Mapping):
                    _validate_schema(child, properties[key], f"{path}.{key}")
                elif schema.get("additionalProperties") is False:
                    _fail(f"{path} contains an unexpected field")
        if isinstance(schema.get("minProperties"), int) and len(value) < schema["minProperties"]:
            _fail(f"{path} has too few fields")
        if isinstance(schema.get("maxProperties"), int) and len(value) > schema["maxProperties"]:
            _fail(f"{path} has too many fields")
    elif isinstance(value, list):
        item_schema = schema.get("items")
        if isinstance(item_schema, Mapping):
            for index, child in enumerate(value):
                _validate_schema(child, item_schema, f"{path}[{index}]")
        if isinstance(schema.get("minItems"), int) and len(value) < schema["minItems"]:
            _fail(f"{path} has too few items")
        if isinstance(schema.get("maxItems"), int) and len(value) > schema["maxItems"]:
            _fail(f"{path} has too many items")
    elif isinstance(value, str):
        if isinstance(schema.get("minLength"), int) and len(value) < schema["minLength"]:
            _fail(f"{path} is too short")
        if isinstance(schema.get("maxLength"), int) and len(value) > schema["maxLength"]:
            _fail(f"{path} is too long")
    elif isinstance(value, (int, float)) and not isinstance(value, bool):
        if isinstance(schema.get("minimum"), (int, float)) and value < schema["minimum"]:
            _fail(f"{path} is below the allowed minimum")
        if isinstance(schema.get("maximum"), (int, float)) and value > schema["maximum"]:
            _fail(f"{path} is above the allowed maximum")


def _reject_duplicate_object_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            _fail("Structured output contains a duplicate object key")
        result[key] = value
    return result


def _reject_nonstandard_constant(value: str) -> None:
    _fail("Structured output contains a non-standard JSON number")


def _requested_schema(response_format: dict | str | None) -> Mapping[str, Any] | None:
    if not isinstance(response_format, Mapping):
        return None
    nested = response_format.get("json_schema")
    if isinstance(nested, Mapping) and isinstance(nested.get("schema"), Mapping):
        return nested["schema"]
    schema = response_format.get("schema")
    if isinstance(schema, Mapping):
        return schema
    if any(key in response_format for key in ("type", "properties", "required", "items", "enum")):
        return response_format
    return None


def validate_provider_output(content: Any, *, response_format: dict | str | None = None) -> str:
    """Validate syntax and declared shape, not factual truth or clinical safety."""
    if not isinstance(content, str):
        raise HTTPException(status_code=502, detail={
            "code": "conversation_invalid_model_output",
            "message": "The response could not be prepared. Please try again.",
        })
    normalized = content.strip()
    if not normalized or len(normalized) > MAX_COMPANION_OUTPUT_CHARS or "\x00" in normalized:
        raise HTTPException(status_code=502, detail={
            "code": "conversation_invalid_model_output",
            "message": "The response could not be prepared. Please try again.",
        })
    if response_format is None:
        return normalized
    try:
        parsed = json.loads(
            normalized,
            object_pairs_hook=_reject_duplicate_object_keys,
            parse_constant=_reject_nonstandard_constant,
        )
        _json_depth_and_nodes(parsed)
        if isinstance(response_format, str) and response_format.casefold() in {"json_object", "json"}:
            if not isinstance(parsed, dict):
                _fail("The response must be a JSON object")
        schema = _requested_schema(response_format)
        if schema is not None:
            _validate_schema_definition(schema)
            _validate_schema(parsed, schema)
    except (json.JSONDecodeError, ProviderOutputValidationError, RecursionError, TypeError, ValueError) as exc:
        raise HTTPException(status_code=502, detail={
            "code": "conversation_structured_output_invalid",
            "message": "The response did not meet the format needed to answer safely. Please try again.",
        }) from exc
    return normalized



def validate_provider_response_envelope(response: Any, *, expected_provider: str, response_format: dict | str | None = None) -> dict[str, Any]:
    """Validate the normalized provider envelope before orchestration consumes it."""
    provider = getattr(response, "provider", None)
    model = getattr(response, "model", None)
    usage = getattr(response, "usage", None)
    finish_reason = getattr(response, "finish_reason", None)
    if provider != expected_provider or not isinstance(model, str) or not model.strip() or len(model) > 256:
        raise HTTPException(status_code=502, detail={
            "code": "conversation_invalid_provider_envelope",
            "message": "The response could not be prepared. Please try again.",
        })
    if not isinstance(usage, Mapping):
        raise HTTPException(status_code=502, detail={
            "code": "conversation_invalid_provider_envelope",
            "message": "The response could not be prepared. Please try again.",
        })
    normalized_usage: dict[str, int] = {}
    for key, value in usage.items():
        if (
            not isinstance(key, str) or not key or len(key) > 64
            or not isinstance(value, int) or isinstance(value, bool) or value < 0
        ):
            raise HTTPException(status_code=502, detail={
                "code": "conversation_invalid_provider_envelope",
                "message": "The response could not be prepared. Please try again.",
            })
        normalized_usage[key] = value
    if finish_reason is not None and (not isinstance(finish_reason, str) or len(finish_reason) > 128):
        raise HTTPException(status_code=502, detail={
            "code": "conversation_invalid_provider_envelope",
            "message": "The response could not be prepared. Please try again.",
        })
    content = validate_provider_output(
        getattr(response, "content", None),
        response_format=response_format,
    )
    return {
        "content": content,
        "provider": provider,
        "model": model.strip(),
        "usage": normalized_usage,
        "finish_reason": finish_reason,
    }
