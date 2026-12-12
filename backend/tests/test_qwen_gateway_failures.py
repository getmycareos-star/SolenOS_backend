import asyncio
import inspect
import io
import http.client
import json
import urllib.error

import pytest
from fastapi import HTTPException

from app.services import qwen_gateway


class FakeResponse:
    def __init__(self, payload: bytes):
        self.payload = payload

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def read(self):
        return self.payload


def configure_gateway(monkeypatch):
    monkeypatch.setattr(qwen_gateway, "get_ollama_config", lambda: ("http://ollama.internal", "qwen-test", 2.0))
    # Unit tests isolate transport behaviour; PostgreSQL persistence is covered
    # by the dedicated PostgreSQL integration test.
    monkeypatch.setattr(qwen_gateway, "_persist_inference_metric", lambda _metric: True)
    monkeypatch.setattr(qwen_gateway, "_complete_inference_metric", lambda *args, **kwargs: True)


def test_qwen_inference_queue_uses_bounded_wait_by_default(monkeypatch):
    monkeypatch.delenv("QWEN_INFERENCE_QUEUE_TIMEOUT_SECONDS", raising=False)

    assert qwen_gateway._configured_inference_queue_timeout() == 30.0


@pytest.mark.parametrize(
    ("requested", "expected"),
    [
        (None, 30.0),
        (2.5, 2.5),
        (0, 0.0),
        (-1, 0.0),
        (90, 30.0),
        (float("inf"), 30.0),
        ("not-a-number", 30.0),
    ],
)
def test_per_workflow_inference_queue_deadline_is_finite_and_capped(requested, expected):
    assert qwen_gateway._resolve_inference_queue_timeout(requested) == expected


def test_qwen_chat_uses_per_workflow_queue_deadline(monkeypatch):
    configure_gateway(monkeypatch)
    seen = {}

    class CapturingSemaphore:
        def acquire(self, timeout):
            seen["queue_timeout"] = timeout
            return True

        def release(self):
            pass

    monkeypatch.setattr(qwen_gateway, "_INFERENCE_SEMAPHORE", CapturingSemaphore())
    monkeypatch.setattr(
        qwen_gateway.urllib.request,
        "urlopen",
        lambda *args, **kwargs: FakeResponse(json.dumps({
            "message": {"role": "assistant", "content": "Grounded test response."},
            "done": True,
            "done_reason": "stop",
        }).encode("utf-8")),
    )

    result = qwen_gateway.qwen_chat(
        [{"role": "user", "content": "Use synthetic evidence."}],
        timeout=1.0,
        queue_timeout=2.5,
    )

    assert result == "Grounded test response."
    assert seen["queue_timeout"] == 2.5


def test_qwen_gateway_fails_closed_before_model_request_when_audit_start_cannot_persist(monkeypatch):
    configure_gateway(monkeypatch)
    monkeypatch.setattr(qwen_gateway, "_persist_inference_metric", lambda _metric: False)

    def unexpected_request(*args, **kwargs):
        raise AssertionError("Qwen must not be called without a durable invocation-start receipt")

    monkeypatch.setattr(qwen_gateway.urllib.request, "urlopen", unexpected_request)
    with pytest.raises(HTTPException) as error:
        qwen_gateway.qwen_chat([{"role": "user", "content": "Use synthetic evidence."}])

    assert error.value.status_code == 503
    assert error.value.detail["code"] == "inference_audit_unavailable"


def test_qwen_gateway_withholds_successful_model_text_when_audit_finalization_fails(monkeypatch):
    configure_gateway(monkeypatch)
    monkeypatch.setattr(qwen_gateway, "_complete_inference_metric", lambda *args, **kwargs: False)
    monkeypatch.setattr(
        qwen_gateway.urllib.request,
        "urlopen",
        lambda *args, **kwargs: FakeResponse(json.dumps({
            "message": {"role": "assistant", "content": "A plausible but unrecorded answer."},
            "done": True,
            "done_reason": "stop",
        }).encode("utf-8")),
    )

    with pytest.raises(HTTPException) as error:
        qwen_gateway.qwen_chat([{"role": "user", "content": "Use synthetic evidence."}])

    assert error.value.status_code == 503
    assert error.value.detail["code"] == "inference_audit_unavailable"
    assert "No answer was delivered" in error.value.detail["message"]


def test_qwen_inference_audit_metadata_hashes_content_without_persisting_it():
    source_text = "SYNTHETIC_PRIVATE_CONTEXT_2e91"
    metadata = qwen_gateway._inference_audit_metadata([
        {"role": "system", "content": "SOLENOS_WORKFLOW_ID: companion. Contract."},
        {"role": "user", "content": source_text},
    ])

    assert metadata["workflow_id"] == "companion"
    assert metadata["operating_contract_version"] == qwen_gateway.SOLENOS_OPERATING_CONTRACT_VERSION
    assert metadata["prompt_token_estimate_method"] == "utf8_bytes_div_3_plus_message_framing"
    assert len(metadata["system_prompt_sha256"]) == 64
    assert metadata["prompt_template_version"] == "sha256:" + metadata["system_prompt_sha256"]
    assert len(metadata["request_context_sha256"]) == 64
    assert source_text not in json.dumps(metadata)


