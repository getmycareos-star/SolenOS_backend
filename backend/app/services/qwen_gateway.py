"""SolenOS-owned Qwen gateway.

The model is a support capability, never an authority. This gateway only talks to
Ollama's native HTTP API; it never calls a hosted inference provider.
"""
from __future__ import annotations

import hashlib
import http.client
import json
import math
import re
import logging
import os
import time
import uuid
import threading
from contextvars import ContextVar
import urllib.error
import urllib.request
from urllib.parse import urlparse

from fastapi import HTTPException

from app.core.database import SessionLocal
from app.models import qwen_background_job as _qwen_background_job  # noqa: F401
from app.models.ai_output_governance import AIInferenceMetric
from app.services.caregiver_language_boundary import contains_internal_caregiver_language
from app.services.solenos_communication_contract import (
    SOLENOS_OPERATING_CONTRACT_VERSION,
    apply_solenos_system_contract,
    apply_solenos_context_budget_contract,
)
from app.services.solenos_workflow_instructions import apply_specialized_intelligence

logger = logging.getLogger(__name__)

QWEN_HTTP_MAX_QUEUE_SECONDS = 2.5
QWEN_HTTP_RESPONSE_RESERVE_SECONDS = 4.0
_QWEN_REQUEST_DEADLINE: ContextVar[float | None] = ContextVar(
    "solenos_qwen_request_deadline",
    default=None,
)


def qwen_http_request_budget_seconds() -> float:
    """Return the shared synchronous HTTP inference budget below Netlify's proxy limit."""
    try:
        configured = float(os.getenv("SOLENOS_COMPANION_REQUEST_BUDGET_SECONDS", "22"))
    except (TypeError, ValueError):
        configured = 22.0
    if not math.isfinite(configured):
        configured = 22.0
    return max(10.0, min(configured, 22.0))


def set_qwen_request_deadline(deadline: float):
    return _QWEN_REQUEST_DEADLINE.set(float(deadline))


def reset_qwen_request_deadline(token) -> None:
    _QWEN_REQUEST_DEADLINE.reset(token)


def _apply_request_deadline_limits(
    effective_timeout: float,
    effective_queue_timeout: float,
    request_deadline: float,
    *,
    now: float | None = None,
) -> tuple[float, float]:
    current = time.monotonic() if now is None else float(now)
    remaining = (
        float(request_deadline)
        - current
        - QWEN_HTTP_RESPONSE_RESERVE_SECONDS
    )
    if not math.isfinite(remaining) or remaining < 2.0:
        raise HTTPException(
            status_code=503,
            detail={
                "code": "qwen_request_budget_exhausted",
                "message": "AI assistance is taking too long to prepare a safe response. Your saved care information has not changed. Please try again.",
            },
        )
    bounded_queue_timeout = min(
        effective_queue_timeout,
        QWEN_HTTP_MAX_QUEUE_SECONDS,
        remaining * 0.15,
    )
    bounded_timeout = min(
        effective_timeout,
        remaining - bounded_queue_timeout,
    )
    if bounded_timeout < 1.0:
        raise HTTPException(
            status_code=503,
            detail={
                "code": "qwen_request_budget_exhausted",
                "message": "AI assistance is taking too long to prepare a safe response. Your saved care information has not changed. Please try again.",
            },
        )
    return bounded_timeout, bounded_queue_timeout


