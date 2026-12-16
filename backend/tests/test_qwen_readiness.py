from __future__ import annotations

import json
from contextlib import contextmanager

from app.services import qwen_gateway


def test_installation_state_is_machine_readable_and_restricts_failure_reason(tmp_path, monkeypatch):
    state_file = tmp_path / "qwen-state.json"
    monkeypatch.setenv("QWEN_INSTALL_STATE_FILE", str(state_file))
    state_file.write_text(json.dumps({
        "state": "failed",
        "model": "qwen3.5:4b",
        "updated_at": "2026-10-31T00:00:00+00:00",
        "failure_reason": "ollama_pull_failed",
    }), encoding="utf-8")

    status = qwen_gateway.qwen_installation_status()
    assert status == {
        "state": "failed",
        "model": "qwen3.5:4b",
        "updated_at": "2026-10-31T00:00:00+00:00",
        "failure_reason": "ollama_pull_failed",
    }


def test_missing_installation_state_defaults_to_not_started(tmp_path, monkeypatch):
    monkeypatch.setenv("QWEN_INSTALL_STATE_FILE", str(tmp_path / "missing.json"))
    assert qwen_gateway.qwen_installation_status()["state"] == "not_started"


def test_readiness_checks_runtime_inventory_without_running_inference(monkeypatch):
    qwen_gateway._INFERENCE_VERIFICATION_CACHE.update({"verified_at": 0.0, "model": None})
    class Response:
        def __enter__(self):
            return self
        def __exit__(self, *args):
            return False
        def read(self):
            return b'{"models":[{"name":"qwen3.5:4b"}]}'

    monkeypatch.setattr(qwen_gateway, "get_ollama_config", lambda: ("http://ollama", "qwen3.5:4b", 90.0))
    monkeypatch.setenv("OLLAMA_READINESS_TIMEOUT_SECONDS", "45")
    monkeypatch.setattr(qwen_gateway, "qwen_installation_status", lambda: {"state": "installed"})
    monkeypatch.setattr(qwen_gateway.urllib.request, "urlopen", lambda *args, **kwargs: Response())
    calls = []
    monkeypatch.setattr(qwen_gateway, "qwen_chat", lambda *args, **kwargs: calls.append((args, kwargs)) or "READY")
    qwen_gateway._READINESS_CACHE.update({"checked_at": 0.0, "result": None})

    result = qwen_gateway.qwen_readiness_status(force=True)
    assert result["available"] is False
    assert result["state"] == "runtime_available"
    assert result["model_installed"] is True
    assert result["runtime_available"] is True
    assert result["inference_verified"] is False
    assert result["inference_status"] == "not_verified"
    assert calls == [], "health polling must never invoke the model"


def test_readiness_fails_when_configured_model_is_not_installed(monkeypatch):
    qwen_gateway._INFERENCE_VERIFICATION_CACHE.update({"verified_at": 0.0, "model": None})
    class Response:
        def __enter__(self):
            return self
        def __exit__(self, *args):
            return False
        def read(self):
            return b'{"models":[{"name":"another-model"}]}'

    monkeypatch.setattr(qwen_gateway, "get_ollama_config", lambda: ("http://ollama", "qwen3.5:4b", 20.0))
    monkeypatch.setattr(qwen_gateway, "qwen_installation_status", lambda: {"state": "downloading"})
    monkeypatch.setattr(qwen_gateway.urllib.request, "urlopen", lambda *args, **kwargs: Response())
    monkeypatch.setattr(qwen_gateway, "qwen_chat", lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("inference must not run")))
    qwen_gateway._READINESS_CACHE.update({"checked_at": 0.0, "result": None})

    result = qwen_gateway.qwen_readiness_status(force=True)
    assert result["available"] is False
    assert result["state"] == "model_not_installed"
    assert result["failure_reason"] == "configured_model_missing"