def test_qwen_inference_audit_metadata_preserves_only_trusted_source_references():
    metadata = qwen_gateway._inference_audit_metadata(
        [
            {"role": "system", "content": "SOLENOS_WORKFLOW_ID: companion."},
            {"role": "user", "content": "PRIVATE_SOURCE_TEXT_NOT_FOR_AUDIT"},
        ],
        audit_context={
            "request_id": "request-123",
            "person_id": "person-123",
            "caregiver_id": "caregiver-123",
            "conversation_session_id": "session-123",
            "source_event_ids": ["event-1", "event-1", "", None],
            "source_evidence_ids": ["evidence-1"],
            "source_handoff_ids": ["handoff-1"],
            "source_notification_ids": ["notification-1"],
            "source_contradiction_ids": ["conflict-1", "conflict-1"],
            "source_refs": ["appointments:visit-1", "care_events:event-2"],
            "retrieval_coverage": {
                "status": "partial_or_unknown",
                "answer_restriction": "do_not_infer_absence",
                "retrieval_scan_complete": False,
                "retrieval_projection_complete": False,
                "page_limit_reached": True,
                "context_truncated": False,
                "prompt_context_complete": True,
                "missing_required_sources": ["appointments", "care_events", None, {"secret": "discard"}],
                "missing_optional_sources": ["documents"],
                "failed_sources": ["care_assertions"],
                "more_available_sources": ["care_events"],
                "selection_truncated_sources": ["evidence"],
                "untrusted_extra": "must not be retained",
            },
            "source_text": "must not be retained",
        },
    )

    assert metadata["request_id"] == "request-123"
    assert metadata["person_id"] == "person-123"
    assert metadata["caregiver_id"] == "caregiver-123"
    assert metadata["source_references"] == {
        "source_event_ids": ["event-1"],
        "source_evidence_ids": ["evidence-1"],
        "source_handoff_ids": ["handoff-1"],
        "source_notification_ids": ["notification-1"],
        "source_contradiction_ids": ["conflict-1"],
    }
    assert metadata["source_refs"] == ["appointments:visit-1", "care_events:event-2"]
    assert metadata["retrieval_coverage"] == {
        "status": "partial_or_unknown",
        "answer_restriction": "do_not_infer_absence",
        "retrieval_scan_complete": False,
        "retrieval_projection_complete": False,
        "page_limit_reached": True,
        "context_truncated": False,
        "prompt_context_complete": True,
        "missing_required_sources": ["appointments", "care_events"],
        "missing_optional_sources": ["documents"],
        "failed_sources": ["care_assertions"],
        "more_available_sources": ["care_events"],
        "selection_truncated_sources": ["evidence"],
    }
    assert "untrusted_extra" not in metadata["retrieval_coverage"]
    serialized = json.dumps(metadata)
    assert "PRIVATE_SOURCE_TEXT_NOT_FOR_AUDIT" not in serialized
    assert "must not be retained" not in serialized


def test_qwen_gateway_classifies_missing_model_separately(monkeypatch):
    configure_gateway(monkeypatch)
    attempts = {"count": 0}

    def missing_model(*args, **kwargs):
        attempts["count"] += 1
        raise urllib.error.HTTPError(
            "http://ollama.internal/api/chat",
            404,
            "Not Found",
            {},
            io.BytesIO(b'{"error":"model qwen-test not found"}'),
        )

    monkeypatch.setattr(qwen_gateway.urllib.request, "urlopen", missing_model)
    with pytest.raises(HTTPException) as error:
        qwen_gateway.qwen_chat([{"role": "user", "content": "hi"}])
    assert error.value.status_code == 503
    assert error.value.detail["code"] == "model_not_installed"
    assert error.value.detail["reason"] == "configured_model_missing"
    assert attempts["count"] == 1, "a missing model must not be retried"


def test_qwen_gateway_retries_one_transient_upstream_http_failure(monkeypatch):
    configure_gateway(monkeypatch)
    monkeypatch.setattr(qwen_gateway.time, "sleep", lambda _seconds: None)
    attempts = {"count": 0}

    def transient_then_success(*args, **kwargs):
        attempts["count"] += 1
        if attempts["count"] == 1:
            raise urllib.error.HTTPError(
                "http://ollama.internal/api/chat",
                503,
                "Service Unavailable",
                {"Retry-After": "0"},
                io.BytesIO(b'{"error":"model is loading"}'),
            )
        return FakeResponse(json.dumps({"message": {"content": "Recovered response."}}).encode())

    monkeypatch.setattr(qwen_gateway.urllib.request, "urlopen", transient_then_success)
    assert qwen_gateway.qwen_chat([{"role": "user", "content": "hi"}]) == "Recovered response."
    assert attempts["count"] == 2


def test_qwen_gateway_distinguishes_connection_failure(monkeypatch):
    configure_gateway(monkeypatch)
    monkeypatch.setattr(
        qwen_gateway.urllib.request,
        "urlopen",
        lambda *args, **kwargs: (_ for _ in ()).throw(urllib.error.URLError("connection refused")),
    )
    with pytest.raises(HTTPException) as error:
        qwen_gateway.qwen_chat([{"role": "user", "content": "hi"}])
    assert error.value.status_code == 503
    assert error.value.detail["code"] == "runtime_unreachable"

def test_qwen_gateway_retries_connection_refused_during_model_cold_start(monkeypatch):
    configure_gateway(monkeypatch)
    monkeypatch.setenv("OLLAMA_STARTUP_RETRY_SECONDS", "5")
    monkeypatch.setattr(qwen_gateway.time, "sleep", lambda _seconds: None)
    attempts = {"count": 0}

    def start_after_first_attempt(*args, **kwargs):
        attempts["count"] += 1
        if attempts["count"] == 1:
            raise urllib.error.URLError(ConnectionRefusedError(111, "connection refused"))
        return FakeResponse(json.dumps({"message": {"content": "Model is ready."}}).encode())

    monkeypatch.setattr(qwen_gateway.urllib.request, "urlopen", start_after_first_attempt)
    assert qwen_gateway.qwen_chat([{"role": "user", "content": "hi"}]) == "Model is ready."
    assert attempts["count"] == 2


def test_qwen_gateway_retries_remote_disconnect_during_model_cold_start(monkeypatch):
    from http.client import RemoteDisconnected

    configure_gateway(monkeypatch)
    monkeypatch.setenv("OLLAMA_STARTUP_RETRY_SECONDS", "5")
    monkeypatch.setattr(qwen_gateway.time, "sleep", lambda _seconds: None)
    attempts = {"count": 0}

    def start_after_first_attempt(*args, **kwargs):
        attempts["count"] += 1
        if attempts["count"] == 1:
            raise urllib.error.URLError(RemoteDisconnected("connection closed during model startup"))
        return FakeResponse(json.dumps({"message": {"content": "Model is ready."}}).encode())

    monkeypatch.setattr(qwen_gateway.urllib.request, "urlopen", start_after_first_attempt)
    assert qwen_gateway.qwen_chat([{"role": "user", "content": "hi"}]) == "Model is ready."
    assert attempts["count"] == 2


