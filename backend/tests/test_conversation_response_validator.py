from __future__ import annotations

import pytest
from fastapi import HTTPException

from app.services.conversation_response_validator import (
    validate_provider_output,
    validate_provider_response_envelope,
)


def test_plain_response_is_trimmed_and_bounded():
    assert validate_provider_output("  Hello.  ") == "Hello."
    with pytest.raises(HTTPException):
        validate_provider_output(" ")


def test_json_object_mode_rejects_non_object_and_malformed_json():
    assert validate_provider_output('{"ok": true}', response_format="json_object") == '{"ok": true}'
    for candidate in ("[]", "not json", '{"unfinished":'):
        with pytest.raises(HTTPException):
            validate_provider_output(candidate, response_format="json_object")


def test_json_schema_checks_required_fields_and_nested_types():
    schema = {
        "type": "object",
        "required": ["status", "items"],
        "additionalProperties": False,
        "properties": {
            "status": {"type": "string", "enum": ["known", "unknown"]},
            "items": {
                "type": "array",
                "items": {
                    "type": "object",
                    "required": ["source"],
                    "properties": {"source": {"type": "string", "minLength": 1}},
                },
            },
        },
    }
    assert validate_provider_output(
        '{"status":"known","items":[{"source":"care record"}]}',
        response_format={"schema": schema},
    )
    for candidate in (
        '{"status":"maybe","items":[]}',
        '{"status":"known","items":[{"source":2}]}',
        '{"status":"known","items":[],"extra":true}',
    ):
        with pytest.raises(HTTPException):
            validate_provider_output(candidate, response_format={"schema": schema})


def test_json_rejects_excessive_nesting_and_non_finite_values():
    with pytest.raises(HTTPException):
        validate_provider_output('{"x": NaN}', response_format="json_object")
    nested = '{"x":' + "[" * 30 + "0" + "]" * 30 + '}'
    with pytest.raises(HTTPException):
        validate_provider_output(nested, response_format="json_object")


def test_direct_json_schema_response_format_is_enforced():
    schema = {
        "type": "object",
        "required": ["answer"],
        "properties": {"answer": {"type": "string"}},
    }
    assert validate_provider_output('{"answer":"hello"}', response_format=schema)
    with pytest.raises(HTTPException):
        validate_provider_output('{"answer":3}', response_format=schema)



def test_provider_envelope_rejects_mismatched_identity_and_invalid_usage():
    from types import SimpleNamespace

    good = SimpleNamespace(
        provider="openai",
        model="gpt-test",
        content="Answer",
        usage={"input_tokens": 10, "output_tokens": 3},
        finish_reason="stop",
    )
    assert validate_provider_response_envelope(good, expected_provider="openai")["usage"] == {
        "input_tokens": 10,
        "output_tokens": 3,
    }
    wrong_provider = SimpleNamespace(**{**good.__dict__, "provider": "anthropic"})
    with pytest.raises(HTTPException):
        validate_provider_response_envelope(wrong_provider, expected_provider="openai")
    bad_usage = SimpleNamespace(**{**good.__dict__, "usage": {"input_tokens": True}})
    with pytest.raises(HTTPException):
        validate_provider_response_envelope(bad_usage, expected_provider="openai")