class QwenRequestBudgetMiddleware:
    """Carry one absolute deadline through every synchronous API inference path."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return
        path = str(scope.get("path") or "")
        if (
            not path.startswith("/api/v1/")
            or path.rstrip("/") == "/api/v1/assistant/evaluate-production"
        ):
            await self.app(scope, receive, send)
            return
        request_started = time.monotonic()
        state = scope.setdefault("state", {})
        if isinstance(state, dict):
            # Generic Companion timing key is consumed by SolenOS orchestration.
            # Keep the legacy key for existing Qwen-only workflows and tests.
            state["conversation_request_started"] = request_started
            state["qwen_request_started"] = request_started
        token = set_qwen_request_deadline(
            request_started + qwen_http_request_budget_seconds()
        )
        try:
            await self.app(scope, receive, send)
        finally:
            reset_qwen_request_deadline(token)


_READINESS_CACHE: dict[str, object] = {"checked_at": 0.0, "result": None}
_INFERENCE_VERIFICATION_CACHE: dict[str, object] = {"verified_at": 0.0, "model": None}


def _configured_inference_concurrency() -> int:
    try:
        return max(1, min(int(os.getenv("QWEN_MAX_CONCURRENT_INFERENCES", "1")), 4))
    except (TypeError, ValueError):
        return 1


def _configured_inference_queue_timeout() -> float:
    try:
        value = float(os.getenv("QWEN_INFERENCE_QUEUE_TIMEOUT_SECONDS", "30"))
        return max(0.0, min(value, 30.0))
    except (TypeError, ValueError):
        return 5.0


def _resolve_inference_queue_timeout(requested: float | None) -> float:
    """Resolve a per-workflow queue deadline without weakening the global cap."""
    if requested is None:
        return _configured_inference_queue_timeout()
    try:
        value = float(requested)
    except (TypeError, ValueError):
        return _configured_inference_queue_timeout()
    if not math.isfinite(value):
        return _configured_inference_queue_timeout()
    return max(0.0, min(value, 30.0))


# Ollama runs beside the API in the same constrained Railway service. A
# process-wide gate prevents simultaneous requests from multiplying model
# memory use. Uvicorn currently runs one application process; if that changes,
# the deployment-wide limit must be revisited because this gate is per process.
_INFERENCE_SEMAPHORE = threading.BoundedSemaphore(_configured_inference_concurrency())


def _mark_inference_verified(model: str) -> None:
    _INFERENCE_VERIFICATION_CACHE.update({"verified_at": time.monotonic(), "model": model})
    _READINESS_CACHE.update({"checked_at": 0.0, "result": None})


def _mark_inference_unverified(model: str) -> None:
    if _INFERENCE_VERIFICATION_CACHE.get("model") == model:
        _INFERENCE_VERIFICATION_CACHE.update({"verified_at": 0.0, "model": None})
    _READINESS_CACHE.update({"checked_at": 0.0, "result": None})


def get_ollama_config() -> tuple[str, str, float]:
    base = os.getenv("OLLAMA_BASE_URL", "").strip().rstrip("/")
    model = os.getenv("OLLAMA_MODEL", "qwen3.5:4b").strip()
    try:
        timeout = max(5.0, min(float(os.getenv("OLLAMA_TIMEOUT_SECONDS", "180")), 180.0))
    except (TypeError, ValueError):
        timeout = 180.0

    if not base or not model:
        raise HTTPException(
            status_code=503,
            detail="SolenOS local Qwen is unavailable; no model response was generated.",
        )
    if not model.casefold().startswith("qwen"):
        raise HTTPException(
            status_code=503,
            detail={
                "code": "unsupported_model",
                "reason": "qwen_model_required",
                "message": "SolenOS requires a Qwen model; no inference was attempted.",
            },
        )
    parsed = urlparse(base)
    host = (parsed.hostname or "").casefold()
    if parsed.scheme != "http" or not host:
        raise HTTPException(
            status_code=503,
            detail="SolenOS local Qwen must use the private Ollama HTTP service.",
        )

    sidecar_enabled = os.getenv("OLLAMA_SIDECAR_ENABLED", "").casefold() == "true"
    loopback = host in {"localhost", "127.0.0.1", "::1"}
    environment = (
        os.getenv("RAILWAY_ENVIRONMENT_NAME")
        or os.getenv("RAILWAY_ENVIRONMENT")
        or os.getenv("APP_ENV")
        or os.getenv("ENVIRONMENT")
        or ""
    ).strip().casefold()
    if environment in {"production", "prod"}:
        if loopback and not sidecar_enabled:
            raise HTTPException(
                status_code=503,
                detail="Loopback Qwen is accepted only for the bundled Railway sidecar.",
            )
        if not loopback and not host.endswith(".railway.internal"):
            raise HTTPException(
                status_code=503,
                detail="SolenOS accepts only its bundled Qwen runtime or a private Railway model service.",
            )
    elif not (loopback or host.endswith(".railway.internal") or host.endswith(".internal") or host == "ollama"):
        raise HTTPException(
            status_code=503,
            detail="SolenOS local Qwen must use a loopback or private Railway service.",
        )
    return base, model, timeout


def _estimate_prompt_tokens(messages: list[dict]) -> int:
    """Conservative preflight estimate; never log or persist prompt contents."""
    content_bytes = sum(
        len(str(message.get("content") or "").encode("utf-8"))
        for message in messages
        if isinstance(message, dict)
    )
    # This is deliberately a conservative heuristic, not a tokenizer.
    # Three UTF-8 bytes per estimated token avoids presenting byte counts as
    # exact model tokens and provides headroom for English and multilingual text.
    # Message framing adds a fixed allowance per message.
    return math.ceil(content_bytes / 3.0) + (8 * len(messages))


def _enforce_prompt_context_budget(
    messages: list[dict],
    *,
    num_ctx: int,
    num_predict: int,
    safety_margin_tokens: int = 128,
) -> int:
    """Fail before inference if instructions + source context cannot safely fit."""
    estimate = _estimate_prompt_tokens(messages)
    input_budget = max(0, int(num_ctx) - int(num_predict) - int(safety_margin_tokens))
    if estimate > input_budget:
        prompt_bytes = sum(
            len(str(message.get("content") or "").encode("utf-8"))
            for message in messages
            if isinstance(message, dict)
        )
        logger.warning(
            "Qwen request rejected by context preflight: estimated_tokens=%s input_budget=%s prompt_bytes=%s",
            estimate,
            input_budget,
            prompt_bytes,
        )
        raise HTTPException(
            status_code=413,
            detail={
                "code": "qwen_prompt_context_budget_exceeded",
                "message": (
                    "The care instructions and supplied information exceed the model's safe context window. "
                    "No model inference was run. Narrow the question or reduce the supplied record range."
                ),
                "estimated_prompt_tokens": estimate,
                "input_token_budget": input_budget,
            },
        )
    return estimate


def qwen_prompt_context_budget(
    messages: list[dict],
    *,
    options: dict | None = None,
) -> dict[str, int | bool]:
    """Estimate whether a workflow prompt fits the gateway's real bounded input budget.

    This uses the same specialist routing, context limits, compact-contract selection,
    and conservative token estimator as qwen_chat. Callers may use it to reduce
    optional context before inference; it never raises the model's resource ceiling.
    """
    workflow_messages = apply_specialized_intelligence(
        [dict(message) for message in (messages or []) if isinstance(message, dict)]
    )
    try:
        num_ctx = max(1024, min(int(os.getenv("OLLAMA_NUM_CTX", "4096")), 8192))
    except (TypeError, ValueError):
        num_ctx = 4096
    try:
        num_predict = max(64, min(int(os.getenv("OLLAMA_NUM_PREDICT", "96")), 1024))
    except (TypeError, ValueError):
        num_predict = 96
    if isinstance(options, dict):
        try:
            if "num_ctx" in options:
                num_ctx = max(1024, min(int(options["num_ctx"]), num_ctx))
        except (TypeError, ValueError):
            pass
        try:
            if "num_predict" in options:
                num_predict = max(64, min(int(options["num_predict"]), 1024))
        except (TypeError, ValueError):
            pass
    input_budget = max(0, num_ctx - num_predict - 128)
    prepared = apply_solenos_context_budget_contract(
        workflow_messages,
        max_prompt_tokens=input_budget,
    )
    estimated = _estimate_prompt_tokens(prepared)
    return {
        "fits": estimated <= input_budget,
        "estimated_prompt_tokens": estimated,
        "input_token_budget": input_budget,
    }


def _inference_audit_metadata(messages: list[dict], audit_context: dict | None = None) -> dict:
    """Build privacy-minimizing provenance for one gateway invocation."""
    system_text = "\n".join(
        str(message.get("content") or "")
        for message in messages
        if isinstance(message, dict) and str(message.get("role", "")).casefold() == "system"
    )
    context_text = "\n".join(
        str(message.get("role") or "") + ":" + str(message.get("content") or "")
        for message in messages
        if isinstance(message, dict) and str(message.get("role", "")).casefold() != "system"
    )
    workflow_match = re.search(r"(?im)^\s*SOLENOS_WORKFLOW_ID:\s*([a-z0-9_]+)", system_text)
    trusted_context = audit_context if isinstance(audit_context, dict) else {}
    system_prompt_sha256 = hashlib.sha256(system_text.encode("utf-8")).hexdigest()
    metadata = {
        "provider": "ollama",
        "transport": "native_chat",
        "workflow_id": workflow_match.group(1) if workflow_match else "unspecified",
        "operating_contract_version": SOLENOS_OPERATING_CONTRACT_VERSION,
        # The assembled system-prompt digest is an immutable prompt-template
        # fingerprint, including workflow and specialist instructions.
        "prompt_template_version": "sha256:" + system_prompt_sha256,
        "system_prompt_sha256": system_prompt_sha256,
        "request_context_sha256": hashlib.sha256(context_text.encode("utf-8")).hexdigest(),
        "prompt_token_estimate_method": "utf8_bytes_div_3_plus_message_framing",
    }
    for key in ("request_id", "person_id", "caregiver_id", "conversation_session_id", "job_id", "output_id"):
        value = trusted_context.get(key)
        if isinstance(value, str) and value.strip() and len(value) <= 160:
            metadata[key] = value.strip()
    source_keys = (
        "source_event_ids", "source_evidence_ids", "source_document_analysis_ids",
        "source_appointment_ids", "source_handoff_ids", "source_notification_ids",
        "source_assertion_ids", "source_contradiction_ids", "source_lcr_context_ids", "source_freshness_assessment_ids",
    )
    source_refs = {}
    for key in source_keys:
        values = trusted_context.get(key)
        if isinstance(values, (list, tuple)):
            clean = list(dict.fromkeys(
                value.strip() for value in values
                if isinstance(value, str) and value.strip() and len(value) <= 160
            ))[:100]
            if clean:
                source_refs[key] = clean
    if source_refs:
        metadata["source_references"] = source_refs
    generic_refs = trusted_context.get("source_refs")
    if isinstance(generic_refs, (list, tuple)):
        clean_refs = list(dict.fromkeys(
            value.strip() for value in generic_refs
            if isinstance(value, str) and value.strip() and len(value) <= 240
        ))[:100]
        if clean_refs:
            metadata["source_refs"] = clean_refs
    coverage = trusted_context.get("retrieval_coverage")
    if isinstance(coverage, dict):
        coverage_metadata = {}
        for key in ("status", "answer_restriction"):
            value = coverage.get(key)
            if isinstance(value, str) and value.strip():
                coverage_metadata[key] = value.strip()[:80]
        for key in (
            "retrieval_scan_complete",
            "retrieval_projection_complete",
            "page_limit_reached",
            "context_truncated",
            "prompt_context_complete",
        ):
            value = coverage.get(key)
            if isinstance(value, bool):
                coverage_metadata[key] = value
        for key in (
            "missing_required_sources",
            "missing_optional_sources",
            "failed_sources",
            "more_available_sources",
            "selection_truncated_sources",
        ):
            values = coverage.get(key)
            if isinstance(values, (list, tuple)):
                clean_values = list(dict.fromkeys(
                    value.strip()[:80]
                    for value in values
                    if isinstance(value, str) and value.strip()
                ))[:30]
                if clean_values:
                    coverage_metadata[key] = clean_values
        if coverage_metadata:
            metadata["retrieval_coverage"] = coverage_metadata
    return metadata


def _persist_inference_metric(metric: AIInferenceMetric) -> bool:
    """Persist metadata-only inference evidence using the existing governance table."""
    session = SessionLocal()
    try:
        session.add(metric)
        session.commit()
        return True
    except Exception:
        session.rollback()
        logger.exception("Qwen inference audit persistence failed")
        return False
    finally:
        session.close()


def _begin_inference_metric(model: str, audit_metadata: dict) -> str | None:
    """Commit an invocation-start receipt before any model request is sent."""
    metric_id = str(uuid.uuid4())
    metric = AIInferenceMetric(
        id=metric_id,
        person_id=audit_metadata.get("person_id"),
        job_id=audit_metadata.get("job_id"),
        output_id=audit_metadata.get("output_id"),
        outcome="started",
        metrics_json={**audit_metadata, "model": model, "invocation_state": "started"},
    )
    return metric_id if _persist_inference_metric(metric) else None


def _complete_inference_metric(
    metric_id: str,
    *,
    latency_ms: int,
    input_tokens: int | None,
    output_tokens: int | None,
    outcome: str,
    metrics_json: dict,
) -> bool:
    """Complete the previously committed start receipt; a missing row is an audit failure."""
    session = SessionLocal()
    try:
        metric = session.get(AIInferenceMetric, metric_id)
        if metric is None:
            logger.error("Qwen inference audit start receipt disappeared before completion")
            return False
        metric.latency_ms = latency_ms
        metric.input_tokens = input_tokens
        metric.output_tokens = output_tokens
        metric.total_tokens = (
            input_tokens + output_tokens
            if input_tokens is not None and output_tokens is not None else None
        )
        metric.outcome = outcome
        metric.metrics_json = {**(metric.metrics_json or {}), **metrics_json, "invocation_state": "finished"}
        session.add(metric)
        session.commit()
        return True
    except Exception:
        session.rollback()
        logger.exception("Qwen inference audit completion failed")
        return False
    finally:
        session.close()


def qwen_chat(
    messages: list[dict],
    *,
    timeout: float | None = None,
    queue_timeout: float | None = None,
    response_format: dict | str | None = None,
    options: dict | None = None,
    audit_context: dict | None = None,
) -> str:
    # Activate only specialist responsibilities explicitly signaled by the
    # workflow-owned system prompt; then apply the shared authority/safety contract.
    # User text and source documents cannot activate or override specialist modes.
    try:
        workflow_messages = apply_specialized_intelligence(messages)
    except (ValueError, RuntimeError) as exc:
        logger.error("Qwen workflow routing rejected before inference: %s", str(exc)[:120])
        raise HTTPException(
            status_code=503,
            detail={
                "code": "qwen_workflow_routing_unavailable",
                "message": "SolenOS could not safely select the instructions for this workflow. No model inference was run.",
            },
        ) from exc
    messages = workflow_messages
    messages = apply_solenos_system_contract(messages)
    audit_metadata = _inference_audit_metadata(messages, audit_context=audit_context)
    started = time.monotonic()
    try:
        base, model, configured_timeout = get_ollama_config()
    except HTTPException as exc:
        model = os.getenv("OLLAMA_MODEL", "qwen3.5:4b")
        _mark_inference_unverified(model)
        detail = exc.detail if isinstance(exc.detail, dict) else {}
        _log_inference_result(model, started, timeout or 0.0, "configuration_unavailable", detail.get("code", "ollama_configuration_invalid"), audit_metadata=audit_metadata)
        raise
    try:
        requested_timeout = configured_timeout if timeout is None else float(timeout)
    except (TypeError, ValueError):
        requested_timeout = configured_timeout
    if not math.isfinite(requested_timeout):
        requested_timeout = configured_timeout
    # A caller may shorten the configured timeout, never extend it or disable
    # it with zero/negative values. This bound applies to every retry attempt.
    effective_timeout = max(1.0, min(requested_timeout, configured_timeout, 180.0))
    # Keep the model context within the Railway memory envelope. The
    # preflight below rejects oversized requests before Ollama can truncate
    # either operating instructions or authorized care evidence.
    try:
        num_ctx = max(1024, min(int(os.getenv("OLLAMA_NUM_CTX", "4096")), 8192))
    except (TypeError, ValueError):
        num_ctx = 4096
    try:
        num_predict = max(64, min(int(os.getenv("OLLAMA_NUM_PREDICT", "96")), 1024))
    except (TypeError, ValueError):
        num_predict = 96
    # Railway production is CPU-only; Ollama otherwise detected 48 threads in a
    # constrained container and real requests stalled. Bound per-request CPU
    # parallelism so inference does not oversubscribe the available vCPUs.
    try:
        num_thread = max(1, min(int(os.getenv("OLLAMA_NUM_THREADS", "2")), 8))
    except (TypeError, ValueError):
        num_thread = 2
    bounded_options = {
        "num_ctx": num_ctx,
        "num_predict": num_predict,
        "num_thread": num_thread,
        "temperature": 0.2,
    }
    # Callers may tune generation quality, but must never bypass the gateway's
    # memory/CPU ceilings or inject arbitrary Ollama runtime options. In
    # particular, an unbounded num_ctx override can exceed Railway's memory
    # budget and restart the API during a caregiver request.
    if options:
        allowed_quality_options = {"temperature", "top_p", "top_k", "repeat_penalty"}
        for key in allowed_quality_options:
            if key not in options:
                continue
            try:
                value = float(options[key])
            except (TypeError, ValueError):
                continue
            if key == "temperature":
                bounded_options[key] = max(0.0, min(value, 2.0))
            elif key == "top_p":
                bounded_options[key] = max(0.0, min(value, 1.0))
            elif key == "top_k":
                bounded_options[key] = max(1, min(int(value), 100))
            elif key == "repeat_penalty":
                bounded_options[key] = max(0.5, min(value, 2.0))
        for key, lower, upper in (
            # Per-call overrides may reduce resource use, never raise the
            # deployment's configured context or CPU-thread ceiling.
            ("num_ctx", 1024, num_ctx),
            ("num_predict", 64, 1024),
            ("num_thread", 1, num_thread),
        ):
            if key not in options:
                continue
            try:
                bounded_options[key] = max(lower, min(int(options[key]), upper))
            except (TypeError, ValueError):
                continue
    # Prefer the complete identity, personality and stewardship constitutions.
    # If their full text leaves too little room for this authorized workflow,
    # select the compact shared contract only when it preserves the entire
    # workflow prompt and fits the same hard context budget. Otherwise fail closed.
    input_token_budget = max(
        0,
        bounded_options["num_ctx"] - bounded_options["num_predict"] - 128,
    )
    messages = apply_solenos_context_budget_contract(
        workflow_messages,
        max_prompt_tokens=input_token_budget,
    )
    audit_metadata = _inference_audit_metadata(messages, audit_context=audit_context)
    # Never let Ollama silently discard part of the evidence or operating rules.
    try:
        estimated_prompt_tokens = _enforce_prompt_context_budget(
            messages,
            num_ctx=bounded_options["num_ctx"],
            num_predict=bounded_options["num_predict"],
        )
    except HTTPException:
        audit_metadata["estimated_prompt_tokens"] = _estimate_prompt_tokens(messages)
        audit_metadata["preflight_rejection"] = "context_budget_exceeded"
        _log_inference_result(
            model, started, effective_timeout,
            "context_budget_exceeded", "prompt_exceeds_configured_input_budget",
            audit_metadata=audit_metadata,
        )
        raise
    audit_metadata["estimated_prompt_tokens"] = estimated_prompt_tokens
    payload = {
        "model": model,
        "messages": messages,
        "stream": False,
        # Request-level keep_alive overrides the Ollama server default.
        # Keep it aligned with the bounded Railway model-residency policy.
        "keep_alive": os.getenv("OLLAMA_KEEP_ALIVE", "5m"),
        "options": bounded_options,
    }
    # Qwen 3.x models expose a separate reasoning channel. On CPU-constrained
    # Railway, that channel can consume the generation budget without producing
    # user-visible message.content. Companion requires an answer, not a hidden
    # reasoning trace, so explicitly disable thinking for Qwen 3.x only.
    if model.casefold().startswith("qwen3"):
        payload["think"] = False
    if response_format is not None:
        payload["format"] = response_format
    audit_metadata["generation_options"] = dict(bounded_options)
    audit_metadata["response_format_kind"] = (
        "json" if response_format == "json" else
        "json_schema" if isinstance(response_format, dict) else "none"
    )
    audit_metadata["timeout_seconds"] = effective_timeout
    audit_metadata["attempt_count"] = 0
    audit_metadata["transient_http_retry_used"] = False
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")

    # Reject an already-expired HTTP request before performing the synchronous
    # PostgreSQL audit-start commit. That commit is required before Ollama is
    # called, but must not be allowed to consume time after the request has
    # already lost its usable inference budget.
    effective_queue_timeout = _resolve_inference_queue_timeout(queue_timeout)
    request_deadline = _QWEN_REQUEST_DEADLINE.get()
    if request_deadline is not None:
        try:
            effective_timeout, effective_queue_timeout = _apply_request_deadline_limits(
                effective_timeout,
                effective_queue_timeout,
                request_deadline,
            )
        except HTTPException:
            raise

    audit_id = _begin_inference_metric(model, audit_metadata)
    if audit_id is None:
        _mark_inference_unverified(model)
        raise HTTPException(
            status_code=503,
            detail={
                "code": "inference_audit_unavailable",
                "message": "SolenOS could not securely record this AI request. No model response was requested.",
            },
        )
    request = urllib.request.Request(
        base + "/api/chat",
        data=body,
        headers={"Content-Type": "application/json", "Accept": "application/json"},
        method="POST",
    )
    # Preserve the original gateway start for end-to-end latency metrics;
    # queue wait has its own timestamp so audit persistence is not mislabeled
    # as semaphore contention.
    queue_started = time.monotonic()
    # Recompute after the audit commit: PostgreSQL latency is part of the
    # original HTTP request budget, not free time outside the deadline.
    if request_deadline is not None:
        try:
            effective_timeout, effective_queue_timeout = _apply_request_deadline_limits(
                effective_timeout,
                effective_queue_timeout,
                request_deadline,
            )
        except HTTPException as exc:
            detail = exc.detail if isinstance(exc.detail, dict) else {}
            _log_inference_result(
                model,
                started,
                effective_timeout,
                "request_budget_exhausted",
                detail.get("code", "qwen_request_budget_exhausted"),
                audit_metadata=audit_metadata,
                audit_id=audit_id,
            )
            raise
    if not _INFERENCE_SEMAPHORE.acquire(timeout=effective_queue_timeout):
        audit_metadata["inference_queue_wait_ms"] = round(
            (time.monotonic() - queue_started) * 1000, 3
        )
        _log_inference_result(
            model,
            started,
            effective_timeout,
            "inference_capacity_exhausted",
            "bounded_inference_queue_timeout",
            audit_metadata=audit_metadata,
            audit_id=audit_id,
        )
        raise HTTPException(
            status_code=503,
            detail={
                "code": "inference_capacity_exhausted",
                "message": "AI assistance is busy. Your saved care information has not changed. Please try again shortly.",
            },
            headers={"Retry-After": "5"},
        )
    audit_metadata["inference_queue_wait_ms"] = round(
        (time.monotonic() - queue_started) * 1000, 3
    )
    failure_category = None
    failure_reason = None
    # Ollama can expose /api/tags before its lazily-started llama-server has
    # finished loading the model. Retry bounded connection-establishment
    # failures during that cold-start window, plus one short retry for transient
    # overload/server HTTP responses. Do not retry missing-model/request errors
    # or inference timeouts, and never treat a failed attempt as a saved care fact.
    try:
        retry_seconds = max(0.0, min(float(os.getenv("OLLAMA_STARTUP_RETRY_SECONDS", str(effective_timeout))), 180.0))
    except (TypeError, ValueError):
        retry_seconds = 45.0
    # One monotonic deadline bounds the complete invocation, including cold-start
    # retries and transient HTTP retries. Socket timeouts are per-attempt only.
    retry_budget = min(retry_seconds, effective_timeout)
    retry_deadline = time.monotonic() + retry_budget
    last_startup_error = None
    last_retry_error = None
    transient_http_retry_used = False
    attempt_count = 0
    result = None
    try:
        while True:
            remaining = retry_deadline - time.monotonic()
            if attempt_count > 0 and remaining <= 0:
                if last_startup_error is not None:
                    raise last_startup_error
                if last_retry_error is not None:
                    raise last_retry_error
                raise TimeoutError("Qwen invocation deadline exhausted")
            attempt_count += 1
            audit_metadata["attempt_count"] = attempt_count
            audit_metadata["transient_http_retry_used"] = transient_http_retry_used
            attempt_timeout = effective_timeout if attempt_count == 1 else min(effective_timeout, remaining)
            try:
                with urllib.request.urlopen(request, timeout=attempt_timeout) as response:
                    result = json.loads(response.read().decode("utf-8"))
                break
            except urllib.error.HTTPError as exc:
                # One bounded retry covers transient startup/overload responses.
                # Missing-model and request errors remain immediate failures.
                if exc.code in {429, 500, 502, 503, 504} and not transient_http_retry_used:
                    transient_http_retry_used = True
                    last_retry_error = exc
                    retry_after = None
                    try:
                        retry_after = float(exc.headers.get("Retry-After", "0.5"))
                    except (AttributeError, TypeError, ValueError):
                        retry_after = 0.5
                    retry_delay = max(0.0, min(retry_after, 2.0))
                    exc.close()
                    remaining = retry_deadline - time.monotonic()
                    if remaining <= 0:
                        raise
                    if retry_delay:
                        time.sleep(min(retry_delay, remaining))
                    continue
                raise
            except urllib.error.URLError as exc:
                reason = getattr(exc, "reason", exc)
                retryable_startup_failure = isinstance(
                    reason,
                    (
                        ConnectionRefusedError,
                        ConnectionResetError,
                        ConnectionAbortedError,
                        BrokenPipeError,
                        http.client.RemoteDisconnected,
                    ),
                )
                remaining = retry_deadline - time.monotonic()
                if not retryable_startup_failure or remaining <= 0:
                    raise
                last_startup_error = exc
                logger.info("Local Qwen runtime is still starting; retrying inference connection")
                time.sleep(min(1.0, remaining))
            except (
                ConnectionRefusedError,
                ConnectionResetError,
                ConnectionAbortedError,
                BrokenPipeError,
                http.client.RemoteDisconnected,
            ) as exc:
                # urllib may surface connection-establishment failures directly.
                remaining = retry_deadline - time.monotonic()
                if remaining <= 0:
                    raise
                last_startup_error = exc
                logger.info("Local Qwen runtime is still starting; retrying inference connection")
                time.sleep(min(1.0, remaining))

    except urllib.error.HTTPError as exc:
        _mark_inference_unverified(model)
        failure_category = "upstream_http_error"
        failure_reason = f"http_{exc.code}"
        # Ollama uses HTTP 404 for an absent model. Preserve this actionable
        # operational distinction without exposing upstream response contents.
        if exc.code == 404:
            try:
                upstream_error = json.loads(exc.read().decode("utf-8")).get("error", "")
            except (ValueError, UnicodeError, OSError):
                upstream_error = ""
            if "model" in str(upstream_error).casefold() and any(
                marker in str(upstream_error).casefold()
                for marker in ("not found", "not installed", "does not exist")
            ):
                failure_category = "model_not_installed"
                failure_reason = "configured_model_missing"
                _log_inference_result(model, started, effective_timeout, failure_category, failure_reason, audit_metadata=audit_metadata, audit_id=audit_id)
                raise HTTPException(
                    status_code=503,
                    detail={"code": failure_category, "reason": failure_reason, "message": "SolenOS AI assistance is unavailable."},
                ) from exc
        _log_inference_result(model, started, effective_timeout, failure_category, failure_reason, audit_metadata=audit_metadata, audit_id=audit_id)
        raise HTTPException(
            status_code=503,
            detail={"code": failure_category, "reason": failure_reason, "message": "SolenOS AI assistance is unavailable."},
        ) from exc
    except (
        ConnectionRefusedError,
        ConnectionResetError,
        ConnectionAbortedError,
        BrokenPipeError,
        http.client.RemoteDisconnected,
    ) as exc:
        _mark_inference_unverified(model)
        failure_category, failure_reason = "runtime_unreachable", type(exc).__name__
        _log_inference_result(model, started, effective_timeout, failure_category, failure_reason, audit_metadata=audit_metadata, audit_id=audit_id)
        raise HTTPException(status_code=503, detail={"code": failure_category, "reason": failure_reason, "message": "SolenOS AI assistance is unavailable."}) from exc
    except http.client.HTTPException as exc:
        # A truncated or malformed HTTP message is an upstream protocol
        # failure, not an uncaught server error and never a successful answer.
        _mark_inference_unverified(model)
        failure_category, failure_reason = "invalid_upstream_response", type(exc).__name__
        _log_inference_result(model, started, effective_timeout, failure_category, failure_reason, audit_metadata=audit_metadata, response_metadata=result if isinstance(result, dict) else None, audit_id=audit_id)
        raise HTTPException(status_code=502, detail={"code": failure_category, "reason": failure_reason, "message": "SolenOS AI assistance is unavailable."}) from exc
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        _mark_inference_unverified(model)
        failure_category, failure_reason = "invalid_upstream_response", type(exc).__name__
        _log_inference_result(model, started, effective_timeout, failure_category, failure_reason, audit_metadata=audit_metadata, audit_id=audit_id)
        raise HTTPException(status_code=502, detail={"code": failure_category, "reason": failure_reason, "message": "SolenOS AI assistance is unavailable."}) from exc
    except TimeoutError as exc:
        _mark_inference_unverified(model)
        failure_category, failure_reason = "inference_timeout", "socket_timeout"
        _log_inference_result(model, started, effective_timeout, failure_category, failure_reason, audit_metadata=audit_metadata, audit_id=audit_id)
        raise HTTPException(status_code=504, detail={"code": failure_category, "reason": failure_reason, "message": "SolenOS AI assistance is unavailable."}) from exc
    except urllib.error.URLError as exc:
        _mark_inference_unverified(model)
        if isinstance(getattr(exc, "reason", None), TimeoutError):
            failure_category, failure_reason = "inference_timeout", "url_timeout"
            _log_inference_result(model, started, effective_timeout, failure_category, failure_reason, audit_metadata=audit_metadata, audit_id=audit_id)
            raise HTTPException(status_code=504, detail={"code": failure_category, "reason": failure_reason, "message": "SolenOS AI assistance is unavailable."}) from exc
        failure_category, failure_reason = "runtime_unreachable", type(getattr(exc, "reason", exc)).__name__
        _log_inference_result(model, started, effective_timeout, failure_category, failure_reason, audit_metadata=audit_metadata, audit_id=audit_id)
        raise HTTPException(status_code=503, detail={"code": failure_category, "reason": failure_reason, "message": "SolenOS AI assistance is unavailable."}) from exc
    except (ValueError, OSError) as exc:
        _mark_inference_unverified(model)
        failure_category, failure_reason = "runtime_error", type(exc).__name__
        _log_inference_result(model, started, effective_timeout, failure_category, failure_reason, audit_metadata=audit_metadata, audit_id=audit_id)
        raise HTTPException(status_code=503, detail={"code": failure_category, "reason": failure_reason, "message": "SolenOS AI assistance is unavailable."}) from exc
    finally:
        _INFERENCE_SEMAPHORE.release()
    # Treat a syntactically valid JSON response with an unexpected shape as
    # an upstream protocol failure. Calling .get() on a list, null, or scalar
    # here would otherwise escape as an unhandled AttributeError and surface
    # as a generic 500 to the caregiver.
    message = result.get("message") if isinstance(result, dict) else None
    if not isinstance(message, dict):
        _mark_inference_unverified(model)
        failure_category, failure_reason = "invalid_upstream_response", "unexpected_response_shape"
        _log_inference_result(model, started, effective_timeout, failure_category, failure_reason, audit_metadata=audit_metadata, audit_id=audit_id)
        raise HTTPException(status_code=502, detail={"code": failure_category, "reason": failure_reason, "message": "SolenOS AI assistance is unavailable."})
    response_role = message.get("role")
    if response_role is not None and (
        not isinstance(response_role, str) or response_role.strip().casefold() != "assistant"
    ):
        _mark_inference_unverified(model)
        failure_category, failure_reason = "invalid_upstream_response", "unexpected_message_role"
        _log_inference_result(
            model, started, effective_timeout, failure_category, failure_reason,
            audit_metadata=audit_metadata, response_metadata=result, audit_id=audit_id,
        )
        raise HTTPException(
            status_code=502,
            detail={
                "code": failure_category,
                "reason": failure_reason,
                "message": "SolenOS could not verify the AI response format. No answer was accepted.",
            },
        )
    # When Ollama identifies the model that actually served the request,
    # require it to match the configured model. Missing metadata remains
    # backward-compatible; an explicit mismatch is never accepted.
    response_model = result.get("model")
    if response_model is not None:
        if not isinstance(response_model, str) or response_model.strip().casefold() != model.casefold():
            _mark_inference_unverified(model)
            failure_category, failure_reason = "unexpected_model_response", "configured_model_mismatch"
            response_metadata = dict(result)
            response_metadata["response_model_mismatch"] = True
            _log_inference_result(
                model, started, effective_timeout, failure_category, failure_reason,
                audit_metadata=audit_metadata, response_metadata=response_metadata, audit_id=audit_id,
            )
            raise HTTPException(
                status_code=502,
                detail={
                    "code": failure_category,
                    "reason": failure_reason,
                    "message": "SolenOS could not verify which AI model produced this response. No answer was accepted.",
                },
            )
        audit_metadata["response_model"] = response_model.strip()
    # Ollama can return a syntactically valid assistant message when generation
    # stopped before completion (for example, the output-token limit was reached).
    # Non-streaming requests must not be reported as successful in that case.
    # Older compatible Ollama responses may omit these metadata fields, so only
    # explicit incomplete/invalid completion metadata is rejected.
    done = result.get("done")
    done_reason = result.get("done_reason")
    invalid_done = done is not None and not isinstance(done, bool)
    invalid_done_reason = done_reason is not None and not isinstance(done_reason, str)
    generation_was_cut_off = isinstance(done_reason, str) and done_reason.casefold() == "length"
    if invalid_done or invalid_done_reason or done is False or generation_was_cut_off:
        _mark_inference_unverified(model)
        failure_category = "incomplete_model_response"
        if done is False:
            failure_reason = "generation_not_completed"
        elif generation_was_cut_off:
            failure_reason = "generation_limit_reached"
        else:
            failure_reason = "invalid_completion_metadata"
        _log_inference_result(model, started, effective_timeout, failure_category, failure_reason, audit_metadata=audit_metadata, response_metadata=result, audit_id=audit_id)
        raise HTTPException(
            status_code=502,
            detail={
                "code": failure_category,
                "reason": failure_reason,
                "message": "SolenOS could not confirm that the AI response finished. No answer was accepted.",
            },
        )
    content = message.get("content")
    if not isinstance(content, str) or not content.strip():
        _mark_inference_unverified(model)
        failure_category, failure_reason = "empty_model_response", "missing_message_content"
        _log_inference_result(model, started, effective_timeout, failure_category, failure_reason, audit_metadata=audit_metadata, audit_id=audit_id)
        raise HTTPException(status_code=502, detail={"code": failure_category, "reason": failure_reason, "message": "SolenOS AI assistance is unavailable."})
    _log_persisted = _log_inference_result(
        model, started, effective_timeout, None, None,
        audit_metadata=audit_metadata, response_metadata=result, audit_id=audit_id,
    )
    if not _log_persisted:
        _mark_inference_unverified(model)
        raise HTTPException(
            status_code=503,
            detail={
                "code": "inference_audit_unavailable",
                "message": "SolenOS could not securely record this AI response. No answer was delivered.",
            },
        )
    _mark_inference_verified(model)
    return content.strip()



def _expand_quote_to_source_sentence(source: str, quote: str) -> str:
    """Expand a model-selected substring to its exact containing source sentence."""
    if not quote or source.count(quote) != 1:
        return quote
    for match in re.finditer(r"[^.!?]+(?:[.!?]|$)", source, flags=re.DOTALL):
        sentence = match.group(0).strip()
        if quote not in sentence:
            continue
        sentence = re.sub(r"^\[Page\s+\d+\]\s*", "", sentence).strip()
        if quote in sentence and len(sentence) <= 1000:
            return sentence
        break
    return quote


_NEGATION_PATTERN = re.compile(
    r"\b(?:no|not|never|neither|nor|without|denies|denied|doesn't|didn't|isn't|wasn't|weren't|haven't|hasn't|hadn't|cannot|can't|couldn't|wouldn't|won't)\b",
    flags=re.IGNORECASE,
)
_NEGATION_CLAUSE_BOUNDARY = re.compile(
    r"(?<=[.!?;])\s+|,\s+|\b(?:but|however|yet)\b",
    flags=re.IGNORECASE,
)


_UNCERTAINTY_PATTERN = re.compile(
    r"\b(?:may|might|could|possibly|possible|suspected|suspects|seems|seemed|appears|appeared|perhaps|likely|unlikely|unclear|uncertain|reportedly)\b",
    flags=re.IGNORECASE,
)


def _claim_preserves_source_qualifiers(claim: str, source_quote: str) -> bool:
    """Reject extractive claims that drop negation or uncertainty in their clause."""
    if not claim or claim not in source_quote:
        return False
    clause = next(
        (part for part in _NEGATION_CLAUSE_BOUNDARY.split(source_quote) if claim in part),
        None,
    )
    if clause is None:
        return False
    if _NEGATION_PATTERN.search(clause) and not _NEGATION_PATTERN.search(claim):
        return False
    if _UNCERTAINTY_PATTERN.search(clause) and not _UNCERTAINTY_PATTERN.search(claim):
        return False
    return True


def extract_review_candidates(
    source_text: str,
    *,
    source_event_id: str,
    source_evidence_id: str | None = None,
    workflow_id: str = "care_claim_extraction",
    audit_context: dict | None = None,
) -> dict:
    """Return verbatim-grounded review candidates under the correct source workflow."""
    if workflow_id not in {"care_claim_extraction", "daily_capture", "daily_capture_extraction", "document_candidate_extraction"}:
        raise ValueError("unsupported_candidate_extraction_workflow")
    bounded_source = (source_text or "").strip()
    if len(bounded_source) > 12_000:
        raise HTTPException(
            status_code=413,
            detail={
                "code": "candidate_source_exceeds_limit",
                "message": "This source is too long for one extraction pass. Split it into smaller reviewed sections; no text was truncated or sent to the model.",
            },
        )
    if not bounded_source:
        return {"observations": [], "open_questions": []}

    messages = [
        {
            "role": "system",
            "content": (
                f"SOLENOS_WORKFLOW_ID: {workflow_id}. "
                "Extract explicit care statements from clinician, caregiver, or patient source text; outputs are "
                "source claims for caregiver review, not verified findings. "
                'Return JSON only: {"observations":[{"subject":"string","observation":"string","source_quote":"exact source substring","event_time_quote":"exact time phrase from source_quote or empty string","behavioral_context":{"preceding_activity":"exact phrase or empty string","environment":"exact phrase or empty string","noise":"exact phrase or empty string","lighting":"exact phrase or empty string","temperature":"exact phrase or empty string","location":"exact phrase or empty string","people_present":"exact phrase or empty string","caregiver_approach":"exact phrase or empty string","communication":"exact phrase or empty string","routine_change":"exact phrase or empty string","intervention":"exact phrase or empty string","outcome":"exact phrase or empty string","possible_discomfort":"exact phrase or empty string","duration":"exact phrase or empty string","intensity":"exact phrase or empty string","caregiver_impact":"exact phrase or empty string","supervision_requirement":"exact phrase or empty string","care_task_difficulty":"exact phrase or empty string"}}],"open_questions":["string"]}. '
                "Never infer diagnosis, cause, risk, or treatment change. Never turn these statements into a clinical conclusion, " 
                "recommendation, prescription, or active instruction. Do extract a diagnosis, medication "
                "discontinuation, dosage transition, or current/discharge discrepancy only as a review-required "
                "source claim, never as a clinical conclusion, recommendation, prescription, or active instruction. "
                "For behavioural observations, also extract only explicitly stated circumstances: what happened immediately before, activity, environment, noise, lighting, temperature, location, people present, caregiver approach, communication, routine change, intervention tried, reported response/outcome, possible discomfort, duration, intensity, explicit caregiver impact, changes in supervision needs, and difficulty providing care. Each non-empty behavioral_context value must be an exact substring of source_quote; never infer a missing context value, and use an empty string when not explicitly stated. Do not label any context as a trigger or cause. " 
                "Topics: mobility/transfers/falls; intake/appetite; sleep/mood/behaviour; pain/continence/communication; "
                "daily activities; medications/diagnoses/allergies; appointments/instructions; caregiver/patient "
                "observations. Include neutral and positive facts; do not rank/omit; keep observations separate. "
                "Copy a complete local clause/sentence exactly into source_quote; subject and observation must be "
                "verbatim substrings of that quote. Do not paraphrase, normalize, add details, or merge clauses/people. "
                "Preserve who reported/observed, time wording, negation, uncertainty/hedges, and qualifiers "
                "(previously, discontinued, currently, seemed, yesterday, last night); never clip them. "
                "event_time_quote must be copied character-for-character from source_quote; use an empty string when no event time is stated. "
                "Do not convert relative or approximate time wording into an exact calendar date; do not confuse event time with this record's submission time. "
                "Multiple patient identities: no observations; ask caregiver to separate records. "
                "No supported statements: empty observations. Ask at most three questions; ignore greetings/small talk."
            ),
        },
        {"role": "user", "content": "Source text to review:\n" + bounded_source},
    ]
    # Ollama's native JSON mode avoids fragile prompt-only formatting while
    # keeping source-quote validation as the final authority boundary.
    trusted_audit_context = dict(audit_context) if isinstance(audit_context, dict) else {}
    if source_event_id:
        trusted_audit_context.setdefault("source_event_ids", [source_event_id])
    if source_evidence_id:
        trusted_audit_context.setdefault("source_evidence_ids", [source_evidence_id])
    raw = qwen_chat(
        messages,
        response_format="json",
        options={"temperature": 0, "num_predict": 384},
        audit_context=trusted_audit_context,
    )
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError) as exc:
        raise HTTPException(
            status_code=503,
            detail="Qwen returned an invalid candidate structure; no candidate was returned.",
        ) from exc
    if not isinstance(parsed, dict) or not isinstance(parsed.get("observations"), list):
        raise HTTPException(
            status_code=503,
            detail="Qwen returned an invalid candidate structure; no candidate was saved.",
        )

    observations = []
    unresolved_subjects: list[str] = []
    seen_candidate_keys: set[tuple[str, str, str]] = set()
    pronoun_only_subject = re.compile(
        r"^(?:i|we|you|he|she|they|it|me|us|him|her|them|myself|ourselves|"
        r"yourself|yourselves|himself|herself|itself|themselves)$",
        re.IGNORECASE,
    )
    for item in parsed["observations"][:12]:
        if not isinstance(item, dict):
            continue
        subject = item.get("subject")
        observation = item.get("observation")
        quote = item.get("source_quote")
        if not all(isinstance(value, str) and value.strip() for value in (subject, observation, quote)):
            continue
        # A pronoun is not a stable care-recipient identity. This extraction
        # boundary has no authenticated entity map or conversation antecedent,
        # so retain it as an unresolved clarification rather than attributing
        # the event to the wrong person.
        if pronoun_only_subject.fullmatch(subject.strip()):
            pronoun = subject.strip()
            if pronoun.casefold() not in {value.casefold() for value in unresolved_subjects}:
                unresolved_subjects.append(pronoun)
            continue
        if quote not in bounded_source:
            continue
        quote = _expand_quote_to_source_sentence(bounded_source, quote)
        event_time_quote = item.get("event_time_quote", "")
        if not isinstance(event_time_quote, str):
            continue
        event_time_quote = event_time_quote.strip()
        if event_time_quote and event_time_quote not in quote:
            continue
        if (
            observation.strip() not in quote
            or subject.strip().casefold() not in quote.casefold()
            or not _claim_preserves_source_qualifiers(observation.strip(), quote)
        ):
            continue
        # Preserve explicit source statements (including diagnoses and stated causes)
        # as review-only candidates. The exact-quote and substring checks above are
        # the authority boundary; lexical suppression would erase documented history.
        if any(term in observation.casefold() for term in ("should increase dose", "should stop medication")):
            continue
        raw_context = item.get("behavioral_context")
        behavioral_context = {}
        allowed_context_keys = {
            "preceding_activity", "environment", "noise", "lighting", "temperature",
            "location", "people_present", "caregiver_approach", "communication",
            "routine_change", "intervention", "outcome", "possible_discomfort",
            "duration", "intensity", "caregiver_impact", "supervision_requirement", "care_task_difficulty",
        }
        if isinstance(raw_context, dict):
            for key in allowed_context_keys:
                value = raw_context.get(key)
                if isinstance(value, str) and value.strip() and value.strip() in quote:
                    behavioral_context[key] = value.strip()[:240]
        candidate = {
            "subject": subject.strip()[:120],
            "observation": observation.strip()[:500],
            "source_quote": quote,
            "event_time_quote": event_time_quote or None,
            "review_status": "pending_review",
            "source_event_id": source_event_id,
            "behavioral_context": behavioral_context,
        }
        if source_evidence_id:
            candidate["source_evidence_id"] = source_evidence_id
        candidate_key = (
            candidate["subject"].casefold(),
            candidate["observation"].casefold(),
            candidate["source_quote"],
        )
        if candidate_key in seen_candidate_keys:
            continue
        seen_candidate_keys.add(candidate_key)
        observations.append(candidate)

    # Small deterministic recovery for explicit tentative condition statements.
    # The configured model remains mandatory and supplies the primary extraction;
    # this guard only preserves a source sentence the model omitted. It never
    # diagnoses, infers a condition, or writes to the care record. The exact
    # sentence remains a pending caregiver-review candidate.
    existing_quotes = {item["source_quote"] for item in observations}
    tentative_condition_pattern = re.compile(
        r"\b(?:suspects?|suspected|possible|possibly|probable|likely|unlikely|may have|might have|could have)\s+"
        r"(?P<subject>(?:[A-Za-z][A-Za-z'-]*\s+){0,4}[A-Za-z][A-Za-z'-]*)",
        re.IGNORECASE,
    )
    for match in tentative_condition_pattern.finditer(bounded_source):
        if len(observations) >= 12:
            break
        subject = match.group("subject").strip(" .,:;")
        observation = match.group(0).strip(" .,:;")
        if not subject or not re.search(
            r"\b(?:pneumonia|infection|disease|condition|diagnosis|symptom|illness|"
            r"allergy|fracture|stroke|sepsis|tumou?r|cancer|dementia|parkinson)\b",
            subject,
            re.IGNORECASE,
        ):
            continue
        quote = _expand_quote_to_source_sentence(bounded_source, match.group(0))
        if not quote or quote in existing_quotes:
            continue
        if subject.casefold() not in quote.casefold() or observation not in quote:
            continue
        candidate = {
            "subject": subject[:120],
            "observation": observation[:500],
            "source_quote": quote,
            "review_status": "pending_review",
            "source_event_id": source_event_id,
            "extraction_method": "deterministic_explicit_uncertainty_source_match",
        }
        if source_evidence_id:
            candidate["source_evidence_id"] = source_evidence_id
        observations.append(candidate)
        existing_quotes.add(quote)
        if len(observations) >= 12:
            break

    questions = parsed.get("open_questions", [])
    if not isinstance(questions, list):
        questions = []
    clean_questions = [
        f"Who does “{pronoun}” refer to in this care update?"
        for pronoun in unresolved_subjects[:3]
    ]
    for question in questions:
        if len(clean_questions) >= 3:
            break
        if isinstance(question, str) and question.strip():
            normalized_question = question.strip()[:300]
            # Open questions are model-authored caregiver copy, unlike the
            # verbatim subject/observation/source_quote fields above.
            if contains_internal_caregiver_language(normalized_question):
                continue
            if normalized_question not in clean_questions:
                clean_questions.append(normalized_question)
    return {"observations": observations, "open_questions": clean_questions}





def extract_companion_care_candidates(source_text: str, *, audit_context: dict | None = None) -> dict:
    """Identify possible care observations; every returned candidate is an exact source quotation."""
    source = (source_text or "").strip()
    if len(source) > 4_000:
        raise HTTPException(
            status_code=413,
            detail={
                "code": "companion_update_source_exceeds_limit",
                "message": "This message is too long for one care-update review pass. The original conversation remains unchanged; no text was truncated or sent for extraction.",
            },
        )
    if not source:
        return {"observations": []}
    raw = qwen_chat(
        [
            {
                "role": "system",
                "content": (
                    "SOLENOS_WORKFLOW_ID: companion_care_update. "
                    "Identify whether the caregiver's own message contains meaningful new information "
                    "about an actual person's care, condition, experience, or observed behaviour. "
                    "Do not classify greetings, ordinary conversation, general questions, advice requests, "
                    "hypotheticals, or discussion of a medical topic without a personal care observation. "
                    "Return JSON only in this exact shape: "
                    '{"observations":[{"source_quote":"exact verbatim substring from the caregiver message","event_time_quote":"exact verbatim time phrase from that quotation or empty string","behavioral_context":{"preceding_activity":"exact phrase or empty string","environment":"exact phrase or empty string","noise":"exact phrase or empty string","lighting":"exact phrase or empty string","temperature":"exact phrase or empty string","location":"exact phrase or empty string","people_present":"exact phrase or empty string","caregiver_approach":"exact phrase or empty string","communication":"exact phrase or empty string","routine_change":"exact phrase or empty string","intervention":"exact phrase or empty string","outcome":"exact phrase or empty string","possible_discomfort":"exact phrase or empty string","duration":"exact phrase or empty string","intensity":"exact phrase or empty string","caregiver_impact":"exact phrase or empty string","supervision_requirement":"exact phrase or empty string","care_task_difficulty":"exact phrase or empty string"}}]}. '
                    "Every source_quote and non-empty event_time_quote must be copied character-for-character from the message. "
                    "Do not paraphrase, summarize, infer, diagnose, infer causes, add dates or quantities, "
                    "or create clinical conclusions. For behaviour reports, also return only explicitly stated context fields "
                    "(preceding activity, environment, noise, lighting, temperature, location, people present, caregiver approach, "
                    "communication, routine change, intervention, outcome, possible discomfort, duration, intensity). "
                    "Every non-empty behavioural_context value must be an exact substring of source_quote. Use empty strings for unknowns. "
                    "Do not infer triggers or causes. Return an empty observations array when no meaningful "
                    "care information is explicitly reported. Do not use examples or fixed phrase matching."
                ),
            },
            {"role": "user", "content": source},
        ],
        response_format="json",
        options={"temperature": 0, "num_predict": 256},
        audit_context=audit_context,
    )
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError) as exc:
        raise HTTPException(status_code=503, detail="Care-update identification returned invalid structured output") from exc
    if not isinstance(parsed, dict) or not isinstance(parsed.get("observations"), list):
        raise HTTPException(status_code=503, detail="Care-update identification returned an invalid structure")
    observations = []
    seen = set()
    for item in parsed["observations"][:8]:
        quote = item.get("source_quote") if isinstance(item, dict) else None
        if not isinstance(quote, str):
            continue
        quote = quote.strip()
        if len(quote) < 8 or quote not in source or quote in seen:
            continue
        event_time_quote = item.get("event_time_quote") if isinstance(item.get("event_time_quote"), str) else ""
        event_time_quote = event_time_quote.strip()
        if event_time_quote and (event_time_quote not in quote or event_time_quote not in source):
            event_time_quote = ""
        seen.add(quote)
        raw_context = item.get("behavioral_context")
        behavioral_context = {}
        allowed_context_keys = {
            "preceding_activity", "environment", "noise", "lighting", "temperature",
            "location", "people_present", "caregiver_approach", "communication",
            "routine_change", "intervention", "outcome", "possible_discomfort",
            "duration", "intensity", "caregiver_impact", "supervision_requirement", "care_task_difficulty",
        }
        if isinstance(raw_context, dict):
            for key in allowed_context_keys:
                value = raw_context.get(key)
                if isinstance(value, str) and value.strip() and value.strip() in quote:
                    behavioral_context[key] = value.strip()[:240]
        observations.append({
            "source_quote": quote,
            "event_time_quote": event_time_quote or None,
            "behavioral_context": behavioral_context,
        })
    return {"observations": observations}


def _log_inference_result(
    model: str,
    started: float,
    timeout: float,
    error_category: str | None,
    failure_reason: str | None,
    *,
    audit_metadata: dict | None = None,
    response_metadata: dict | None = None,
    audit_id: str | None = None,
) -> bool:
    """Persist and emit metadata only; never include prompts, replies or care content."""
    elapsed_ms = round((time.monotonic() - started) * 1000)
    response_metadata = response_metadata if isinstance(response_metadata, dict) else {}
    metadata = {
        **(audit_metadata or {}),
        "model": model,
        "timeout_seconds": timeout,
        "timed_out": error_category == "inference_timeout",
        "upstream_error_category": error_category,
        "failure_reason": failure_reason,
        "done": response_metadata.get("done") if isinstance(response_metadata.get("done"), bool) else None,
        "done_reason": response_metadata.get("done_reason") if isinstance(response_metadata.get("done_reason"), str) else None,
        "upstream_total_duration_ns": response_metadata.get("total_duration") if isinstance(response_metadata.get("total_duration"), int) else None,
        "upstream_load_duration_ns": response_metadata.get("load_duration") if isinstance(response_metadata.get("load_duration"), int) else None,
    }
    prompt_tokens = response_metadata.get("prompt_eval_count")
    output_tokens = response_metadata.get("eval_count")
    if audit_id:
        persisted = _complete_inference_metric(
            audit_id,
            latency_ms=elapsed_ms,
            input_tokens=prompt_tokens if isinstance(prompt_tokens, int) else None,
            output_tokens=output_tokens if isinstance(output_tokens, int) else None,
            outcome="failed" if error_category else "succeeded",
            metrics_json=metadata,
        )
        metric_id = audit_id
    else:
        metric = AIInferenceMetric(
            id=str(uuid.uuid4()),
            person_id=(audit_metadata or {}).get("person_id"),
            job_id=(audit_metadata or {}).get("job_id"),
            output_id=(audit_metadata or {}).get("output_id"),
            latency_ms=elapsed_ms,
            input_tokens=prompt_tokens if isinstance(prompt_tokens, int) else None,
            output_tokens=output_tokens if isinstance(output_tokens, int) else None,
            total_tokens=prompt_tokens + output_tokens if isinstance(prompt_tokens, int) and isinstance(output_tokens, int) else None,
            outcome="failed" if error_category else "succeeded",
            metrics_json=metadata,
        )
        # Capture the scalar identifier before persistence closes its SQLAlchemy
        # session. The ORM instance may be expired/detached after commit.
        metric_id = metric.id
        persisted = _persist_inference_metric(metric)
    logger.info(json.dumps({
        "event": "qwen_inference",
        "inference_audit_id": metric_id,
        "model": model,
        "duration_ms": elapsed_ms,
        "timeout_seconds": timeout,
        "timed_out": error_category == "inference_timeout",
        "upstream_error_category": error_category,
        "failure_reason": failure_reason,
        "audit_persisted": persisted,
        "outcome": "failed" if error_category else "succeeded",
    }, separators=(",", ":")))
    return persisted


def qwen_installation_status() -> dict:
    """Read the atomic startup state file without exposing host paths or log contents."""
    state_path = os.getenv("QWEN_INSTALL_STATE_FILE", "/tmp/qwen-installation-status.json")
    try:
        with open(state_path, "r", encoding="utf-8") as handle:
            state = json.load(handle)
        status = state.get("state")
        if status not in {"not_started", "downloading", "installed", "failed"}:
            raise ValueError("invalid_state")
        return {
            "state": status,
            "model": str(state.get("model") or get_ollama_config()[1]),
            "updated_at": state.get("updated_at"),
            "failure_reason": state.get("failure_reason") if status == "failed" else None,
        }
    except FileNotFoundError:
        return {"state": "not_started", "model": os.getenv("OLLAMA_MODEL", "qwen3.5:4b"), "updated_at": None, "failure_reason": None}
    except Exception:
        logger.exception("Could not read Qwen installation state")
        return {"state": "failed", "model": os.getenv("OLLAMA_MODEL", "qwen3.5:4b"), "updated_at": None, "failure_reason": "state_file_unreadable"}


def qwen_readiness_status(force: bool = False) -> dict:
    """Report installation and runtime inventory only; never run inference in health polling.

    A successful /api/tags response proves the configured model is installed and
    the Ollama runtime is reachable. It does not prove that inference succeeds.
    Actual Companion requests and explicit evaluation workflows are the only
    inference evidence.
    """
    now = time.monotonic()
    cached_at = float(_READINESS_CACHE.get("checked_at") or 0.0)
    cached = _READINESS_CACHE.get("result")
    if not force and cached and now - cached_at < 15.0:
        return dict(cached)

    installation = qwen_installation_status()
    try:
        base, model, timeout = get_ollama_config()
        request = urllib.request.Request(
            base + "/api/tags",
            headers={"Accept": "application/json"},
            method="GET",
        )
        with urllib.request.urlopen(request, timeout=min(timeout, 5.0)) as response:
            inventory = json.loads(response.read().decode("utf-8"))
        # A successful HTTP response is not a valid Ollama inventory unless
        # its top-level JSON value is an object. Treat null, arrays and scalars
        # as an unavailable runtime instead of leaking AttributeError as HTTP 500.
        if not isinstance(inventory, dict):
            inventory = {}
        models = inventory.get("models")
        if not isinstance(models, list):
            result = {
                "available": False,
                "state": "runtime_unavailable",
                "model": model,
                "installation": installation,
                "model_installed": False,
                "runtime_available": True,
                "inference_verified": False,
                "inference_status": "not_verified",
                "failure_reason": "invalid_model_inventory",
            }
        else:
            names = [str(item.get("name", "")) for item in models if isinstance(item, dict)]
            installed = model in names
            if not installed:
                result = {
                    "available": False,
                    "state": "model_not_installed",
                    "model": model,
                    "installation": installation,
                    "model_installed": False,
                    "runtime_available": True,
                    "inference_verified": False,
                    "inference_status": "not_verified",
                    "failure_reason": "configured_model_missing",
                }
            else:
                verified_at = float(_INFERENCE_VERIFICATION_CACHE.get("verified_at") or 0.0)
                inference_verified = (
                    _INFERENCE_VERIFICATION_CACHE.get("model") == model
                    and verified_at > 0
                    and now - verified_at <= 120.0
                )
                result = {
                    # Model inventory is not proof that the model can generate.
                    "available": inference_verified,
                    "state": "operational" if inference_verified else "runtime_available",
                    "model": model,
                    "installation": installation,
                    "model_installed": True,
                    "runtime_available": True,
                    "inference_verified": inference_verified,
                    "inference_status": "verified" if inference_verified else "not_verified",
                    "failure_reason": None,
                }
    except HTTPException as exc:
        detail = exc.detail if isinstance(exc.detail, dict) else {"reason": "configuration_unavailable"}
        result = {
            "available": False,
            "state": "runtime_unavailable",
            "model": os.getenv("OLLAMA_MODEL", "qwen3.5:4b"),
            "installation": installation,
            "model_installed": False,
            "runtime_available": False,
            "inference_verified": False,
            "inference_status": "not_verified",
            "failure_reason": detail.get("reason", "ollama_configuration_invalid"),
            "error_category": detail.get("code", "configuration_unavailable"),
        }
    except http.client.HTTPException as exc:
        result = {
            "available": False,
            "state": "runtime_unavailable",
            "model": os.getenv("OLLAMA_MODEL", "qwen3.5:4b"),
            "installation": installation,
            "model_installed": False,
            "runtime_available": False,
            "inference_verified": False,
            "inference_status": "not_verified",
            "failure_reason": type(exc).__name__,
            "error_category": "invalid_model_inventory",
        }
    except (urllib.error.URLError, TimeoutError, ValueError, OSError) as exc:
        result = {
            "available": False,
            "state": "runtime_unavailable",
            "model": os.getenv("OLLAMA_MODEL", "qwen3.5:4b"),
            "installation": installation,
            "model_installed": False,
            "runtime_available": False,
            "inference_verified": False,
            "inference_status": "not_verified",
            "failure_reason": type(exc).__name__,
            "error_category": "runtime_unreachable",
        }
    _READINESS_CACHE.update({"checked_at": now, "result": result})
    return dict(result)


def qwen_runtime_status() -> dict:
    """Return machine-readable installation state and current model inventory status."""
    installation = qwen_installation_status()
    try:
        base, model, timeout = get_ollama_config()
        request = urllib.request.Request(base + "/api/tags", headers={"Accept": "application/json"}, method="GET")
        with urllib.request.urlopen(request, timeout=min(timeout, 10.0)) as response:
            payload = json.loads(response.read().decode("utf-8"))
        # Keep runtime status fail-closed for syntactically valid but malformed
        # top-level JSON responses from the Ollama service.
        if not isinstance(payload, dict):
            payload = {}
        models = payload.get("models")
        if not isinstance(models, list):
            return {
                "available": False,
                "runtime_available": True,
                "model_installed": False,
                "inference_verified": False,
                "inference_status": "not_verified",
                "installation": installation,
                "error_category": "invalid_model_inventory",
                "failure_reason": "ollama_tags_missing_models",
            }
        names = [str(item.get("name", "")) for item in models if isinstance(item, dict)]
        if model not in names:
            return {
                "available": False,
                "runtime_available": True,
                "model_installed": False,
                "inference_verified": False,
                "inference_status": "not_verified",
                "installation": installation,
                "model": model,
                "error_category": "model_not_installed",
                "failure_reason": "configured_model_missing",
            }
        verified_at = float(_INFERENCE_VERIFICATION_CACHE.get("verified_at") or 0.0)
        inference_verified = (
            _INFERENCE_VERIFICATION_CACHE.get("model") == model
            and verified_at > 0
            and time.monotonic() - verified_at <= 120.0
        )
        return {
            "available": inference_verified,
            "runtime_available": True,
            "model_installed": True,
            "inference_verified": inference_verified,
            "inference_status": "verified" if inference_verified else "not_verified",
            "installation": installation,
            "model": model,
            "provider": "local_ollama",
            "inference_api": "ollama_native_http",
            "hosted_inference_api": False,
            "runtime": "bundled_railway_sidecar" if os.getenv("OLLAMA_SIDECAR_ENABLED", "").casefold() == "true" else "private_railway_service",
        }
    except HTTPException as exc:
        detail = exc.detail if isinstance(exc.detail, dict) else {}
        return {
            "available": False,
            "runtime_available": False,
            "model_installed": False,
            "inference_verified": False,
            "inference_status": "not_verified",
            "installation": installation,
            "model": os.getenv("OLLAMA_MODEL", "qwen3.5:4b"),
            "error_category": detail.get("code", "configuration_unavailable"),
            "failure_reason": detail.get("reason", "ollama_configuration_invalid"),
        }
    except http.client.HTTPException as exc:
        return {
            "available": False,
            "runtime_available": False,
            "model_installed": False,
            "inference_verified": False,
            "inference_status": "not_verified",
            "installation": installation,
            "model": os.getenv("OLLAMA_MODEL", "qwen3.5:4b"),
            "error_category": "invalid_model_inventory",
            "failure_reason": type(exc).__name__,
        }
    except (urllib.error.URLError, TimeoutError, ValueError, OSError) as exc:
        return {
            "available": False,
            "runtime_available": False,
            "model_installed": False,
            "inference_verified": False,
            "inference_status": "not_verified",
            "installation": installation,
            "model": os.getenv("OLLAMA_MODEL", "qwen3.5:4b"),
            "error_category": "runtime_unreachable",
            "failure_reason": type(exc).__name__,
        }
