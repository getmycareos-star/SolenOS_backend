"""Request-scoped, privacy-safe database runtime measurements.

Only aggregate query duration/count and pool occupancy are exposed. SQL text,
parameters, row contents and care-related identifiers are never captured.
"""
from __future__ import annotations

from contextvars import ContextVar
from typing import Callable

request_db_duration_ms: ContextVar[float] = ContextVar(
    "solenos_request_db_duration_ms", default=0.0
)
request_db_query_count: ContextVar[int] = ContextVar(
    "solenos_request_db_query_count", default=0
)

_pool_metrics_provider: Callable[[], dict[str, int]] | None = None


def record_database_query(duration_ms: float) -> None:
    request_db_duration_ms.set(
        request_db_duration_ms.get() + max(0.0, float(duration_ms))
    )
    request_db_query_count.set(request_db_query_count.get() + 1)


def configure_pool_metrics(provider: Callable[[], dict[str, int]]) -> None:
    global _pool_metrics_provider
    _pool_metrics_provider = provider


def current_pool_metrics() -> dict[str, int]:
    if _pool_metrics_provider is None:
        return {}
    try:
        return _pool_metrics_provider()
    except Exception:
        # Telemetry must never make a caregiver request fail.
        return {}