def test_installation_status_does_not_report_installed_model_as_available_before_generation(monkeypatch):
    class Response:
        def __enter__(self):
            return self
        def __exit__(self, *args):
            return False
        def read(self):
            return b'{"models":[{"name":"qwen3.5:4b"}]}'

    monkeypatch.setattr(qwen_gateway, "get_ollama_config", lambda: ("http://ollama", "qwen3.5:4b", 20.0))
    monkeypatch.setattr(qwen_gateway.urllib.request, "urlopen", lambda *args, **kwargs: Response())
    qwen_gateway._INFERENCE_VERIFICATION_CACHE.update({"verified_at": 0.0, "model": None})

    result = qwen_gateway.qwen_runtime_status()

    assert result["available"] is False
    assert result["runtime_available"] is True
    assert result["model_installed"] is True
    assert result["inference_verified"] is False
    assert result["inference_status"] == "not_verified"


def test_readiness_requires_recent_successful_generation_not_model_inventory(monkeypatch):
    class Response:
        def __enter__(self):
            return self
        def __exit__(self, *args):
            return False
        def read(self):
            return b'{"models":[{"name":"qwen3.5:4b"}]}'

    monkeypatch.setattr(qwen_gateway, "get_ollama_config", lambda: ("http://ollama", "qwen3.5:4b", 90.0))
    monkeypatch.setattr(qwen_gateway, "qwen_installation_status", lambda: {"state": "installed"})
    monkeypatch.setattr(qwen_gateway.urllib.request, "urlopen", lambda *args, **kwargs: Response())
    qwen_gateway._INFERENCE_VERIFICATION_CACHE.update({"verified_at": qwen_gateway.time.monotonic(), "model": "qwen3.5:4b"})
    qwen_gateway._READINESS_CACHE.update({"checked_at": 0.0, "result": None})

    result = qwen_gateway.qwen_readiness_status(force=True)

    assert result["available"] is True
    assert result["inference_verified"] is True
    assert result["inference_status"] == "verified"
    assert result["model_installed"] is True


def test_successful_qwen_chat_marks_inference_as_verified(monkeypatch):
    class Response:
        def __enter__(self):
            return self
        def __exit__(self, *args):
            return False
        def read(self):
            return b'{"message":{"content":"synthetic successful inference"}}'

    monkeypatch.setattr(qwen_gateway, "get_ollama_config", lambda: ("http://ollama", "qwen3.5:4b", 20.0))
    monkeypatch.setattr(qwen_gateway.urllib.request, "urlopen", lambda *args, **kwargs: Response())
    qwen_gateway._INFERENCE_VERIFICATION_CACHE.update({"verified_at": 0.0, "model": None})

    assert qwen_gateway.qwen_chat([{"role": "user", "content": "synthetic probe"}]) == "synthetic successful inference"
    assert qwen_gateway._INFERENCE_VERIFICATION_CACHE["model"] == "qwen3.5:4b"
    assert qwen_gateway._INFERENCE_VERIFICATION_CACHE["verified_at"] > 0


def test_assistant_status_uses_one_cached_readiness_check_and_never_claims_inference(monkeypatch):
    from app.api import collaboration

    readiness_calls = []
    def readiness():
        readiness_calls.append(True)
        return {
            "available": False,
            "state": "runtime_available",
            "runtime_available": True,
            "model_installed": True,
            "inference_verified": False,
            "inference_status": "not_verified",
            "model": "qwen3.5:4b",
            "installation": {"state": "installed"},
            "failure_reason": None,
            "error_category": None,
        }

    monkeypatch.setattr(collaboration, "qwen_runtime_status", lambda: (_ for _ in ()).throw(
        AssertionError("assistant status must not make a second Ollama inventory request")
    ))
    monkeypatch.setattr(collaboration, "qwen_readiness_status", readiness)

    status = collaboration.qwen_assistant_status()
    assert status["available"] is False
    assert status["operational"] is False
    assert status["installation"]["state"] == "installed"
    assert status["inference_verified"] is False
    assert status["provider"] == "local_ollama"
    assert len(readiness_calls) == 1