@pytest.mark.parametrize(
    "connection_error",
    [
        ConnectionRefusedError,
        ConnectionResetError,
        ConnectionAbortedError,
        BrokenPipeError,
        http.client.RemoteDisconnected,
    ],
)
def test_qwen_gateway_retries_direct_connection_failures_during_model_cold_start(
    monkeypatch, connection_error
):
    configure_gateway(monkeypatch)
    monkeypatch.setenv("OLLAMA_STARTUP_RETRY_SECONDS", "5")
    monkeypatch.setattr(qwen_gateway.time, "sleep", lambda _seconds: None)
    attempts = {"count": 0}

    def start_after_first_attempt(*args, **kwargs):
        attempts["count"] += 1
        if attempts["count"] == 1:
            raise connection_error("connection failed before response headers")
        return FakeResponse(json.dumps({"message": {"content": "Model is ready."}}).encode())

    monkeypatch.setattr(qwen_gateway.urllib.request, "urlopen", start_after_first_attempt)
    assert qwen_gateway.qwen_chat([{"role": "user", "content": "hi"}]) == "Model is ready."
    assert attempts["count"] == 2


def test_qwen_gateway_distinguishes_timeout(monkeypatch):
    configure_gateway(monkeypatch)
    monkeypatch.setattr(
        qwen_gateway.urllib.request,
        "urlopen",
        lambda *args, **kwargs: (_ for _ in ()).throw(TimeoutError("timed out")),
    )
    with pytest.raises(HTTPException) as error:
        qwen_gateway.qwen_chat([{"role": "user", "content": "hi"}])
    assert error.value.status_code == 504
    assert error.value.detail["code"] == "inference_timeout"
    assert error.value.detail["reason"] == "socket_timeout"


def test_qwen_gateway_classifies_truncated_http_response(monkeypatch):
    import http.client

    configure_gateway(monkeypatch)

    class TruncatedResponse(FakeResponse):
        def read(self):
            raise http.client.IncompleteRead(b'{"message":')

    monkeypatch.setattr(
        qwen_gateway.urllib.request,
        "urlopen",
        lambda *args, **kwargs: TruncatedResponse(b""),
    )

    with pytest.raises(HTTPException) as error:
        qwen_gateway.qwen_chat([{"role": "user", "content": "hi"}])

    assert error.value.status_code == 502
    assert error.value.detail["code"] == "invalid_upstream_response"
    assert error.value.detail["reason"] == "IncompleteRead"


def test_qwen_gateway_rejects_malformed_response_json(monkeypatch):
    configure_gateway(monkeypatch)
    monkeypatch.setattr(
        qwen_gateway.urllib.request,
        "urlopen",
        lambda *args, **kwargs: FakeResponse(b"{not-json"),
    )
    with pytest.raises(HTTPException) as error:
        qwen_gateway.qwen_chat([{"role": "user", "content": "hi"}])
    assert error.value.status_code == 502
    assert error.value.detail["code"] == "invalid_upstream_response"


@pytest.mark.parametrize(
    "payload",
    [
        b"[]",
        b'{"message": null}',
        b'{"message": "not-an-object"}',
        b'{"unexpected": "response-shape"}',
    ],
)
def test_qwen_gateway_rejects_valid_json_with_unexpected_response_shape(monkeypatch, payload):
    configure_gateway(monkeypatch)
    monkeypatch.setattr(
        qwen_gateway.urllib.request,
        "urlopen",
        lambda *args, **kwargs: FakeResponse(payload),
    )

    with pytest.raises(HTTPException) as error:
        qwen_gateway.qwen_chat([{"role": "user", "content": "hi"}])

    assert error.value.status_code == 502
    assert error.value.detail["code"] == "invalid_upstream_response"
    assert error.value.detail["reason"] == "unexpected_response_shape"


@pytest.mark.parametrize(
    ("metadata", "reason"),
    [
        ({"done": False}, "generation_not_completed"),
        ({"done": True, "done_reason": "length"}, "generation_limit_reached"),
        ({"done": "false"}, "invalid_completion_metadata"),
    ],
)
def test_qwen_gateway_rejects_explicitly_incomplete_generation(monkeypatch, metadata, reason):
    configure_gateway(monkeypatch)
    payload = {"message": {"role": "assistant", "content": "A plausible but incomplete answer."}, **metadata}
    monkeypatch.setattr(
        qwen_gateway.urllib.request,
        "urlopen",
        lambda *args, **kwargs: FakeResponse(json.dumps(payload).encode()),
    )

    with pytest.raises(HTTPException) as error:
        qwen_gateway.qwen_chat([{"role": "user", "content": "hi"}])

    assert error.value.status_code == 502
    assert error.value.detail["code"] == "incomplete_model_response"
    assert error.value.detail["reason"] == reason
    assert "No answer was accepted" in error.value.detail["message"]


def test_qwen_gateway_rejects_empty_model_output(monkeypatch):
    configure_gateway(monkeypatch)
    monkeypatch.setattr(
        qwen_gateway.urllib.request,
        "urlopen",
        lambda *args, **kwargs: FakeResponse(json.dumps({"message": {"content": "  "}}).encode()),
    )
    with pytest.raises(HTTPException) as error:
        qwen_gateway.qwen_chat([{"role": "user", "content": "hi"}])
    assert error.value.status_code == 502
    assert error.value.detail["code"] == "empty_model_response"


