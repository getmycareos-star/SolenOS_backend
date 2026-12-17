"""Provider-neutral, bounded Companion inference execution and telemetry."""
from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import time
from typing import Any

from fastapi import HTTPException

from app.services.conversation_orchestrator import execute_conversation_turn

logger = logging.getLogger(__name__)

COMPANION_MAX_TURN_QUEUE_SECONDS = 2.5
COMPANION_RESPONSE_RESERVE_SECONDS = 4.0

def _companion_inference_timeout_seconds() -> float:
    """Keep one Companion model attempt inside the shared gateway budget."""
    try:
        configured = float(os.getenv("SOLENOS_COMPANION_TIMEOUT_SECONDS", "16"))
    except (TypeError, ValueError):
        configured = 16.0
    if not math.isfinite(configured):
        configured = 16.0
    return max(1.0, min(configured, 16.0))


def _companion_request_budget_seconds() -> float:
    """Return SolenOS's bounded HTTP turn budget, independent of model provider."""
    try:
        configured = float(os.getenv("SOLENOS_COMPANION_REQUEST_BUDGET_SECONDS", "22"))
    except (TypeError, ValueError):
        configured = 22.0
    if not math.isfinite(configured):
        configured = 22.0
    return max(10.0, min(configured, 22.0))


def _companion_inference_deadlines(request_started: float) -> tuple[float, float] | None:
    """Reserve time for retrieval, deterministic fallback and response persistence."""
    elapsed = max(0.0, time.perf_counter() - request_started)
    remaining = _companion_request_budget_seconds() - elapsed - COMPANION_RESPONSE_RESERVE_SECONDS
    # Below two seconds, starting a model call is more likely to produce a
    # disconnected request than a useful caregiver response. Use safe fallback.
    if remaining < 2.0:
        return None
    queue_timeout = min(COMPANION_MAX_TURN_QUEUE_SECONDS, remaining * 0.15)
    inference_timeout = min(_companion_inference_timeout_seconds(), remaining - queue_timeout)
    if inference_timeout < 1.0:
        return None
    return inference_timeout, queue_timeout


def run_companion_model(
    base: str,
    model: str,
    messages: list[dict],
    options: dict | None = None,
    audit_context: dict | None = None,
    timeout_seconds: float | None = None,
    queue_timeout_seconds: float | None = None,
    request_started: float | None = None,
) -> str:
    # Every initial and corrective Companion inference shares the same
    # request-start deadline. Recompute before each queue acquisition so a
    # repair pass cannot restart the full model allowance.
    if request_started is not None:
        deadlines = _companion_inference_deadlines(request_started)
        if deadlines is None:
            raise HTTPException(
                status_code=503,
                detail={
                    "code": "companion_request_budget_exhausted",
                    "message": "The care record took too long to prepare a safe response. No care information was changed. Please try again.",
                },
            )
        remaining_timeout, remaining_queue_timeout = deadlines
        timeout_seconds = (
            remaining_timeout if timeout_seconds is None
            else min(timeout_seconds, remaining_timeout)
        )
        queue_timeout_seconds = (
            remaining_queue_timeout if queue_timeout_seconds is None
            else min(queue_timeout_seconds, remaining_queue_timeout)
        )
    # Companion must not block a caregiver for the much longer background
    # extraction timeout. If the model is slow or unavailable, the route uses
    # its bounded, source-grounded deterministic response instead.
    # Keep the established injection seam for focused route tests while
    # routing the default implementation through SolenOS's provider registry.
    return qwen_chat(
        messages,
        timeout=(
            _companion_inference_timeout_seconds()
            if timeout_seconds is None else timeout_seconds
        ),
        # Companion shares one CPU-bound model with background workflows. Do
        # not let a chat request wait behind a long document/analysis inference;
        # return the existing safe fallback while preserving queue capacity.
        queue_timeout=(
            2.5 if queue_timeout_seconds is None else queue_timeout_seconds
        ),
        options=options,
        audit_context=audit_context,
    )


def run_companion_inference_with_metrics(
    request_id: str | None,
    model: str,
    messages: list[dict],
    options: dict,
    retrieval_duration_ms: float,
    audit_context: dict | None = None,
    timeout_seconds: float | None = None,
    queue_timeout_seconds: float | None = None,
    model_call: Any = None,
) -> str:
    """Log model-stage duration from the worker, even if the HTTP client disconnects."""
    started = time.perf_counter()
    try:
        reply = (model_call or run_companion_model)(
            "",
            model,
            messages,
            options,
            audit_context=audit_context,
            timeout_seconds=timeout_seconds,
            queue_timeout_seconds=queue_timeout_seconds,
        )
    except BaseException as exc:
        logger.warning(
            "solenos_companion_stage %s",
            json.dumps({
                "event": "companion_inference_worker_complete",
                "request_id": request_id,
                "duration_ms": round((time.perf_counter() - started) * 1000, 2),
                "retrieval_duration_ms": retrieval_duration_ms,
                "model": model,
                "outcome": "cancelled_or_error" if isinstance(exc, asyncio.CancelledError) else "error",
                "error_type": type(exc).__name__,
            }, separators=(",", ":")),
        )
        raise
    logger.info(
        "solenos_companion_stage %s",
        json.dumps({
            "event": "companion_inference_worker_complete",
            "request_id": request_id,
            "duration_ms": round((time.perf_counter() - started) * 1000, 2),
            "retrieval_duration_ms": retrieval_duration_ms,
            "model": model,
            "outcome": "success",
        }, separators=(",", ":")),
    )
    return reply

