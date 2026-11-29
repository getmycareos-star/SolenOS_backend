"""Request-scoped, privacy-safe database runtime measurements.

The ContextVar carries a mutable, lock-protected accumulator so measurements
remain visible when FastAPI executes synchronous handlers in worker threads.
SQL text, parameters, rows and care-related identifiers are never captured.
"""
from __future__ import annotations

from contextvars import ContextVar
from threading import Lock
from typing import Callable


class RequestDatabaseMetrics:
    def __init__(self) -> None:
        self._duration_ms = 0.0
        self._query_count = 0
        self._pool_checkout_count = 0
        self._pool_lease_duration_ms = 0.0
        self._lock = Lock()

    def record(self, duration_ms: float) -> None:
        with self._lock:
            self._duration_ms += max(0.0, float(duration_ms))
            self._query_count += 1

    def record_pool_checkout(self) -> None:
        with self._lock:
            self._pool_checkout_count += 1

    def record_pool_lease(self, duration_ms: float) -> None:
        with self._lock:
            self._pool_lease_duration_ms += max(0.0, float(duration_ms))

    def snapshot(self) -> tuple[float, int]:
        with self._lock:
            return self._duration_ms, self._query_count

    def snapshot_details(self) -> tuple[float, int, int, float]:
        with self._lock:
            return (
                self._duration_ms,
                self._query_count,
                self._pool_checkout_count,
                self._pool_lease_duration_ms,
            )


request_database_metrics: ContextVar[RequestDatabaseMetrics | None] = ContextVar(
    "solenos_request_database_metrics", default=None
)

_pool_metrics_provider: Callable[[], dict[str, int]] | None = None


def record_database_query(duration_ms: float) -> None:
    metrics = request_database_metrics.get()
    if metrics is not None:
        metrics.record(duration_ms)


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