def test_qwen35_gateway_disables_thinking_and_returns_user_visible_content(monkeypatch):
    monkeypatch.setattr(qwen_gateway, "_persist_inference_metric", lambda _metric: True)
    monkeypatch.setattr(qwen_gateway, "_complete_inference_metric", lambda *args, **kwargs: True)
    captured = {}
    monkeypatch.setattr(
        qwen_gateway,
        "get_ollama_config",
        lambda: ("http://ollama.internal", "qwen3.5:4b", 2.0),
    )

    def capture_request(request, **kwargs):
        captured.update(json.loads(request.data.decode("utf-8")))
        return FakeResponse(json.dumps({"message": {"content": "The synthetic record is unverified."}}).encode())

    monkeypatch.setattr(qwen_gateway.urllib.request, "urlopen", capture_request)
    answer = qwen_gateway.qwen_chat([{"role": "user", "content": "Summarize the synthetic record."}])

    assert answer == "The synthetic record is unverified."
    assert captured["model"] == "qwen3.5:4b"
    assert captured["think"] is False


def test_qwen35_gateway_rejects_thinking_only_response(monkeypatch):
    monkeypatch.setattr(qwen_gateway, "_persist_inference_metric", lambda _metric: True)
    monkeypatch.setattr(qwen_gateway, "_complete_inference_metric", lambda *args, **kwargs: True)
    monkeypatch.setattr(
        qwen_gateway,
        "get_ollama_config",
        lambda: ("http://ollama.internal", "qwen3.5:4b", 2.0),
    )
    response = {
        "message": {
            "role": "assistant",
            "thinking": "private reasoning only",
            "content": "",
        }
    }
    monkeypatch.setattr(
        qwen_gateway.urllib.request,
        "urlopen",
        lambda *args, **kwargs: FakeResponse(json.dumps(response).encode()),
    )

    with pytest.raises(HTTPException) as error:
        qwen_gateway.qwen_chat([{"role": "user", "content": "Confirm receipt."}])

    assert error.value.status_code == 502
    assert error.value.detail["code"] == "empty_model_response"
    assert error.value.detail["reason"] == "missing_message_content"


def test_qwen_gateway_rejects_non_qwen_ollama_models(monkeypatch):
    monkeypatch.setenv("OLLAMA_BASE_URL", "http://solenos-ollama.railway.internal:11434")
    monkeypatch.setenv("OLLAMA_MODEL", "llama3.1:8b")
    monkeypatch.setenv("RAILWAY_ENVIRONMENT_NAME", "production")

    with pytest.raises(HTTPException) as error:
        qwen_gateway.get_ollama_config()

    assert error.value.status_code == 503
    assert error.value.detail["code"] == "unsupported_model"
    assert error.value.detail["reason"] == "qwen_model_required"


def test_production_qwen_gateway_rejects_public_inference_egress(monkeypatch):
    monkeypatch.setenv("OLLAMA_BASE_URL", "http://public-model.example.com:11434")
    monkeypatch.setenv("OLLAMA_MODEL", "qwen-test")
    monkeypatch.setenv("RAILWAY_ENVIRONMENT_NAME", "production")
    monkeypatch.delenv("OLLAMA_SIDECAR_ENABLED", raising=False)

    with pytest.raises(HTTPException) as error:
        qwen_gateway.get_ollama_config()

    assert error.value.status_code == 503
    assert "private Railway" in error.value.detail


def test_production_qwen_gateway_accepts_only_private_railway_runtime(monkeypatch):
    monkeypatch.setenv("OLLAMA_BASE_URL", "http://solenos-ollama.railway.internal:11434")
    monkeypatch.setenv("OLLAMA_MODEL", "qwen-test")
    monkeypatch.setenv("RAILWAY_ENVIRONMENT_NAME", "production")

    base, model, _timeout = qwen_gateway.get_ollama_config()

    assert base == "http://solenos-ollama.railway.internal:11434"
    assert model == "qwen-test"


@pytest.mark.parametrize("payload", [b"[]", b"null", b'"not-an-object"'])
def test_qwen_readiness_and_runtime_status_reject_non_object_inventory(monkeypatch, payload):
    configure_gateway(monkeypatch)
    monkeypatch.setenv("QWEN_INSTALL_STATE_FILE", "/tmp/solenos-test-missing-qwen-state.json")
    monkeypatch.setattr(
        qwen_gateway.urllib.request,
        "urlopen",
        lambda *args, **kwargs: FakeResponse(payload),
    )

    readiness = qwen_gateway.qwen_readiness_status(force=True)
    runtime = qwen_gateway.qwen_runtime_status()

    assert readiness["available"] is False
    assert readiness["failure_reason"] == "invalid_model_inventory"
    assert readiness["inference_verified"] is False
    assert runtime["available"] is False
    assert runtime["error_category"] == "invalid_model_inventory"
    assert runtime["inference_verified"] is False


def test_qwen_readiness_and_runtime_status_reject_truncated_inventory(monkeypatch):
    import http.client

    configure_gateway(monkeypatch)
    monkeypatch.setenv("QWEN_INSTALL_STATE_FILE", "/tmp/solenos-test-missing-qwen-state.json")

    class TruncatedInventory(FakeResponse):
        def read(self):
            raise http.client.IncompleteRead(b'{"models":')

    monkeypatch.setattr(
        qwen_gateway.urllib.request,
        "urlopen",
        lambda *args, **kwargs: TruncatedInventory(b""),
    )

    readiness = qwen_gateway.qwen_readiness_status(force=True)
    runtime = qwen_gateway.qwen_runtime_status()

    assert readiness["available"] is False
    assert readiness["error_category"] == "invalid_model_inventory"
    assert readiness["failure_reason"] == "IncompleteRead"
    assert runtime["available"] is False
    assert runtime["error_category"] == "invalid_model_inventory"
    assert runtime["failure_reason"] == "IncompleteRead"