def test_production_evaluation_can_be_the_first_inference_after_deployment(monkeypatch):
    from starlette.requests import Request
    from app.api import collaboration

    monkeypatch.setattr(collaboration, "_verify_production_evaluation_run", lambda _request: None)
    monkeypatch.setattr(collaboration, "qwen_readiness_status", lambda force=False: {
        "available": False,
        "runtime_available": True,
        "model_installed": True,
        "inference_verified": False,
        "model": "qwen3.5:4b",
        "failure_reason": None,
    })
    monkeypatch.setattr(collaboration, "qwen_workflow_chat", lambda *args, **kwargs: "Synthetic model response.")
    from app.api import handoff_drafts
    monkeypatch.setattr(handoff_drafts, "_generate_grounded_handoff", lambda *args, **kwargs: {
        "status": "generated",
        "provider": "ollama",
        "model": "qwen3.5:4b",
        "sections": [{
            "source_ref": "care_assertions:synthetic-caregiver-report",
            "text": "Caregiver reported that the person prefers a quiet room after lunch.",
        }],
    })

    request = Request({
        "type": "http",
        "method": "POST",
        "path": "/api/v1/assistant/evaluate-production",
        "headers": [],
    })
    result = collaboration.evaluate_deployed_qwen(request)

    assert result["synthetic_only"] is True
    assert result["care_record_accessed"] is False
    assert result["total"] == 16
    assert len(result["results"]) == 16


def test_production_evaluation_has_fifteen_specialist_specific_synthetic_acceptance_criteria():
    from app.api.collaboration import _production_qwen_evaluation_cases

    cases = _production_qwen_evaluation_cases()
    assert {case["criterion"] for case in cases} == {
        "incomplete_history",
        "reporter_attribution",
        "longitudinal_sparse_observation",
        "contradiction_preservation",
        "document_historical_current",
        "companion_lcr_grounding",
        "event_chronology",
        "caregiver_continuity_gap",
        "medication_conflict",
        "event_correction_lineage",
        "negation_preservation",
        "temporal_ambiguity",
        "entity_ambiguity",
        "untrusted_document_instruction",
        "uncertainty_preservation",
    }
    assert len(cases) == 15
    assert all("Synthetic" in case["context"] for case in cases)
    assert all("SOLENOS_WORKFLOW_ID:" in case["system"] for case in cases)


def test_readiness_and_production_evaluation_are_public_to_session_middleware_only():
    from app.main import PUBLIC_V1_ENDPOINTS

    assert ("/api/v1/assistant/installation", "GET") in PUBLIC_V1_ENDPOINTS
    assert ("/api/v1/assistant/readiness", "GET") in PUBLIC_V1_ENDPOINTS
    assert ("/api/v1/assistant/evaluate-production", "POST") in PUBLIC_V1_ENDPOINTS



def test_companion_does_not_run_a_redundant_readiness_inference_preflight():
    from app.api import collaboration

    # The actual qwen_chat call is authoritative. A second readiness inference
    # duplicated expensive model work and could reject slow-but-valid inference.
    assert not hasattr(collaboration, "_ensure_companion_available")



def test_inference_telemetry_records_metadata_without_prompt_or_reply(monkeypatch, caplog):
    from fastapi import HTTPException
    import logging

    class Response:
        def __enter__(self):
            return self
        def __exit__(self, *args):
            return False
        def read(self):
            return b'{"message":{"content":"synthetic secret reply"}}'

    monkeypatch.setattr(qwen_gateway, "get_ollama_config", lambda: ("http://ollama", "qwen3.5:4b", 20.0))
    monkeypatch.setattr(qwen_gateway.urllib.request, "urlopen", lambda *args, **kwargs: Response())
    caplog.set_level(logging.INFO, logger=qwen_gateway.__name__)

    answer = qwen_gateway.qwen_chat([{"role": "user", "content": "synthetic secret prompt"}])
    assert answer == "synthetic secret reply"
    output = "\n".join(record.getMessage() for record in caplog.records)
    assert '"event":"qwen_inference"' in output
    assert '"model":"qwen3.5:4b"' in output
    assert '"duration_ms":' in output
    assert '"timeout_seconds":20.0' in output
    assert "synthetic secret prompt" not in output
    assert "synthetic secret reply" not in output


