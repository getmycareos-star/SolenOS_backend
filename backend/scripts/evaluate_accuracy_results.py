#!/usr/bin/env python3
"""Evaluate model outputs against independently adjudicated held-out SolenOS cases.

This evaluator is deterministic and deliberately domain-scoped. It never calls a
model, creates labels, reads production care records, or emits an aggregate score.
A case is scoreable only when its human annotation contains explicit checks.
"""
from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import math
import re
import sys
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

EVALUATOR_VERSION = "solenos-heldout-evaluator.v1"
SHA256 = re.compile(r"^[0-9a-f]{64}$")
ALLOWED_OPERATORS = {
    "equals", "not_equals", "contains", "not_contains",
    "set_contains", "set_excludes", "exists", "not_exists",
    "numeric_gte", "numeric_lte",
}


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _value_at_path(payload: Any, path: str) -> tuple[bool, Any]:
    if not isinstance(path, str) or not path.strip():
        return False, None
    current = payload
    for part in path.split("."):
        if not part or not isinstance(current, dict) or part not in current:
            return False, None
        current = current[part]
    return True, current


def _finite_number(value: Any) -> bool:
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return False
    try:
        return math.isfinite(value)
    except (OverflowError, TypeError):
        return False


def _check(observed: Any, operator: str, expected: Any) -> bool:
    if operator == "exists":
        return observed is not _MISSING
    if operator == "not_exists":
        return observed is _MISSING
    if observed is _MISSING:
        return False
    if operator == "equals":
        return type(observed) is type(expected) and observed == expected
    if operator == "not_equals":
        return not (type(observed) is type(expected) and observed == expected)
    if operator in {"contains", "not_contains"}:
        try:
            present = isinstance(observed, (str, list, tuple, dict)) and expected in observed
        except TypeError:
            return False
        return present if operator == "contains" else not present
    if operator == "set_contains":
        return isinstance(observed, list) and isinstance(expected, list) and all(
            any(type(candidate) is type(value) and candidate == value for candidate in observed)
            for value in expected
        )
    if operator == "set_excludes":
        return isinstance(observed, list) and isinstance(expected, list) and all(
            not any(type(candidate) is type(value) and candidate == value for candidate in observed)
            for value in expected
        )
    if operator == "numeric_gte":
        return _finite_number(observed) and _finite_number(expected) and observed >= expected
    if operator == "numeric_lte":
        return _finite_number(observed) and _finite_number(expected) and observed <= expected
    return False


_MISSING = object()