def test_qwen_readiness_and_runtime_status_reject_inventory_without_models(monkeypatch):
    configure_gateway(monkeypatch)
    monkeypatch.setenv("QWEN_INSTALL_STATE_FILE", "/tmp/solenos-test-missing-qwen-state.json")
    monkeypatch.setattr(
        qwen_gateway.urllib.request,
        "urlopen",
        lambda *args, **kwargs: FakeResponse(b'{"unexpected": []}'),
    )

    readiness = qwen_gateway.qwen_readiness_status(force=True)
    runtime = qwen_gateway.qwen_runtime_status()

    assert readiness["failure_reason"] == "invalid_model_inventory"
    assert runtime["error_category"] == "invalid_model_inventory"

def test_qwen_gateway_defaults_to_production_safe_context_and_allows_explicit_upgrade(monkeypatch):
    captured = []
    configure_gateway(monkeypatch)
    monkeypatch.delenv("OLLAMA_NUM_CTX", raising=False)

    def capture_request(request, **kwargs):
        captured.append(json.loads(request.data.decode("utf-8")))
        return FakeResponse(json.dumps({"message": {"content": "Grounded response."}}).encode())

    monkeypatch.setattr(qwen_gateway.urllib.request, "urlopen", capture_request)
    qwen_gateway.qwen_chat([{"role": "user", "content": "Use the authorized care history."}])
    assert captured[-1]["options"]["num_ctx"] == 4096

    monkeypatch.setenv("OLLAMA_NUM_CTX", "8192")
    qwen_gateway.qwen_chat([{"role": "user", "content": "Use the authorized care history."}])
    assert captured[-1]["options"]["num_ctx"] == 8192



def test_qwen_gateway_cannot_bypass_runtime_resource_bounds_with_call_options(monkeypatch):
    configure_gateway(monkeypatch)
    captured = {}

    def capture_request(request, **kwargs):
        captured.update(json.loads(request.data.decode("utf-8")))
        return FakeResponse(json.dumps({"message": {"content": "Bounded response."}}).encode())

    monkeypatch.setattr(qwen_gateway.urllib.request, "urlopen", capture_request)
    answer = qwen_gateway.qwen_chat(
        [{"role": "user", "content": "Use the authorized care history."}],
        options={
            "num_ctx": 65536,
            "num_predict": 100000,
            "num_thread": 64,
            "temperature": 9,
            "top_p": 4,
            "top_k": 1000,
            "repeat_penalty": 9,
            "num_gpu": 999,
            "use_mmap": False,
        },
    )

    assert answer == "Bounded response."
    assert captured["options"] == {
        "num_ctx": 4096,
        "num_predict": 1024,
        "num_thread": 2,
        "temperature": 2.0,
        "top_p": 1.0,
        "top_k": 100,
        "repeat_penalty": 2.0,
    }


def test_qwen_gateway_ignores_invalid_quality_overrides(monkeypatch):
    configure_gateway(monkeypatch)
    captured = {}

    def capture_request(request, **kwargs):
        captured.update(json.loads(request.data.decode("utf-8")))
        return FakeResponse(json.dumps({"message": {"content": "Safe defaults."}}).encode())

    monkeypatch.setattr(qwen_gateway.urllib.request, "urlopen", capture_request)
    qwen_gateway.qwen_chat(
        [{"role": "user", "content": "Continue."}],
        options={"temperature": "not-a-number", "num_ctx": "invalid"},
    )

    assert captured["options"]["num_ctx"] == 4096
    assert captured["options"]["num_predict"] == 96
    assert captured["options"]["num_thread"] == 2
    assert captured["options"]["temperature"] == 0.2


def test_actual_qwen_transport_receives_global_and_workflow_specialist_contract(monkeypatch):
    configure_gateway(monkeypatch)
    captured = {}

    def capture_request(request, **kwargs):
        captured["payload"] = json.loads(request.data.decode("utf-8"))
        return FakeResponse(json.dumps({"message": {"content": "Grounded response."}}).encode())

    monkeypatch.setattr(qwen_gateway.urllib.request, "urlopen", capture_request)
    answer = qwen_gateway.qwen_chat([
        {"role": "system", "content": "SOLENOS_WORKFLOW_ID: medication_day. Report only supplied medication facts."},
        {"role": "user", "content": "The supplied list is historical."},
    ])

    assert answer == "Grounded response."
    system = captured["payload"]["messages"][0]["content"]
    assert "GLOBAL AI OPERATING CONTRACT" in system
    assert "SPECIALIST: MEDICATION AND TREATMENT CONTINUITY" in system
    assert "SPECIALIST: LCR RETRIEVAL AND CONTEXT INTELLIGENCE" in system
    assert "SPECIALIST: CAREGIVER COMPANION" not in system


def test_actual_qwen_transport_applies_the_exact_route_for_every_enabled_workflow(monkeypatch):
    from app.services.qwen_specialized_prompts import (
        SPECIALIZED_PROMPTS,
        WORKFLOWS_WITHOUT_SPECIALISTS,
        WORKFLOW_SPECIALISTS,
    )
    from app.services.qwen_workflows import ENABLED_WORKFLOWS

    configure_gateway(monkeypatch)
    captured = {}

    def capture_request(request, **kwargs):
        captured["payload"] = json.loads(request.data.decode("utf-8"))
        return FakeResponse(json.dumps({"message": {"content": "Grounded response."}}).encode())

    monkeypatch.setattr(qwen_gateway.urllib.request, "urlopen", capture_request)

    # Include internal production workflows such as companion care updates
    # and document candidate extraction, not only public assist enum values.
    all_routed_workflows = sorted(set(ENABLED_WORKFLOWS) | set(WORKFLOW_SPECIALISTS))
    output_contract = {
        "type": "object",
        "properties": {"answer": {"type": "string"}, "review_required": {"type": "boolean"}},
        "required": ["answer", "review_required"],
        "additionalProperties": False,
    }
    for workflow in all_routed_workflows:
        captured.clear()
        answer = qwen_gateway.qwen_chat(
            [
                {"role": "system", "content": f"SOLENOS_WORKFLOW_ID: {workflow}."},
                {"role": "user", "content": "Use only the supplied synthetic evidence."},
            ],
            response_format=output_contract,
        )
        assert answer == "Grounded response.", workflow
        payload = captured["payload"]
        assert payload["format"] == output_contract, workflow
        assert payload["messages"], workflow
        system = payload["messages"][0]["content"]
        assert "GLOBAL AI OPERATING CONTRACT" in system, workflow
        assert "SOLENOS COMPANION — THOUGHTFUL CARE PARTNER" in system, workflow
        assert "SOLENOS COMPANION — PRODUCT IDENTITY" in system, workflow

        expected = WORKFLOW_SPECIALISTS.get(workflow, ())
        assert workflow in WORKFLOWS_WITHOUT_SPECIALISTS or expected, workflow
        for specialist, prompt in SPECIALIZED_PROMPTS.items():
            assert (prompt in system) == (specialist in expected), {
                "workflow": workflow,
                "specialist": specialist,
                "expected": expected,
            }