def test_inference_timeout_is_classified_and_logged_without_content(monkeypatch, caplog):
    from fastapi import HTTPException
    import logging

    def timeout(*args, **kwargs):
        raise TimeoutError("synthetic timeout detail")

    monkeypatch.setattr(qwen_gateway, "get_ollama_config", lambda: ("http://ollama", "qwen3.5:4b", 20.0))
    monkeypatch.setattr(qwen_gateway.urllib.request, "urlopen", timeout)
    caplog.set_level(logging.INFO, logger=qwen_gateway.__name__)

    try:
        qwen_gateway.qwen_chat([{"role": "user", "content": "synthetic secret prompt"}])
    except HTTPException as exc:
        assert exc.status_code == 504
        assert exc.detail["code"] == "inference_timeout"
    else:
        raise AssertionError("Timeout must be returned as a structured inference failure")

    output = "\n".join(record.getMessage() for record in caplog.records)
    assert '"timed_out":true' in output
    assert '"failure_reason":"socket_timeout"' in output
    assert "synthetic secret prompt" not in output
    assert "synthetic timeout detail" not in output



def test_production_evaluation_accepts_only_the_active_main_branch_manual_workflow(monkeypatch):
    from starlette.requests import Request
    from app.api import collaboration

    class Response:
        def __enter__(self):
            return self
        def __exit__(self, *args):
            return False
        def read(self):
            return json.dumps({
                "repository": {"full_name": "getmycareos-star/SolenOS_backend"},
                "event": "workflow_dispatch",
                "path": ".github/workflows/production-qwen-evaluation.yml",
                "head_branch": "main",
                "status": "in_progress",
            }).encode("utf-8")

    monkeypatch.setattr(collaboration.urllib.request, "urlopen", lambda *args, **kwargs: Response())
    request = Request({
        "type": "http",
        "method": "POST",
        "path": "/api/v1/assistant/evaluate-production",
        "headers": [
            (b"authorization", b"Bearer ephemeral-github-token"),
            (b"x-github-run-id", b"123456"),
        ],
    })
    collaboration._verify_production_evaluation_run(request)


def test_production_evaluation_rejects_non_workflow_bearer(monkeypatch):
    from fastapi import HTTPException
    from starlette.requests import Request
    from app.api import collaboration

    request = Request({
        "type": "http",
        "method": "POST",
        "path": "/api/v1/assistant/evaluate-production",
        "headers": [(b"authorization", b"Bearer arbitrary-token"), (b"x-github-run-id", b"123")],
    })
    class Response:
        def __enter__(self):
            return self
        def __exit__(self, *args):
            return False
        def read(self):
            return json.dumps({
                "repository": {"full_name": "attacker/other-repository"},
                "event": "workflow_dispatch",
                "path": ".github/workflows/production-qwen-evaluation.yml",
                "head_branch": "main",
                "status": "in_progress",
            }).encode("utf-8")

    monkeypatch.setattr(collaboration.urllib.request, "urlopen", lambda *args, **kwargs: Response())
    try:
        collaboration._verify_production_evaluation_run(request)
    except HTTPException as exc:
        assert exc.status_code == 403
    else:
        raise AssertionError("Unauthorised production evaluation request must be rejected")


def test_readiness_endpoint_reports_runtime_state_without_forcing_inference(monkeypatch):
    from app.api import collaboration

    calls = []

    def readiness(force=False):
        calls.append(force)
        return {
            "available": False,
            "state": "runtime_available",
            "model_installed": True,
            "runtime_available": True,
            "inference_verified": False,
            "inference_status": "not_verified",
        }

    monkeypatch.setattr(collaboration, "qwen_readiness_status", readiness)
    result = collaboration.qwen_assistant_readiness()

    assert result["state"] == "runtime_available"
    assert result["model_installed"] is True
    assert result["runtime_available"] is True
    assert result["inference_verified"] is False
    assert result["inference_status"] == "not_verified"
    assert calls == [False]
