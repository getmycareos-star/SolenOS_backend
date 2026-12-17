from __future__ import annotations

from types import SimpleNamespace

from app.services import conversation_inference


def test_companion_model_runner_uses_solenos_provider_orchestrator(monkeypatch):
    observed = {}

    def fake_execute(**kwargs):
        observed.update(kwargs)
        return SimpleNamespace(content="Natural response")

    monkeypatch.setattr(conversation_inference, "execute_conversation_turn", fake_execute)
    result = conversation_inference.run_companion_model(
        "",
        "claude-configured",
        [{"role": "user", "content": "Question"}],
        options={"temperature": 0.2},
        audit_context={"request_id": "turn-1"},
        timeout_seconds=8,
        queue_timeout_seconds=1,
    )
    assert result == "Natural response"
    assert observed["requested_model"] == "claude-configured"
    assert observed["timeout_seconds"] == 8
    assert observed["queue_timeout_seconds"] == 1
    assert observed["audit_context"] == {"request_id": "turn-1"}


def test_companion_inference_deadline_reserves_time_for_safe_response(monkeypatch):
    monkeypatch.setenv("SOLENOS_COMPANION_REQUEST_BUDGET_SECONDS", "22")
    monkeypatch.setattr(conversation_inference.time, "perf_counter", lambda: 100.0)
    deadlines = conversation_inference._companion_inference_deadlines(100.0)
    assert deadlines is not None
    timeout, queue_timeout = deadlines
    assert timeout >= 1
    assert queue_timeout <= conversation_inference.COMPANION_MAX_TURN_QUEUE_SECONDS

    monkeypatch.setattr(conversation_inference.time, "perf_counter", lambda: 120.0)
    assert conversation_inference._companion_inference_deadlines(100.0) is None


def test_metrics_runner_keeps_the_route_injection_seam_without_owning_provider_policy():
    observed = {}

    def fake_model_call(base, model, messages, options=None, **kwargs):
        observed["model"] = model
        observed["messages"] = messages
        return "Answer"

    result = conversation_inference.run_companion_inference_with_metrics(
        "request-1",
        "gpt-configured",
        [{"role": "user", "content": "Question"}],
        {"temperature": 0.1},
        12.0,
        model_call=fake_model_call,
    )
    assert result == "Answer"
    assert observed["model"] == "gpt-configured"
    assert observed["messages"][0]["content"] == "Question"