def test_actual_qwen_transport_rejects_unmapped_workflow_before_network_call(monkeypatch):
    configure_gateway(monkeypatch)

    def unexpected_request(*args, **kwargs):
        raise AssertionError("unmapped workflow must not reach Ollama")

    monkeypatch.setattr(qwen_gateway.urllib.request, "urlopen", unexpected_request)
    with pytest.raises(HTTPException) as error:
        qwen_gateway.qwen_chat([
            {"role": "system", "content": "SOLENOS_WORKFLOW_ID: future_workflow"},
            {"role": "user", "content": "Hello."},
        ])

    assert error.value.status_code == 503
    assert error.value.detail["code"] == "qwen_workflow_routing_unavailable"


def test_qwen_gateway_rejects_oversized_prompt_before_network_call(monkeypatch):
    configure_gateway(monkeypatch)

    def unexpected_request(*args, **kwargs):
        raise AssertionError("oversized prompt must be rejected before Ollama")

    monkeypatch.setattr(qwen_gateway.urllib.request, "urlopen", unexpected_request)
    with pytest.raises(HTTPException) as error:
        qwen_gateway.qwen_chat([
            {"role": "user", "content": "care evidence " * 5000}
        ])

    assert error.value.status_code == 413
    assert error.value.detail["code"] == "qwen_prompt_context_budget_exceeded"
    assert error.value.detail["estimated_prompt_tokens"] > error.value.detail["input_token_budget"]


def test_qwen_gateway_uses_compact_shared_contract_only_when_full_contract_cannot_fit(monkeypatch):
    configure_gateway(monkeypatch)
    monkeypatch.setenv("OLLAMA_NUM_CTX", "4096")
    captured = {}

    def capture_request(request, **kwargs):
        captured["payload"] = json.loads(request.data.decode("utf-8"))
        return FakeResponse(json.dumps({"message": {"content": "Source claims were prepared for review."}}).encode())

    monkeypatch.setattr(qwen_gateway.urllib.request, "urlopen", capture_request)
    answer = qwen_gateway.qwen_chat(
        [
            {"role": "system", "content": "SOLENOS_WORKFLOW_ID: daily_capture."},
            {"role": "user", "content": "Caregiver note: " + ("Mum slept poorly last night. " * 35)},
        ],
        response_format="json",
        options={"num_predict": 384},
    )

    assert answer == "Source claims were prepared for review."
    system = captured["payload"]["messages"][0]["content"]
    assert "NON-OVERRIDABLE SHARED EVIDENCE, SAFETY AND AUTHORITY RULES" in system
    assert "A report, extraction, repetition, or model interpretation is not verification" in system
    assert "Never diagnose" in system
    assert "Never silently create, update, accept, withdraw, delete, verify, or resolve an LCR item" in system
    assert "SOLENOS COMPANION — PRODUCT IDENTITY" not in system
    assert "Mum slept poorly last night." in captured["payload"]["messages"][1]["content"]