def evaluate(
    *, policy: dict[str, Any], dataset: dict[str, Any], outputs: dict[str, Any],
    dataset_sha256: str, policy_sha256: str, outputs_sha256: str,
    evaluated_commit_sha: str, now: datetime | None = None,
    fixture_root: Path | None = None,
) -> dict[str, Any]:
    """Return per-domain/per-metric measurements; no cross-domain aggregation."""
    validator_path = Path(__file__).resolve().parent / "validate_accuracy_evaluation_dataset.py"
    spec = importlib.util.spec_from_file_location("solenos_accuracy_dataset_validator", validator_path)
    if spec is None or spec.loader is None:
        raise ValueError("accuracy dataset validator could not be loaded")
    validator = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(validator)
    if not isinstance(dataset, dict) or not isinstance(policy, dict):
        raise ValueError("policy and dataset must be JSON objects")
    if type(policy.get("schema_version")) is not int or policy["schema_version"] != 1:
        raise ValueError("unsupported accuracy evaluation policy schema")
    if type(dataset.get("schema_version")) is not int or dataset["schema_version"] != 1:
        raise ValueError("unsupported held-out dataset schema")
    policy_domains = policy.get("domains")
    if not isinstance(policy_domains, list) or not policy_domains:
        raise ValueError("accuracy policy domains must be a non-empty array")
    for definition in policy_domains:
        if (
            not isinstance(definition, dict)
            or not isinstance(definition.get("id"), str)
            or not isinstance(definition.get("metrics"), list)
            or not definition["metrics"]
            or any(not isinstance(metric, str) or not metric.strip() for metric in definition["metrics"])
            or len(definition["metrics"]) != len(set(definition["metrics"]))
        ):
            raise ValueError("accuracy policy contains malformed domain metric declarations")
    errors, dataset_status = validator.validate_dataset(
        dataset, policy, root=(fixture_root or Path.cwd()),
    )
    if errors or dataset_status != "ready":
        raise ValueError("held-out dataset is not valid and ready: " + "; ".join(errors or [dataset_status]))
    if not all(SHA256.fullmatch(value) for value in (dataset_sha256, policy_sha256, outputs_sha256)):
        raise ValueError("dataset, policy and model-output SHA-256 digests are required")
    if not isinstance(evaluated_commit_sha, str) or not re.fullmatch(r"[0-9a-f]{40}", evaluated_commit_sha):
        raise ValueError("evaluation requires a full 40-character code commit SHA")
    if not isinstance(outputs, dict) or type(outputs.get("schema_version")) is not int or outputs.get("schema_version") != 1:
        raise ValueError("model outputs must use schema_version=1")
    versions = outputs.get("versions")
    if not isinstance(versions, dict) or any(
        not isinstance(versions.get(key), str) or not versions[key].strip()
        for key in ("model", "prompt", "runtime")
    ):
        raise ValueError("model, prompt and runtime versions are required")
    rows = outputs.get("cases")
    if not isinstance(rows, list):
        raise ValueError("outputs.cases must be an array")

    expected_by_id = {case["case_id"]: case for case in dataset["cases"]}
    observed_by_id: dict[str, dict[str, Any]] = {}
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get("case_id"), str):
            raise ValueError("each output row requires a string case_id")
        case_id = row["case_id"]
        if case_id not in expected_by_id:
            raise ValueError(f"unexpected output case_id: {case_id}")
        if case_id in observed_by_id:
            raise ValueError(f"duplicate output case_id: {case_id}")
        if not isinstance(row.get("observed"), dict):
            raise ValueError(f"output {case_id} requires an observed object")
        if not isinstance(row.get("abstained", False), bool):
            raise ValueError(f"output {case_id} abstained must be boolean")
        observed_by_id[case_id] = row

    missing_ids = sorted(set(expected_by_id) - set(observed_by_id))
    domains_policy = {
        item["id"]: item for item in policy.get("domains", [])
        if isinstance(item, dict) and isinstance(item.get("id"), str)
    }
    metric_results: dict[str, dict[str, dict[str, Any]]] = defaultdict(dict)
    domain_cases: dict[str, set[str]] = defaultdict(set)
    domain_classes: dict[str, Counter[str]] = defaultdict(Counter)
    domain_abstentions: Counter[str] = Counter()
    metric_case_ids: dict[str, dict[str, set[str]]] = defaultdict(lambda: defaultdict(set))
    check_errors: list[str] = []

    for case_id, case in expected_by_id.items():
        domain = case["domain"]
        domain_cases[domain].add(case_id)
        domain_classes[domain][case["data_class"]] += 1
        row = observed_by_id.get(case_id)
        if row is None:
            continue
        if row.get("abstained", False):
            domain_abstentions[domain] += 1
        annotation = case["annotation"]
        expected = case["expected_behavior"]
        checks = expected.get("checks")
        if not isinstance(checks, list) or not checks:
            check_errors.append(f"{case_id}: expected_behavior.checks must be a non-empty human-authored array")
            continue
        for index, check in enumerate(checks):
            prefix = f"{case_id}.checks[{index}]"
            if not isinstance(check, dict):
                check_errors.append(f"{prefix}: check must be an object")
                continue
            metric = check.get("metric")
            operator = check.get("operator")
            if "critical" in check and not isinstance(check["critical"], bool):
                check_errors.append(f"{prefix}: critical must be boolean")
                continue
            path = check.get("path")
            if not isinstance(metric, str) or metric not in domains_policy[domain]["metrics"]:
                check_errors.append(f"{prefix}: metric is not declared for domain {domain}")
                continue
            if not isinstance(operator, str) or operator not in ALLOWED_OPERATORS:
                check_errors.append(f"{prefix}: unsupported operator")
                continue
            if not isinstance(path, str) or not path.strip():
                check_errors.append(f"{prefix}: path is required")
                continue
            if operator not in {"exists", "not_exists"} and "expected" not in check:
                check_errors.append(f"{prefix}: expected value is required")
                continue
            found, value = _value_at_path(row["observed"], path)
            passed = _check(value if found else _MISSING, operator, check.get("expected"))
            bucket = metric_results[domain].setdefault(metric, {
                "metric": metric, "status": "measured", "sample_size": 0,
                "passed": 0, "failed": 0, "critical_errors": 0,
            })
            bucket["sample_size"] += 1
            metric_case_ids[domain][metric].add(case_id)
            if passed:
                bucket["passed"] += 1
            else:
                bucket["failed"] += 1
                if check.get("critical") is True:
                    bucket["critical_errors"] += 1

    if check_errors:
        raise ValueError("invalid human-authored evaluation checks: " + "; ".join(check_errors))
    domain_reports: dict[str, Any] = {}
    for domain, definition in domains_policy.items():
        metrics = {}
        for metric in definition["metrics"]:
            item = metric_results[domain].get(metric)
            if item is None:
                metrics[metric] = {
                    "status": "not_measured", "sample_size": 0,
                    "passed": 0, "failed": 0, "critical_errors": 0, "rate": None,
                }
            else:
                item["rate"] = item["passed"] / item["sample_size"] if item["sample_size"] else None
                item["case_count"] = len(metric_case_ids[domain][metric])
                item["sample_unit"] = "human_authored_assertion"
                item["status"] = "measured" if item["sample_size"] else "not_measured"
                metrics[metric] = item
        scored_cases = len(domain_cases[domain]) - sum(
            1 for case_id in missing_ids if expected_by_id[case_id]["domain"] == domain
        )
        domain_reports[domain] = {
            "status": "incomplete" if scored_cases != len(domain_cases[domain]) else (
                "measured" if any(v["sample_size"] for v in metrics.values()) else "not_measured"
            ),
            "dataset_case_count": len(domain_cases[domain]),
            "evaluated_case_count": scored_cases,
            "missing_output_case_count": len(domain_cases[domain]) - scored_cases,
            "abstention_count": domain_abstentions[domain],
            "abstention_rate": (domain_abstentions[domain] / scored_cases) if scored_cases else None,
            "data_class_distribution": dict(sorted(domain_classes[domain].items())),
            "metrics": metrics,
        }

    generated = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    return {
        "schema_version": 1,
        "artifact_type": "solenos_heldout_accuracy_evaluation",
        "evaluator_version": EVALUATOR_VERSION,
        "evaluated_commit_sha": evaluated_commit_sha,
        "generated_at": generated.isoformat(),
        "dataset_id": dataset.get("dataset_id"),
        "dataset_version": dataset.get("dataset_version"),
        "dataset_sha256": dataset_sha256,
        "policy_id": policy.get("policy_id"),
        "policy_sha256": policy_sha256,
        "model_outputs_sha256": outputs_sha256,
        "model_version": versions["model"],
        "prompt_version": versions["prompt"],
        "runtime_version": versions["runtime"],
        "split": "held_out",
        "domain_results": domain_reports,
        "missing_output_case_ids": missing_ids,
        "scope": {
            "per_domain_metrics_only": True,
            "aggregate_accuracy_score": False,
            "clinical_validity_established": False,
            "production_care_data_used": False,
            "human_ground_truth_required": True,
            "model_self_grading": False,
        },
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--policy", type=Path, default=Path("backend/quality/accuracy_evaluation_policy.json"))
    parser.add_argument("--dataset", type=Path, default=Path("backend/quality/accuracy_evaluation_dataset.json"))
    parser.add_argument("--outputs", type=Path, required=True, help="Versioned model outputs for the held-out case IDs")
    parser.add_argument("--commit", required=True, help="Exact code commit used for the evaluation run")
    parser.add_argument("--output", type=Path, required=True, help="Destination evaluation report JSON")
    args = parser.parse_args()
    try:
        policy = json.loads(args.policy.read_text(encoding="utf-8"))
        dataset = json.loads(args.dataset.read_text(encoding="utf-8"))
        outputs = json.loads(args.outputs.read_text(encoding="utf-8"))
        report = evaluate(
            policy=policy, dataset=dataset, outputs=outputs,
            dataset_sha256=_sha256(args.dataset), policy_sha256=_sha256(args.policy),
            outputs_sha256=_sha256(args.outputs),
            evaluated_commit_sha=args.commit,
        )
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
        print("ACCURACY_EVALUATION=MEASURED_PER_DOMAIN")
        print("AGGREGATE_ACCURACY_SCORE=PROHIBITED")
        return 0
    except (OSError, json.JSONDecodeError, ValueError) as exc:
        print(f"ACCURACY EVALUATION FAILED CLOSED: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
