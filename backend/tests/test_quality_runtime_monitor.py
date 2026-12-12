from __future__ import annotations

import hashlib
import importlib.util
import json
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SPEC = importlib.util.spec_from_file_location(
    "quality_runtime_monitor", ROOT / "backend/scripts/quality_runtime_monitor.py"
)
assert SPEC and SPEC.loader
MODULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODULE)

SHA = "a" * 40
START = datetime(2026, 12, 12, 10, tzinfo=timezone.utc)
END = datetime(2026, 12, 12, 11, tzinfo=timezone.utc)


def _policy():
    return json.loads((ROOT / "backend/quality/runtime_quality_policy.json").read_text())


def _event(index=1, **overrides):
    value = {
        "event": "http_request",
        "observed_at": "2026-12-12T10:30:00+00:00",
        "request_id": f"opaque-{index}",
        "method": "GET",
        "route": "/api/v1/health",
        "status_code": 200,
        "duration_ms": 120.0,
        "db_duration_ms": 20.0,
        "db_query_count": 1,
        "db_connection_checkout_count": 1,
        "db_connection_lease_ms": 30.0,
        "db_pool": {"size": 10, "checked_out": 2, "overflow": 0},
        "outcome": "success",
        "error_category": None,
        "deployment_commit": SHA,
    }
    value.update(overrides)
    return "solenos_http_request " + json.dumps(value)


def _evaluate(lines, policy=None):
    text = "\n".join(lines)
    return MODULE.evaluate_runtime_window(
        log_text=text,
        policy=policy or _policy(),
        expected_commit_sha=SHA,
        window_start=START,
        window_end=END,
        log_sha256=hashlib.sha256(text.encode()).hexdigest(),
        policy_sha256=hashlib.sha256((ROOT / "backend/quality/runtime_quality_policy.json").read_bytes()).hexdigest(),
    )


def test_draft_thresholds_only_produce_partial_measurement_and_never_pass():
    result = _evaluate([_event(i) for i in range(40)])
    assert result["status"] == "PARTIAL"
    assert result["reason"] == "threshold_policy_not_approved"
    assert result["request_count"] == 40
    assert result["p95_duration_ms"] == 120.0
    assert result["pool_metrics_coverage_rate"] == 1.0
    assert result["max_db_pool_checked_out"] == 2
    assert result["db_query_count_total"] == 40
    assert result["privacy"]["request_ids_in_report"] is False
    assert "opaque-1" not in json.dumps(result)


def test_missing_runtime_events_block_window():
    result = _evaluate([])
    assert result["status"] == "BLOCKED"
    assert result["request_count"] == 0
    assert result["policy_status"] == "draft"
    assert len(result["policy_sha256"]) == 64


def test_commit_mismatch_is_rejected():
    try:
        _evaluate([_event(deployment_commit="b" * 40)])
    except ValueError as exc:
        assert "does not match requested SHA" in str(exc)
    else:
        raise AssertionError("cross-deployment telemetry was accepted")


def test_sensitive_payload_field_is_rejected():
    try:
        _evaluate([_event(patient_note="synthetic text")])
    except ValueError as exc:
        assert "outside the privacy allowlist" in str(exc)
    else:
        raise AssertionError("sensitive telemetry field was accepted")


def test_concrete_identifier_route_is_rejected():
    try:
        _evaluate([_event(route="/api/v1/persons/123/care")])
    except ValueError as exc:
        assert "concrete identifier" in str(exc)
    else:
        raise AssertionError("route with concrete ID was accepted")


def test_timezone_free_timestamp_is_rejected():
    try:
        _evaluate([_event(observed_at="2026-12-12T10:30:00")])
    except ValueError as exc:
        assert "timezone" in str(exc)
    else:
        raise AssertionError("timezone-free telemetry was accepted")


def test_approved_threshold_breach_fails_closed():
    policy = _policy()
    policy["status"] = "approved"
    policy["approval"] = {
        "reviewer_id": "ops-reviewer-1",
        "approved_at": "2026-12-12T09:00:00+00:00",
        "change_reference": "OPS-123",
    }
    policy["approved_thresholds"] = {
        "max_server_error_rate": 0.01,
        "max_p95_duration_ms": 1000,
        "max_p95_db_duration_ms": 500,
    }
    rows = [_event(i, status_code=500, outcome="server_error") for i in range(40)]
    result = _evaluate(rows, policy)
    assert result["status"] == "FAIL"
    assert "server_error_rate_exceeded" in result["threshold_breaches"]


def test_low_sample_size_remains_partial_even_with_approved_thresholds():
    policy = _policy()
    policy["status"] = "approved"
    policy["approval"] = {
        "reviewer_id": "ops-reviewer-1",
        "approved_at": "2026-12-12T09:00:00+00:00",
        "change_reference": "OPS-123",
    }
    policy["approved_thresholds"] = {
        "max_server_error_rate": 0.1,
        "max_p95_duration_ms": 1000,
        "max_p95_db_duration_ms": 500,
    }
    result = _evaluate([_event(i) for i in range(5)], policy)
    assert result["status"] == "PARTIAL"
    assert result["reason"] == "minimum_sample_size_not_met"


def test_duplicate_request_ids_cannot_inflate_sample_counts():
    row = _event(1)
    try:
        _evaluate([row, row])
    except ValueError as exc:
        assert "duplicate request IDs" in str(exc)
    else:
        raise AssertionError("duplicate request IDs were counted twice")


def test_free_text_error_category_is_rejected():
    try:
        _evaluate([_event(error_category="database failed for patient David")])
    except ValueError as exc:
        assert "free text" in str(exc)
    else:
        raise AssertionError("free-text error category was accepted")


def test_other_deployments_outside_window_are_not_mixed_into_requested_window():
    outside = _event(
        999,
        observed_at="2026-12-12T08:00:00+00:00",
        deployment_commit="b" * 40,
    )
    result = _evaluate([outside, _event(1)])
    assert result["request_count"] == 1


def test_runtime_log_digest_mismatch_is_rejected():
    text = _event(1)
    try:
        MODULE.evaluate_runtime_window(
            log_text=text,
            policy=_policy(),
            expected_commit_sha=SHA,
            window_start=START,
            window_end=END,
            log_sha256="0" * 64,
            policy_sha256="1" * 64,
        )
    except ValueError as exc:
        assert "digest does not match" in str(exc)
    else:
        raise AssertionError("tampered runtime log digest was accepted")


def test_runtime_policy_cannot_expand_sensitive_field_allowlist():
    policy = _policy()
    policy["allowed_fields"].append("patient_note")
    try:
        _evaluate([_event(1)], policy)
    except ValueError as exc:
        assert "exact privacy allowlist" in str(exc)
    else:
        raise AssertionError("runtime policy expanded the sensitive-field allowlist")


def test_nonfinite_latency_is_rejected():
    try:
        _evaluate([_event(duration_ms=float("nan"))])
    except ValueError as exc:
        assert "duration_ms" in str(exc)
    else:
        raise AssertionError("non-finite latency was accepted")


def test_missing_pool_instrumentation_is_reported_as_zero_coverage_not_zero_usage():
    result = _evaluate([_event(i, db_pool={}) for i in range(40)])
    assert result["pool_metrics_coverage_count"] == 0
    assert result["pool_metrics_coverage_rate"] == 0.0
    assert result["max_db_pool_checked_out"] is None