def test_qwen_prompt_token_estimator_counts_utf8_and_message_framing():
    messages = [
        {"role": "system", "content": "SolenOS care contract."},
        {"role": "user", "content": "Mum ate breakfast. Café notes."},
    ]
    estimate = qwen_gateway._estimate_prompt_tokens(messages)
    assert estimate >= (len("SolenOS care contract.Mum ate breakfast. Café notes.".encode("utf-8")) // 4)
    assert estimate > 16


def test_qwen_gateway_sends_product_identity_in_actual_inference_payload(monkeypatch):
    configure_gateway(monkeypatch)
    captured = {}

    def capture_request(request, **kwargs):
        captured["payload"] = json.loads(request.data.decode("utf-8"))
        return FakeResponse(json.dumps({"message": {"content": "I'm SolenOS Companion."}}).encode())

    monkeypatch.setattr(qwen_gateway.urllib.request, "urlopen", capture_request)
    answer = qwen_gateway.qwen_chat([
        {"role": "user", "content": "Who are you?"}
    ])

    assert answer == "I'm SolenOS Companion."
    system = captured["payload"]["messages"][0]["content"]
    assert "SOLENOS COMPANION — PRODUCT IDENTITY" in system
    assert "SolenOS was founded by David Abuchi" in system
    assert "The model is replaceable." in system
    assert "SOLENOS COMPANION — THOUGHTFUL CARE PARTNER" in system
    assert "## REASSURING THROUGH CLARITY" in system

@pytest.mark.parametrize(
    ("requested_timeout", "expected_timeout"),
    [(9999, 2.0), (-5, 1.0), (0, 1.0)],
)
def test_qwen_gateway_bounds_caller_supplied_timeout(monkeypatch, requested_timeout, expected_timeout):
    configure_gateway(monkeypatch)
    captured = {}

    def capture_request(_request, **kwargs):
        captured["timeout"] = kwargs["timeout"]
        return FakeResponse(json.dumps({
            "message": {"role": "assistant", "content": "Bounded response."},
            "done": True,
            "done_reason": "stop",
        }).encode())

    monkeypatch.setattr(qwen_gateway.urllib.request, "urlopen", capture_request)

    assert qwen_gateway.qwen_chat(
        [{"role": "user", "content": "Synthetic timeout test."}],
        timeout=requested_timeout,
    ) == "Bounded response."
    assert captured["timeout"] == expected_timeout
    assert 1.0 <= captured["timeout"] <= 2.0

def test_qwen_gateway_retries_share_one_end_to_end_deadline(monkeypatch):
    configure_gateway(monkeypatch)
    monkeypatch.setenv("OLLAMA_STARTUP_RETRY_SECONDS", "30")
    clock = {"now": 100.0}
    timeouts = []

    monkeypatch.setattr(qwen_gateway.time, "monotonic", lambda: clock["now"])

    def advance_clock(seconds):
        clock["now"] += seconds

    monkeypatch.setattr(qwen_gateway.time, "sleep", advance_clock)

    def fail_once_then_succeed(_request, **kwargs):
        timeouts.append(kwargs["timeout"])
        if len(timeouts) == 1:
            raise urllib.error.URLError(ConnectionRefusedError(111, "connection refused"))
        return FakeResponse(json.dumps({
            "message": {"role": "assistant", "content": "Recovered within deadline."},
            "done": True,
            "done_reason": "stop",
        }).encode())

    monkeypatch.setattr(qwen_gateway.urllib.request, "urlopen", fail_once_then_succeed)

    assert qwen_gateway.qwen_chat([{"role": "user", "content": "hi"}]) == "Recovered within deadline."
    assert timeouts == [2.0, 1.0]

def test_qwen_gateway_rejects_response_from_unexpected_model(monkeypatch):
    configure_gateway(monkeypatch)
    monkeypatch.setattr(
        qwen_gateway.urllib.request,
        "urlopen",
        lambda *args, **kwargs: FakeResponse(json.dumps({
            "model": "qwen-unexpected:latest",
            "message": {"role": "assistant", "content": "This must not be delivered."},
            "done": True,
            "done_reason": "stop",
        }).encode()),
    )

    with pytest.raises(HTTPException) as error:
        qwen_gateway.qwen_chat([{"role": "user", "content": "hi"}])

    assert error.value.status_code == 502
    assert error.value.detail["code"] == "unexpected_model_response"
    assert error.value.detail["reason"] == "configured_model_mismatch"

def test_qwen_gateway_rejects_non_assistant_upstream_message_role(monkeypatch):
    configure_gateway(monkeypatch)
    monkeypatch.setattr(
        qwen_gateway.urllib.request,
        "urlopen",
        lambda *args, **kwargs: FakeResponse(json.dumps({
            "model": "qwen-test",
            "message": {"role": "user", "content": "This is not an assistant response."},
            "done": True,
            "done_reason": "stop",
        }).encode()),
    )

    with pytest.raises(HTTPException) as error:
        qwen_gateway.qwen_chat([{"role": "user", "content": "hi"}])

    assert error.value.status_code == 502
    assert error.value.detail["code"] == "invalid_upstream_response"
    assert error.value.detail["reason"] == "unexpected_message_role"


def test_qwen_gateway_bounds_concurrent_inference_and_fails_fast_when_queue_is_full(monkeypatch):
    configure_gateway(monkeypatch)
    monkeypatch.setenv("QWEN_INFERENCE_QUEUE_TIMEOUT_SECONDS", "0")
    monkeypatch.setattr(qwen_gateway, "get_ollama_config", lambda: ("http://ollama.internal", "qwen-test", 2.0))
    monkeypatch.setattr(qwen_gateway, "_begin_inference_metric", lambda *args, **kwargs: "audit-id")
    completed = []
    monkeypatch.setattr(
        qwen_gateway,
        "_log_inference_result",
        lambda *args, **kwargs: completed.append((args, kwargs)) or True,
    )

    acquired = qwen_gateway._INFERENCE_SEMAPHORE.acquire(blocking=False)
    assert acquired, "test must own the only default inference slot"
    try:
        def unexpected_request(*args, **kwargs):
            raise AssertionError("A saturated inference queue must not call Ollama")
        monkeypatch.setattr(qwen_gateway.urllib.request, "urlopen", unexpected_request)

        with pytest.raises(HTTPException) as error:
            qwen_gateway.qwen_chat([{"role": "user", "content": "Use synthetic evidence."}])

        assert error.value.status_code == 503
        assert error.value.detail["code"] == "inference_capacity_exhausted"
        assert error.value.headers["Retry-After"] == "5"
        assert completed
        assert completed[0][1]["audit_metadata"]["inference_queue_wait_ms"] >= 0
    finally:
        qwen_gateway._INFERENCE_SEMAPHORE.release()


def test_qwen_gateway_releases_inference_slot_after_transport_failure(monkeypatch):
    configure_gateway(monkeypatch)
    monkeypatch.setattr(qwen_gateway, "_begin_inference_metric", lambda *args, **kwargs: "audit-id")
    monkeypatch.setattr(qwen_gateway, "_log_inference_result", lambda *args, **kwargs: True)
    monkeypatch.setattr(qwen_gateway, "get_ollama_config", lambda: ("http://ollama.internal", "qwen-test", 2.0))
    monkeypatch.setenv("OLLAMA_STARTUP_RETRY_SECONDS", "0")

    def fail_request(*args, **kwargs):
        raise urllib.error.URLError(ConnectionRefusedError("synthetic unavailable runtime"))
    monkeypatch.setattr(qwen_gateway.urllib.request, "urlopen", fail_request)

    with pytest.raises(HTTPException):
        qwen_gateway.qwen_chat([{"role": "user", "content": "Use synthetic evidence."}])

    assert qwen_gateway._INFERENCE_SEMAPHORE.acquire(blocking=False)
    qwen_gateway._INFERENCE_SEMAPHORE.release()

@pytest.mark.parametrize(("configured", "expected"), [(None, "5m"), ("2m", "2m")])
def test_qwen_request_keep_alive_uses_bounded_default_and_respects_explicit_override(
    monkeypatch, configured, expected
):
    configure_gateway(monkeypatch)
    if configured is None:
        monkeypatch.delenv("OLLAMA_KEEP_ALIVE", raising=False)
    else:
        monkeypatch.setenv("OLLAMA_KEEP_ALIVE", configured)
    captured = {}

    def capture_request(request, **kwargs):
        captured.update(json.loads(request.data.decode("utf-8")))
        return FakeResponse(json.dumps({
            "message": {"role": "assistant", "content": "Bounded residency response."},
            "done": True,
            "done_reason": "stop",
        }).encode())

    monkeypatch.setattr(qwen_gateway.urllib.request, "urlopen", capture_request)
    assert qwen_gateway.qwen_chat(
        [{"role": "user", "content": "Use synthetic evidence."}]
    ) == "Bounded residency response."
    assert captured["keep_alive"] == expected



def test_http_request_deadline_clips_model_and_queue_to_remaining_budget():
    timeout, queue_timeout = qwen_gateway._apply_request_deadline_limits(
        180.0,
        30.0,
        30.0,
        now=10.0,
    )

    assert timeout == pytest.approx(13.6)
    assert queue_timeout == pytest.approx(2.4)
    assert timeout + queue_timeout <= 16.0


def test_http_request_deadline_fails_closed_when_only_response_reserve_remains():
    with pytest.raises(HTTPException) as raised:
        qwen_gateway._apply_request_deadline_limits(
            180.0,
            30.0,
            30.0,
            now=28.1,
        )

    assert raised.value.status_code == 503
    assert raised.value.detail["code"] == "qwen_request_budget_exhausted"


@pytest.mark.parametrize(
    ("configured", "expected"),
    [
        ("22", 22.0),
        ("12", 12.0),
        ("99", 22.0),
        ("not-a-number", 22.0),
    ],
)
def test_http_inference_budget_is_shared_and_never_exceeds_proxy_limit(monkeypatch, configured, expected):
    monkeypatch.setenv("SOLENOS_COMPANION_REQUEST_BUDGET_SECONDS", configured)
    assert qwen_gateway.qwen_http_request_budget_seconds() == expected


def test_qwen_request_budget_middleware_sets_and_resets_api_deadline_and_excludes_production_evaluation():
    async def inspect_request(path):
        captured = {}

        async def downstream(scope, receive, send):
            captured["deadline"] = qwen_gateway._QWEN_REQUEST_DEADLINE.get()
            captured["started"] = scope.get("state", {}).get("qwen_request_started")

        middleware = qwen_gateway.QwenRequestBudgetMiddleware(downstream)
        await middleware({"type": "http", "path": path}, None, None)
        captured["after"] = qwen_gateway._QWEN_REQUEST_DEADLINE.get()
        return captured

    api_result = asyncio.run(inspect_request("/api/v1/assistant/assist"))
    assert api_result["deadline"] is not None
    assert api_result["started"] is not None
    assert api_result["deadline"] > api_result["started"]
    assert api_result["after"] is None

    evaluation_result = asyncio.run(
        inspect_request("/api/v1/assistant/evaluate-production")
    )
    assert evaluation_result["deadline"] is None
    assert evaluation_result["started"] is None
    assert evaluation_result["after"] is None


def test_qwen_chat_applies_request_deadline_before_inference_queue_acquisition():
    source = inspect.getsource(qwen_gateway.qwen_chat)
    assert "_QWEN_REQUEST_DEADLINE.get()" in source
    assert "_apply_request_deadline_limits(" in source

def test_qwen_chat_rejects_expired_http_budget_before_postgres_audit_start(monkeypatch):
    configure_gateway(monkeypatch)
    called = []
    monkeypatch.setattr(
        qwen_gateway,
        "_begin_inference_metric",
        lambda *args, **kwargs: called.append(True) or "audit-id",
    )
    token = qwen_gateway.set_qwen_request_deadline(qwen_gateway.time.monotonic() - 1.0)
    try:
        with pytest.raises(HTTPException) as raised:
            qwen_gateway.qwen_chat([{"role": "user", "content": "Synthetic deadline test."}])
    finally:
        qwen_gateway.reset_qwen_request_deadline(token)

    assert raised.value.status_code == 503
    assert raised.value.detail["code"] == "qwen_request_budget_exhausted"
    assert called == [], "an expired HTTP request must not start a blocking PostgreSQL audit commit"

def test_qwen_chat_rechecks_http_budget_after_postgres_audit_commit(monkeypatch):
    configure_gateway(monkeypatch)
    clock = {"now": 100.0}
    monkeypatch.setattr(qwen_gateway.time, "monotonic", lambda: clock["now"])
    completed = []
    monkeypatch.setattr(
        qwen_gateway,
        "_begin_inference_metric",
        lambda *args, **kwargs: clock.update(now=107.0) or "audit-id",
    )
    monkeypatch.setattr(
        qwen_gateway,
        "_log_inference_result",
        lambda *args, **kwargs: completed.append(kwargs) or True,
    )
    monkeypatch.setattr(
        qwen_gateway.urllib.request,
        "urlopen",
        lambda *args, **kwargs: (_ for _ in ()).throw(
            AssertionError("Ollama must not be called after audit persistence exhausts the request budget")
        ),
    )
    token = qwen_gateway.set_qwen_request_deadline(110.0)
    try:
        with pytest.raises(HTTPException) as raised:
            qwen_gateway.qwen_chat([{"role": "user", "content": "Synthetic database latency test."}])
    finally:
        qwen_gateway.reset_qwen_request_deadline(token)

    assert raised.value.status_code == 503
    assert raised.value.detail["code"] == "qwen_request_budget_exhausted"
    assert completed and completed[-1]["audit_id"] == "audit-id"
