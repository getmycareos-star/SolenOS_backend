import hashlib
import json

import pytest

from app.services.quality_engine_evidence import (
    EXPECTED_REPOSITORY,
    EXPECTED_WORKFLOW_REF,
    REQUIRED_WORKFLOWS,
    validate_quality_evidence_envelope,
    verify_github_actions_oidc_token,
)


def _envelope():
    commit_sha = "a" * 40
    workflow_runs = []
    for index, (workflow_id, name) in enumerate(REQUIRED_WORKFLOWS.items(), start=1):
        workflow_runs.append({
            "workflow_id": workflow_id,
            "name": name,
            "run_id": 1000 + index,
            "head_sha": commit_sha,
            "head_branch": "main",
            "event": "push",
            "status": "completed",
            "conclusion": "success",
            "url": f"https://github.com/{EXPECTED_REPOSITORY}/actions/runs/{1000 + index}",
        })
    backend_run = next(item for item in workflow_runs if item["workflow_id"] == 390605466)
    artifact = {
        "schema_version": 1,
        "artifact_type": "solenos_quality_engine_workflow_evidence",
        "commit_sha": commit_sha,
        "repository": EXPECTED_REPOSITORY,
        "workflow": REQUIRED_WORKFLOWS[390605466],
        "workflow_event": "push",
        "workflow_run_id": backend_run["run_id"],
        "workflow_run_url": backend_run["url"],
        "quality_contract_register_sha256": "b" * 64,
        "job_results": {
            "backend_tests": "success",
            "postgres_migration": "success",
            "qwen_image_build": "success",
        },
        "required_jobs": ["backend_tests", "postgres_migration", "qwen_image_build"],
        "quality_test_evidence": {
            "available": True,
            "result": "passed",
            "mapped_node_count": 8,
            "contract_count": 5,
            "errors": [],
            "report_sha256": "c" * 64,
        },
        "quality_test_result": "passed",
        "accuracy_evaluation_status": "not_provided",
        "gate_result": "passed",
    }
    artifact_json = json.dumps(artifact, separators=(",", ":"), sort_keys=True)
    claims = {
        "run_id": "9999",
        "run_attempt": "1",
        "workflow_ref": EXPECTED_WORKFLOW_REF,
    }
    payload = {
        "schema_version": 1,
        "artifact_json": artifact_json,
        "artifact_sha256": hashlib.sha256(artifact_json.encode("utf-8")).hexdigest(),
        "certification": {
            "repository": EXPECTED_REPOSITORY,
            "commit_sha": commit_sha,
            "workflow_runs": workflow_runs,
            "ingestion_run_id": 9999,
            "ingestion_run_attempt": 1,
            "ingestion_run_url": f"https://github.com/{EXPECTED_REPOSITORY}/actions/runs/9999",
            "workflow_ref": EXPECTED_WORKFLOW_REF,
        },
    }
    return payload, claims


def test_quality_evidence_accepts_only_exact_sha_seven_workflow_passes():
    payload, claims = _envelope()
    artifact, manifest, digest = validate_quality_evidence_envelope(payload, claims)
    assert artifact["gate_result"] == "passed"
    assert artifact["commit_sha"] == manifest["commit_sha"]
    assert len(manifest["workflow_runs"]) == 7
    assert digest == payload["artifact_sha256"]


def test_quality_evidence_rejects_artifact_digest_tampering():
    payload, claims = _envelope()
    payload["artifact_json"] += " "
    with pytest.raises(ValueError, match="digest_mismatch"):
        validate_quality_evidence_envelope(payload, claims)


def test_quality_evidence_rejects_a_failed_or_wrong_sha_required_workflow():
    payload, claims = _envelope()
    payload["certification"]["workflow_runs"][0]["conclusion"] = "failure"
    with pytest.raises(ValueError, match="required_workflow_not_successful"):
        validate_quality_evidence_envelope(payload, claims)

    payload, claims = _envelope()
    payload["certification"]["workflow_runs"][0]["head_sha"] = "d" * 40
    with pytest.raises(ValueError, match="required_workflow_not_successful"):
        validate_quality_evidence_envelope(payload, claims)


def test_quality_evidence_rejects_missing_or_duplicate_required_workflows():
    payload, claims = _envelope()
    payload["certification"]["workflow_runs"].pop()
    with pytest.raises(ValueError, match="required_workflow_set_invalid"):
        validate_quality_evidence_envelope(payload, claims)

    payload, claims = _envelope()
    payload["certification"]["workflow_runs"][-1]["workflow_id"] = payload["certification"]["workflow_runs"][0]["workflow_id"]
    with pytest.raises(ValueError, match="workflow_identity_invalid"):
        validate_quality_evidence_envelope(payload, claims)


def test_quality_evidence_rejects_a_mismatched_ingestion_oidc_run_claim():
    payload, claims = _envelope()
    claims["run_id"] = "10000"
    with pytest.raises(ValueError, match="ingestion_run_claim_mismatch"):
        validate_quality_evidence_envelope(payload, claims)


def test_quality_evidence_rejects_invalid_oidc_tokens_without_network_access():
    with pytest.raises(ValueError, match="oidc_header_invalid|oidc_verification_failed"):
        verify_github_actions_oidc_token("not-a-jwt")
