#!/usr/bin/env python3
"""Aggregate sanitized SolenOS HTTP telemetry for one exact deployment window.

The monitor never reads request bodies or care records. Draft thresholds can
produce measurements and PARTIAL status, but cannot certify production health.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import re
import sys
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

SHA = re.compile(r"^[0-9a-f]{40}$")
PREFIX = "solenos_http_request "
REQUIRED_FIELDS = {
    "event", "observed_at", "request_id", "method", "route", "status_code",
    "duration_ms", "db_duration_ms", "db_query_count",
    "db_connection_checkout_count", "db_connection_lease_ms", "db_pool",
    "outcome", "deployment_commit",
}
ALLOWED = {
    "event", "observed_at", "request_id", "method", "route", "status_code",
    "duration_ms", "db_duration_ms", "db_query_count",
    "db_connection_checkout_count", "db_connection_lease_ms", "db_pool",
    "outcome", "error_category", "deployment_commit",
}
FORBIDDEN_FRAGMENTS = {
    "body", "payload", "query_string", "authorization", "cookie", "email",
    "phone", "person_id", "caregiver_id", "patient", "source_text", "content",
    "record_id", "token",
}


def _finite_number(value: Any) -> bool:
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return False
    try:
        return math.isfinite(value)
    except (OverflowError, TypeError):
        return False


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _percentile(values: list[float], percentile: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    index = max(0, min(len(ordered) - 1, int((percentile / 100) * len(ordered) + 0.999999) - 1))
    return round(ordered[index], 3)


def _parse_timestamp(value: Any) -> datetime:
    if not isinstance(value, str):
        raise ValueError("telemetry event has no observed_at timestamp")
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise ValueError("telemetry timestamp must include a timezone")
    return parsed.astimezone(timezone.utc)


def _validate_event(event: Any, expected_sha: str) -> dict[str, Any]:
    if not isinstance(event, dict):
        raise ValueError("telemetry record must be a JSON object")
    unknown = set(event) - ALLOWED
    if unknown:
        raise ValueError("telemetry contains fields outside the privacy allowlist")
    for key in event:
        lowered = key.lower()
        if any(fragment in lowered for fragment in FORBIDDEN_FRAGMENTS):
            raise ValueError("telemetry contains a prohibited sensitive field")
    missing = {
        "observed_at", "request_id", "method", "route", "status_code",
        "duration_ms", "db_duration_ms", "db_query_count",
        "db_connection_checkout_count", "db_connection_lease_ms",
        "db_pool", "outcome", "deployment_commit",
    } - set(event)
    if missing:
        raise ValueError("telemetry record is missing required fields: " + ", ".join(sorted(missing)))
    if event.get("event") != "http_request":
        raise ValueError("unexpected telemetry event type")
    if event.get("deployment_commit") != expected_sha:
        raise ValueError("telemetry deployment commit does not match requested SHA")
    if not isinstance(event.get("request_id"), str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", event["request_id"]):
        raise ValueError("request ID must be a bounded opaque value")
    error_category = event.get("error_category")
    if error_category is not None and (
        not isinstance(error_category, str)
        or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_.]{0,79}", error_category)
    ):
        raise ValueError("error_category must be a bounded exception category, not free text")
    method = event.get("method")
    route = event.get("route")
    if not isinstance(method, str) or method not in {"GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS", "HEAD"}:
        raise ValueError("invalid HTTP method")
    if not isinstance(route, str) or not route.startswith("/") or "?" in route or len(route) > 240:
        if route != "unmatched":
            raise ValueError("route must be a bounded route template without query strings")
    if isinstance(route, str) and any(part.isdigit() or len(part) == 36 for part in route.strip("/").split("/")):
        # Version segments are allowed; identifiers are not. The route template
        # emitted by Starlette should use {path_parameter}, not concrete IDs.
        if route not in {"/api/v1", "/api/v1/health", "/health"}:
            raise ValueError("route appears to contain a concrete identifier")
    status = event.get("status_code")
    if not isinstance(status, int) or isinstance(status, bool) or not 100 <= status <= 599:
        raise ValueError("invalid HTTP status code")
    for field in ("duration_ms", "db_duration_ms", "db_connection_lease_ms"):
        value = event.get(field)
        if not _finite_number(value) or value < 0:
            raise ValueError(f"{field} must be a non-negative number")
    for field in ("db_query_count", "db_connection_checkout_count"):
        value = event.get(field)
        if not isinstance(value, int) or isinstance(value, bool) or value < 0:
            raise ValueError(f"{field} must be a non-negative integer")
    pool = event.get("db_pool")
    if not isinstance(pool, dict) or set(pool) - {"size", "checked_out", "overflow"}:
        raise ValueError("db_pool contains malformed or unapproved fields")
    if any(not isinstance(value, int) or isinstance(value, bool) or value < 0 for value in pool.values()):
        raise ValueError("db_pool values must be non-negative integers")
    if not isinstance(event.get("outcome"), str) or event.get("outcome") not in {"success", "client_error", "server_error", "client_disconnect"}:
        raise ValueError("invalid request outcome")
    _parse_timestamp(event["observed_at"])
    return event


def evaluate_runtime_window(
    *,
    log_text: str,
    policy: dict[str, Any],
    expected_commit_sha: str,
    window_start: datetime,
    window_end: datetime,
    log_sha256: str,
    policy_sha256: str,
) -> dict[str, Any]:
    if not isinstance(expected_commit_sha, str) or not SHA.fullmatch(expected_commit_sha):
        raise ValueError("a full expected deployment SHA is required")
    if window_start.tzinfo is None or window_end.tzinfo is None or window_start >= window_end:
        raise ValueError("runtime observation window must be timezone-aware and increasing")
    if not re.fullmatch(r"[0-9a-f]{64}", log_sha256) or not re.fullmatch(r"[0-9a-f]{64}", policy_sha256):
        raise ValueError("runtime log and policy SHA-256 digests are required")
    if hashlib.sha256(log_text.encode("utf-8")).hexdigest() != log_sha256:
        raise ValueError("runtime log digest does not match supplied log bytes")
    if not isinstance(policy, dict) or policy.get("schema_version") != 1:
        raise ValueError("unsupported runtime quality policy")
    if not isinstance(policy.get("status"), str) or policy.get("status") not in {"draft", "approved"}:
        raise ValueError("runtime quality policy status must be draft or approved")
    allowed_fields = policy.get("allowed_fields")
    required_fields = policy.get("required_fields")
    pool_fields = policy.get("allowed_pool_fields")
    if (
        not isinstance(allowed_fields, list)
        or any(not isinstance(value, str) for value in allowed_fields)
        or len(allowed_fields) != len(set(allowed_fields))
        or set(allowed_fields) != ALLOWED
    ):
        raise ValueError("runtime policy must preserve the exact privacy allowlist")
    if (
        not isinstance(required_fields, list)
        or any(not isinstance(value, str) for value in required_fields)
        or len(required_fields) != len(set(required_fields))
        or set(required_fields) != REQUIRED_FIELDS
    ):
        raise ValueError("runtime policy required_fields are invalid")
    if (
        not isinstance(pool_fields, list)
        or any(not isinstance(value, str) for value in pool_fields)
        or len(pool_fields) != len(set(pool_fields))
        or set(pool_fields) != {"size", "checked_out", "overflow"}
    ):
        raise ValueError("runtime policy must preserve the exact database-pool allowlist")
    if policy.get("required_event") != "http_request" or policy.get("required_event_prefix") != PREFIX:
        raise ValueError("runtime policy event contract does not match the emitted request telemetry")
    privacy = policy.get("privacy")
    if not isinstance(privacy, dict) or (
        privacy.get("raw_request_or_response_content") is not False
        or privacy.get("caregiver_or_person_identifiers") is not False
        or privacy.get("request_ids_in_output") is not False
        or privacy.get("route_templates_only") is not True
    ):
        raise ValueError("runtime policy privacy boundary cannot be weakened")

    events = []
    for line_number, line in enumerate(log_text.splitlines(), start=1):
        if not line.startswith(PREFIX):
            continue
        try:
            event = json.loads(line[len(PREFIX):])
            if not isinstance(event, dict):
                raise ValueError("telemetry record must be a JSON object")
            observed = _parse_timestamp(event.get("observed_at"))
            if window_start.astimezone(timezone.utc) <= observed <= window_end.astimezone(timezone.utc):
                events.append(_validate_event(event, expected_commit_sha))
        except (json.JSONDecodeError, ValueError) as exc:
            raise ValueError(f"runtime telemetry line {line_number}: {exc}") from exc

    request_ids = [event["request_id"] for event in events]
    if len(request_ids) != len(set(request_ids)):
        raise ValueError("duplicate request IDs would inflate runtime measurements")
    if not events:
        return {
            "schema_version": 1,
            "artifact_type": "solenos_runtime_quality_window",
            "deployment_commit_sha": expected_commit_sha,
            "status": "BLOCKED",
            "reason": "no_valid_telemetry_in_requested_window",
            "policy_status": policy.get("status"),
            "log_sha256": log_sha256,
            "policy_sha256": policy_sha256,
            "window": {"start": window_start.isoformat(), "end": window_end.isoformat()},
            "request_count": 0,
            "route_results": {},
        }

    durations = [float(item["duration_ms"]) for item in events]
    db_durations = [float(item["db_duration_ms"]) for item in events]
    db_lease_durations = [float(item["db_connection_lease_ms"]) for item in events]
    pool_samples = [item["db_pool"] for item in events if item["db_pool"]]
    pool_sizes = [sample["size"] for sample in pool_samples if "size" in sample]
    pool_checked_out = [sample["checked_out"] for sample in pool_samples if "checked_out" in sample]
    pool_overflow = [sample["overflow"] for sample in pool_samples if "overflow" in sample]
    outcomes = Counter(item["outcome"] for item in events)
    routes: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for event in events:
        routes[event["method"] + " " + event["route"]].append(event)

    route_results = {}
    for route, rows in sorted(routes.items()):
        route_results[route] = {
            "request_count": len(rows),
            "server_error_count": sum(row["outcome"] == "server_error" for row in rows),
            "client_disconnect_count": sum(row["outcome"] == "client_disconnect" for row in rows),
            "p50_duration_ms": _percentile([float(row["duration_ms"]) for row in rows], 50),
            "p95_duration_ms": _percentile([float(row["duration_ms"]) for row in rows], 95),
            "p95_db_duration_ms": _percentile([float(row["db_duration_ms"]) for row in rows], 95),
            "db_query_count": sum(row["db_query_count"] for row in rows),
            "db_connection_checkout_count": sum(row["db_connection_checkout_count"] for row in rows),
            "p95_db_connection_lease_ms": _percentile([float(row["db_connection_lease_ms"]) for row in rows], 95),
        }

    count = len(events)
    minimum = policy.get("minimum_sample_size")
    if not isinstance(minimum, int) or isinstance(minimum, bool) or minimum <= 0:
        raise ValueError("minimum_sample_size must be a positive integer")
    approved = policy.get("status") == "approved"
    approval = policy.get("approval")
    thresholds = policy.get("approved_thresholds")
    if approved:
        if not isinstance(approval, dict) or not all(
            isinstance(approval.get(key), str) and approval[key].strip()
            for key in ("reviewer_id", "approved_at", "change_reference")
        ):
            raise ValueError("approved runtime thresholds require reviewer, timestamp and change reference")
        if not re.fullmatch(r"[A-Za-z0-9_-]{3,64}", approval["reviewer_id"]):
            raise ValueError("runtime threshold reviewer ID must be an opaque identifier")
        _parse_timestamp(approval["approved_at"])
        if not isinstance(thresholds, dict):
            raise ValueError("approved runtime thresholds are required")
        for key in ("max_server_error_rate", "max_p95_duration_ms", "max_p95_db_duration_ms"):
            value = thresholds.get(key)
            if not _finite_number(value) or value < 0:
                raise ValueError(f"approved threshold {key} must be non-negative")
        if thresholds["max_server_error_rate"] > 1:
            raise ValueError("max_server_error_rate must be between zero and one")
        breaches = []
        error_rate = outcomes["server_error"] / count
        if error_rate > thresholds["max_server_error_rate"]:
            breaches.append("server_error_rate_exceeded")
        if _percentile(durations, 95) > thresholds["max_p95_duration_ms"]:
            breaches.append("p95_request_duration_exceeded")
        if _percentile(db_durations, 95) > thresholds["max_p95_db_duration_ms"]:
            breaches.append("p95_database_duration_exceeded")
        status = "FAIL" if breaches else "PASS" if count >= minimum else "PARTIAL"
    else:
        breaches = []
        error_rate = outcomes["server_error"] / count
        status = "PARTIAL"

    return {
        "schema_version": 1,
        "artifact_type": "solenos_runtime_quality_window",
        "deployment_commit_sha": expected_commit_sha,
        "status": status,
        "reason": (
            "approved_threshold_breach" if status == "FAIL"
            else "minimum_sample_size_not_met" if count < minimum
            else "threshold_policy_not_approved" if not approved
            else None
        ),
        "policy_id": policy.get("policy_id"),
        "policy_status": policy.get("status"),
        "log_sha256": log_sha256,
        "policy_sha256": policy_sha256,
        "window": {"start": window_start.isoformat(), "end": window_end.isoformat()},
        "request_count": count,
        "outcomes": dict(outcomes),
        "server_error_rate": round(error_rate, 6),
        "p50_duration_ms": _percentile(durations, 50),
        "p95_duration_ms": _percentile(durations, 95),
        "p95_db_duration_ms": _percentile(db_durations, 95),
        "p95_db_connection_lease_ms": _percentile(db_lease_durations, 95),
        "db_query_count_total": sum(item["db_query_count"] for item in events),
        "db_connection_checkout_count_total": sum(item["db_connection_checkout_count"] for item in events),
        "pool_metrics_coverage_count": len(pool_samples),
        "pool_metrics_coverage_rate": round(len(pool_samples) / count, 6),
        "max_db_pool_size": max(pool_sizes) if pool_sizes else None,
        "max_db_pool_checked_out": max(pool_checked_out) if pool_checked_out else None,
        "max_db_pool_overflow": max(pool_overflow) if pool_overflow else None,
        "route_results": route_results,
        "threshold_breaches": breaches,
        "approval": approval if approved else None,
        "privacy": {
            "raw_events_in_report": False,
            "request_ids_in_report": False,
            "care_content_in_report": False,
        },
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--logs", type=Path, required=True, help="Exported structured application log file")
    parser.add_argument("--policy", type=Path, default=Path("backend/quality/runtime_quality_policy.json"))
    parser.add_argument("--commit", required=True)
    parser.add_argument("--window-start", required=True)
    parser.add_argument("--window-end", required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    try:
        raw = args.logs.read_bytes()
        report = evaluate_runtime_window(
            log_text=raw.decode("utf-8"),
            policy=json.loads(args.policy.read_text(encoding="utf-8")),
            expected_commit_sha=args.commit,
            window_start=_parse_timestamp(args.window_start),
            window_end=_parse_timestamp(args.window_end),
            log_sha256=hashlib.sha256(raw).hexdigest(),
            policy_sha256=_sha256(args.policy),
        )
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
        print(f"RUNTIME_QUALITY={report['status']}")
        print(f"RUNTIME_REQUESTS={report['request_count']}")
        return 0 if report["status"] in {"PASS", "PARTIAL"} else 1
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
        print(f"RUNTIME QUALITY EVALUATION BLOCKED: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
