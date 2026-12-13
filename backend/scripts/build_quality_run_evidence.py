#!/usr/bin/env python3
"""Build a truthful, exact-commit quality-gate evidence artifact from GitHub Actions.

The artifact records workflow/job outcomes and exact mapped test outcomes. It is
not a clinical accuracy certificate and never promotes partial contracts to verified.
"""
from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
OUTPUT = ROOT / "reports" / "quality-engine-run-evidence.json"
SHA = re.compile(r"^[0-9a-f]{40}$")


def inspect_quality_test_report(
    report_path: Path,
    registry_path: Path,
    *,
    commit_sha: str,
    run_id: int,
) -> tuple[str, dict[str, Any]]:
    if not report_path.is_file() or not registry_path.is_file():
        return "missing", {"available": False, "mapped_node_count": 0, "contract_count": 0}
    try:
        registry = json.loads(registry_path.read_text(encoding="utf-8"))
        test_report = json.loads(report_path.read_text(encoding="utf-8"))
        validator_path = Path(__file__).resolve().parent / "validate_quality_test_results.py"
        spec = importlib.util.spec_from_file_location("solenos_quality_test_validator", validator_path)
        if spec is None or spec.loader is None:
            return "invalid", {"available": True, "errors": ["validator could not be loaded"]}
        validator = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(validator)
        registry_hash = hashlib.sha256(registry_path.read_bytes()).hexdigest()
        errors = validator.validate_report(
            test_report,
            registry,
            registry_sha256=registry_hash,
            expected_commit_sha=commit_sha,
            expected_run_id=run_id,
        )
        result = "passed" if not errors else "failed"
        summary = {
            "available": True,
            "result": result,
            "mapped_node_count": len(test_report.get("expected_nodeids", [])),
            "contract_count": len(test_report.get("contract_results", [])),
            "report_sha256": hashlib.sha256(report_path.read_bytes()).hexdigest(),
            "errors": errors,
        }
        return result, summary
    except (OSError, ValueError, TypeError, json.JSONDecodeError) as exc:
        return "invalid", {"available": True, "errors": [str(exc)]}


def inspect_accuracy_dataset(
    policy_path: Path | None,
    dataset_path: Path | None,
) -> tuple[str, dict[str, Any]]:
    if policy_path is None or dataset_path is None or not policy_path.is_file() or not dataset_path.is_file():
        return "not_provided", {"case_count": 0}
    try:
        policy = json.loads(policy_path.read_text(encoding="utf-8"))
        dataset = json.loads(dataset_path.read_text(encoding="utf-8"))
        validator_path = Path(__file__).resolve().parent / "validate_accuracy_evaluation_dataset.py"
        spec = importlib.util.spec_from_file_location("solenos_accuracy_dataset_validator", validator_path)
        if spec is None or spec.loader is None:
            return "invalid", {"case_count": 0, "errors": ["accuracy dataset validator could not be loaded"]}
        validator = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(validator)
        errors, status = validator.validate_dataset(dataset, policy, root=ROOT)
        result = "invalid" if errors else status
        return result, {
            "case_count": len(dataset.get("cases", [])),
            "policy_sha256": hashlib.sha256(policy_path.read_bytes()).hexdigest(),
            "dataset_sha256": hashlib.sha256(dataset_path.read_bytes()).hexdigest(),
            "errors": errors,
        }
    except (OSError, ValueError, TypeError, json.JSONDecodeError, AttributeError) as exc:
        return "invalid", {"case_count": 0, "errors": [str(exc)]}

def build_quality_decision(
    *,
    registry: dict[str, Any],
    test_report: dict[str, Any],
    commit_sha: str,
    expected_registry_sha256: str,
    expected_run_id: int,
    workflow_run_url: str,
    job_results: dict[str, str],
    required_jobs: list[str],
    additional_layers: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Bind PASS/PARTIAL/BLOCKED/FAIL to exact-run test and infrastructure evidence."""
    decision_path = Path(__file__).resolve().parent / "quality_decision_engine.py"
    spec = importlib.util.spec_from_file_location("solenos_quality_decision_engine", decision_path)
    if spec is None or spec.loader is None:
        raise ValueError("Quality Engine decision module could not be loaded")
    decision_module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(decision_module)
    layers = {}
    for name in required_jobs:
        raw = job_results.get(name, "missing")
        layers[name] = {
            "commit_sha": commit_sha,
            "status": "passed" if raw == "success" else "failed" if raw == "failure" else raw,
            "evidence_ref": workflow_run_url,
        }
    for name, layer in (additional_layers or {}).items():
        if name in layers:
            raise ValueError(f"quality evidence layer name conflicts with CI job: {name}")
        layers[name] = layer
    return decision_module.decide_quality_state(
        registry=registry,
        test_report=test_report,
        commit_sha=commit_sha,
        expected_registry_sha256=expected_registry_sha256,
        expected_run_id=expected_run_id,
        required_layers=layers,
    )


def inspect_optional_quality_layers(
    *,
    commit_sha: str,
    runtime_report_path: Path | None,
    accuracy_report_path: Path | None,
) -> tuple[dict[str, dict[str, Any]], dict[str, Any], dict[str, Any]]:
    """Validate optional runtime/accuracy artifacts and bind them to this code SHA."""
    layers: dict[str, dict[str, Any]] = {}
    runtime_evidence: dict[str, Any] = {"status": "not_provided"}
    accuracy_evidence: dict[str, Any] = {"status": "not_provided"}

    if runtime_report_path is not None and runtime_report_path.is_file():
        payload = json.loads(runtime_report_path.read_text(encoding="utf-8"))
        if not isinstance(payload, dict):
            raise ValueError("runtime quality report must be a JSON object")
        log_digest = payload.get("log_sha256")
        policy_digest = payload.get("policy_sha256")
        status = payload.get("status")
        valid = (
            type(payload.get("schema_version")) is int
            and payload.get("schema_version") == 1
            and payload.get("artifact_type") == "solenos_runtime_quality_window"
            and payload.get("deployment_commit_sha") == commit_sha
            and isinstance(status, str) and status in {"PASS", "PARTIAL", "BLOCKED", "FAIL"}
            and isinstance(log_digest, str) and re.fullmatch(r"[0-9a-f]{64}", log_digest)
            and isinstance(policy_digest, str) and re.fullmatch(r"[0-9a-f]{64}", policy_digest)
            and isinstance(payload.get("request_count"), int) and not isinstance(payload.get("request_count"), bool) and payload["request_count"] >= 0
            and isinstance(payload.get("window"), dict)
            and isinstance(payload["window"].get("start"), str)
            and isinstance(payload["window"].get("end"), str)
            and isinstance(payload.get("policy_status"), str) and payload.get("policy_status") in {"draft", "approved"}
            and (payload.get("policy_status") != "approved" or (
                isinstance(payload.get("approval"), dict)
                and all(isinstance(payload["approval"].get(key), str) and payload["approval"][key].strip() for key in ("reviewer_id", "approved_at", "change_reference"))
            ))
            and (status not in {"PASS", "FAIL"} or payload.get("policy_status") == "approved")
        )
        layer_status = (
            {"PASS": "passed", "PARTIAL": "partial", "BLOCKED": "blocked", "FAIL": "failed"}.get(status, "blocked")
            if valid else "blocked"
        )
        layers["production_runtime"] = {
            "commit_sha": payload.get("deployment_commit_sha"),
            "status": layer_status,
            "evidence_ref": f"runtime-log-sha256:{log_digest};policy-sha256:{policy_digest}" if valid else "invalid-runtime-evidence",
        }
        runtime_evidence = {
            "status": status if valid else "BLOCKED",
            "reason": None if valid else "runtime_evidence_sha_or_digest_invalid",
            "request_count": payload.get("request_count") if valid else None,
            "log_sha256": log_digest if valid else None,
            "policy_sha256": policy_digest if valid else None,
        }

    if accuracy_report_path is not None and accuracy_report_path.is_file():
        payload = json.loads(accuracy_report_path.read_text(encoding="utf-8"))
        if not isinstance(payload, dict):
            raise ValueError("accuracy evaluation report must be a JSON object")
        scope = payload.get("scope")
        digests = [
            payload.get("dataset_sha256"),
            payload.get("policy_sha256"),
            payload.get("model_outputs_sha256"),
        ]
        valid = (
            type(payload.get("schema_version")) is int
            and payload.get("schema_version") == 1
            and payload.get("artifact_type") == "solenos_heldout_accuracy_evaluation"
            and payload.get("split") == "held_out"
            and all(isinstance(payload.get(key), str) and payload[key].strip() for key in ("evaluator_version", "model_version", "prompt_version", "runtime_version"))
            and payload.get("evaluated_commit_sha") == commit_sha
            and all(isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value) for value in digests)
            and isinstance(payload.get("domain_results"), dict)
            and isinstance(scope, dict)
            and scope.get("aggregate_accuracy_score") is False
            and scope.get("model_self_grading") is False
            and scope.get("clinical_validity_established") is False
            and scope.get("production_care_data_used") is False
            and scope.get("human_ground_truth_required") is True
        )
        domain_results = payload.get("domain_results") if valid else {}
        complete = bool(domain_results) and all(
            isinstance(domain, dict)
            and domain.get("status") == "measured"
            and isinstance(domain.get("metrics"), dict)
            and bool(domain["metrics"])
            and all(
                isinstance(metric, dict)
                and metric.get("status") == "measured"
                and isinstance(metric.get("sample_size"), int)
                and not isinstance(metric.get("sample_size"), bool)
                and metric["sample_size"] > 0
                for metric in domain["metrics"].values()
            )
            for domain in domain_results.values()
        )
        layers["heldout_accuracy"] = {
            "commit_sha": payload.get("evaluated_commit_sha"),
            "status": "partial" if valid else "blocked",
            "evidence_ref": (
                f"dataset:{digests[0]};policy:{digests[1]};outputs:{digests[2]}"
                if valid else "invalid-accuracy-evidence"
            ),
        }
        accuracy_evidence = {
            "status": "PARTIAL" if valid else "BLOCKED",
            "all_declared_domains_measured": complete,
            "domain_count": len(domain_results),
            "reason": (
                "measurement_does_not_establish_acceptance_thresholds"
                if valid else "accuracy_report_commit_digest_or_scope_invalid"
            ),
            "dataset_sha256": digests[0] if valid else None,
            "policy_sha256": digests[1] if valid else None,
            "model_outputs_sha256": digests[2] if valid else None,
        }
    return layers, runtime_evidence, accuracy_evidence


def build_quality_scenario_evidence(
    *,
    matrix_path: Path,
    registry_path: Path,
    test_report_path: Path,
    commit_sha: str,
    run_id: int,
) -> dict[str, Any]:
    """Build exact-run longitudinal scenario outcomes from registered pytest nodes."""
    runner_path = Path(__file__).resolve().parent / "run_quality_scenario_matrix.py"
    spec = importlib.util.spec_from_file_location("solenos_quality_scenario_runner", runner_path)
    if spec is None or spec.loader is None:
        raise ValueError("quality scenario runner could not be loaded")
    runner = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(runner)
    matrix = json.loads(matrix_path.read_text(encoding="utf-8"))
    registry = json.loads(registry_path.read_text(encoding="utf-8"))
    test_report = json.loads(test_report_path.read_text(encoding="utf-8"))
    return runner.evaluate_scenarios(
        matrix=matrix,
        registry=registry,
        test_report=test_report,
        commit_sha=commit_sha,
        registry_sha256=hashlib.sha256(registry_path.read_bytes()).hexdigest(),
        workflow_run_id=run_id,
    )


def build_report(
    *,
    commit_sha: str,
    run_id: int,
    server_url: str,
    repository: str,
    workflow: str,
    event_name: str,
    job_results: dict[str, Any],
    registry_path: Path,
    run_attempt: int = 1,
    quality_test_report_path: Path | None = None,
    accuracy_policy_path: Path | None = None,
    accuracy_dataset_path: Path | None = None,
    scenario_matrix_path: Path | None = None,
    runtime_quality_report_path: Path | None = None,
    accuracy_evaluation_report_path: Path | None = None,
) -> dict[str, Any]:
    if not SHA.fullmatch(commit_sha):
        raise ValueError("GITHUB_SHA must be a full 40-character commit SHA")
    if run_id <= 0:
        raise ValueError("GITHUB_RUN_ID must be a positive integer")
    if isinstance(run_attempt, bool) or not isinstance(run_attempt, int) or run_attempt <= 0:
        raise ValueError("GITHUB_RUN_ATTEMPT must be a positive integer")
    if not server_url.startswith("https://") or not repository or not workflow:
        raise ValueError("GitHub server URL, repository and workflow are required")

    normalized = {
        "backend_tests": job_results.get("test", {}).get("result", "missing"),
        "postgres_migration": job_results.get("postgres-migration", {}).get("result", "missing"),
        "qwen_image_build": job_results.get("qwen-image-build", {}).get("result", "not_scheduled"),
    }
    required = ["backend_tests", "postgres_migration"]
    if event_name in {"push", "workflow_dispatch"}:
        required.append("qwen_image_build")

    quality_test_result, quality_test_evidence = (
        inspect_quality_test_report(
            quality_test_report_path,
            registry_path,
            commit_sha=commit_sha,
            run_id=run_id,
        )
        if quality_test_report_path is not None
        else ("not_provided", {"available": False, "mapped_node_count": 0, "contract_count": 0})
    )
    accuracy_evaluation_status, accuracy_evaluation_evidence = inspect_accuracy_dataset(
        accuracy_policy_path, accuracy_dataset_path
    )

    additional_layers, runtime_quality_evidence, accuracy_model_evaluation_evidence = (
        inspect_optional_quality_layers(
            commit_sha=commit_sha,
            runtime_report_path=runtime_quality_report_path,
            accuracy_report_path=accuracy_evaluation_report_path,
        )
    )
    quality_decision = {
        "decision": "BLOCKED",
        "reason": "exact_quality_test_report_unavailable",
    }
    if quality_test_evidence.get("available") is True and quality_test_report_path is not None:
        try:
            test_report_payload = json.loads(quality_test_report_path.read_text(encoding="utf-8"))
            registry_payload = json.loads(registry_path.read_text(encoding="utf-8"))
            quality_decision = build_quality_decision(
                registry=registry_payload,
                test_report=test_report_payload,
                commit_sha=commit_sha,
                expected_registry_sha256=hashlib.sha256(registry_path.read_bytes()).hexdigest(),
                expected_run_id=run_id,
                workflow_run_url=f"{server_url.rstrip('/')}/{repository}/actions/runs/{run_id}",
                job_results=normalized,
                required_jobs=required,
                additional_layers=additional_layers,
            )
        except (OSError, ValueError, TypeError, json.JSONDecodeError) as exc:
            quality_decision = {
                "decision": "BLOCKED",
                "reason": "quality_decision_evaluation_failed",
                "errors": [str(exc)],
            }
    scenario_evidence: dict[str, Any] = {"decision": "not_provided"}
    if (
        scenario_matrix_path is not None
        and scenario_matrix_path.is_file()
        and quality_test_report_path is not None
        and quality_test_report_path.is_file()
        and registry_path.is_file()
    ):
        try:
            scenario_evidence = build_quality_scenario_evidence(
                matrix_path=scenario_matrix_path,
                registry_path=registry_path,
                test_report_path=quality_test_report_path,
                commit_sha=commit_sha,
                run_id=run_id,
            )
        except (OSError, ValueError, TypeError, json.JSONDecodeError) as exc:
            scenario_evidence = {
                "decision": "BLOCKED",
                "reason": "scenario_evidence_evaluation_failed",
                "errors": [str(exc)],
            }

    passed = all(normalized[name] == "success" for name in required)
    passed = passed and quality_test_result == "passed" and accuracy_evaluation_status != "invalid"
    if any(layer.get("status") in {"failed", "blocked"} for layer in additional_layers.values()):
        passed = False

    registry_hash = None
    if registry_path.is_file():
        registry_hash = hashlib.sha256(registry_path.read_bytes()).hexdigest()

    return {
        "schema_version": 1,
        "artifact_type": "solenos_quality_engine_workflow_evidence",
        "commit_sha": commit_sha,
        "repository": repository,
        "workflow": workflow,
        "workflow_event": event_name,
        "workflow_run_id": run_id,
        "workflow_run_attempt": run_attempt,
        "workflow_run_url": f"{server_url.rstrip('/')}/{repository}/actions/runs/{run_id}",
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "quality_contract_register_sha256": registry_hash,
        "job_results": normalized,
        "required_jobs": required,
        "quality_test_evidence": quality_test_evidence,
        "quality_test_result": quality_test_result,
        "accuracy_evaluation_status": accuracy_evaluation_status,
        "accuracy_evaluation_evidence": accuracy_evaluation_evidence,
        "gate_result": "passed" if passed else "not_certified",
        "quality_decision": quality_decision,
        "quality_scenario_evidence": scenario_evidence,
        "runtime_quality_evidence": runtime_quality_evidence,
        "accuracy_model_evaluation_evidence": accuracy_model_evaluation_evidence,
        "scope": {
            "workflow_level_only": True,
            "individual_contracts_verified": False,
            "clinical_validity_established": False,
            "production_runtime_verified": False,
            "note": (
                "A workflow-level result does not certify each mapped policy contract. "
                "All declared test nodes must pass, but known coverage gaps still prevent "
                "individual contract verification."
            ),
        },
    }


def main() -> int:
    try:
        jobs = json.loads(os.environ["QUALITY_JOB_RESULTS"])
        if not isinstance(jobs, dict):
            raise ValueError("QUALITY_JOB_RESULTS must decode to an object")
        report = build_report(
            commit_sha=os.environ["GITHUB_SHA"],
            run_id=int(os.environ["GITHUB_RUN_ID"]),
            run_attempt=int(os.environ.get("GITHUB_RUN_ATTEMPT", "1")),
            server_url=os.environ.get("GITHUB_SERVER_URL", "https://github.com"),
            repository=os.environ["GITHUB_REPOSITORY"],
            workflow=os.environ["GITHUB_WORKFLOW"],
            event_name=os.environ["GITHUB_EVENT_NAME"],
            job_results=jobs,
            registry_path=ROOT / "backend" / "quality" / "quality_contracts.json",
            quality_test_report_path=ROOT / "reports" / "quality-test-results.json",
            accuracy_policy_path=ROOT / "backend" / "quality" / "accuracy_evaluation_policy.json",
            accuracy_dataset_path=ROOT / "backend" / "quality" / "accuracy_evaluation_dataset.json",
            scenario_matrix_path=ROOT / "backend" / "quality" / "quality_scenario_matrix.json",
            runtime_quality_report_path=ROOT / "reports" / "runtime-quality-window.json",
            accuracy_evaluation_report_path=ROOT / "reports" / "accuracy-evaluation-results.json",
        )
        OUTPUT.parent.mkdir(parents=True, exist_ok=True)
        OUTPUT.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
        print(f"QUALITY_ENGINE_GATE={report['gate_result']}")
        print(f"QUALITY_TEST_EVIDENCE={report['quality_test_result']}")
        print(f"QUALITY_ENGINE_EVIDENCE={OUTPUT.relative_to(ROOT)}")
        output_path = os.environ.get("GITHUB_OUTPUT")
        if output_path:
            with Path(output_path).open("a", encoding="utf-8") as output:
                output.write(f"quality_test_result={report['quality_test_result']}\n")
                output.write(f"quality_engine_decision={report['quality_decision'].get('decision', 'BLOCKED')}\n")
                output.write(f"quality_scenario_decision={report['quality_scenario_evidence'].get('decision', 'BLOCKED')}\n")
        return 0
    except (KeyError, TypeError, ValueError, json.JSONDecodeError) as exc:
        print(f"QUALITY ENGINE EVIDENCE ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
