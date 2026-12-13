"""Verified ingestion of exact-main GitHub Actions quality evidence."""
from __future__ import annotations

import hashlib
import json
import re
from functools import lru_cache
from typing import Any

import httpx
from jose import JWTError, jwt

GITHUB_ISSUER = "https://token.actions.githubusercontent.com"
GITHUB_JWKS_URL = "https://token.actions.githubusercontent.com/.well-known/jwks"
GITHUB_OIDC_AUDIENCE = "api://solenos-quality-evidence"
EXPECTED_REPOSITORY = "getmycareos-star/SolenOS_backend"
EXPECTED_WORKFLOW_REF = (
    "getmycareos-star/SolenOS_backend/"
    ".github/workflows/quality-engine-release-certification.yml@refs/heads/main"
)
SHA_RE = re.compile(r"^[0-9a-f]{40}$")
HEX_64_RE = re.compile(r"^[0-9a-f]{64}$")
REQUIRED_WORKFLOWS = {
    390605466: "Backend tests — main validation",
    391566666: "Backend validation",
    394805112: "PostgreSQL migration validation",
    407399241: "Document lifecycle PostgreSQL integration",
    414590232: "Backup and recovery verification",
    400673451: "On-demand messy-care benchmark",
    400914122: "PostgreSQL change-pattern integration",
}


@lru_cache(maxsize=1)
def _github_signing_keys() -> list[dict[str, Any]]:
    response = httpx.get(GITHUB_JWKS_URL, timeout=5.0)
    response.raise_for_status()
    document = response.json()
    keys = document.get("keys") if isinstance(document, dict) else None
    if not isinstance(keys, list) or not all(isinstance(item, dict) for item in keys):
        raise ValueError("quality_evidence_oidc_keys_unavailable")
    return keys


def verify_github_actions_oidc_token(token: str) -> dict[str, Any]:
    """Verify GitHub's RS256 OIDC token and bind it to the one trusted main workflow."""
    if not isinstance(token, str) or not token.strip() or len(token) > 20000:
        raise ValueError("quality_evidence_oidc_token_invalid")
    try:
        header = jwt.get_unverified_header(token)
        if header.get("alg") != "RS256" or not header.get("kid"):
            raise ValueError("quality_evidence_oidc_header_invalid")
        keys = _github_signing_keys()
        key = next((item for item in keys if item.get("kid") == header["kid"]), None)
        if not isinstance(key, dict):
            # Retry once after cache invalidation to accommodate GitHub key rotation.
            _github_signing_keys.cache_clear()
            keys = _github_signing_keys()
            key = next((item for item in keys if item.get("kid") == header["kid"]), None)
        if not isinstance(key, dict):
            raise ValueError("quality_evidence_oidc_signing_key_not_found")
        claims = jwt.decode(
            token, key, algorithms=["RS256"],
            audience=GITHUB_OIDC_AUDIENCE, issuer=GITHUB_ISSUER,
        )
    except (JWTError, httpx.HTTPError, KeyError, TypeError, ValueError) as exc:
        raise ValueError("quality_evidence_oidc_verification_failed") from exc

    if claims.get("repository") != EXPECTED_REPOSITORY:
        raise ValueError("quality_evidence_repository_not_authorized")
    if claims.get("ref") != "refs/heads/main":
        raise ValueError("quality_evidence_ref_not_authorized")
    if claims.get("workflow_ref") != EXPECTED_WORKFLOW_REF:
        raise ValueError("quality_evidence_workflow_not_authorized")
    if claims.get("event_name") != "workflow_run":
        raise ValueError("quality_evidence_event_not_authorized")
    for field in ("run_id", "run_attempt"):
        try:
            if int(claims.get(field) or 0) <= 0:
                raise ValueError(f"quality_evidence_{field}_invalid")
        except (TypeError, ValueError) as exc:
            raise ValueError(f"quality_evidence_{field}_invalid") from exc
    return claims


def validate_quality_evidence_envelope(
    payload: dict[str, Any], claims: dict[str, Any],
) -> tuple[dict[str, Any], dict[str, Any], str]:
    """Validate the exact artifact and seven-run certification manifest."""
    if not isinstance(payload, dict) or payload.get("schema_version") != 1:
        raise ValueError("quality_evidence_envelope_schema_invalid")
    artifact_json = payload.get("artifact_json")
    artifact_sha256 = payload.get("artifact_sha256")
    if not isinstance(artifact_json, str) or len(artifact_json) > 2_000_000:
        raise ValueError("quality_evidence_artifact_missing_or_oversized")
    actual_digest = hashlib.sha256(artifact_json.encode("utf-8")).hexdigest()
    if not isinstance(artifact_sha256, str) or not HEX_64_RE.fullmatch(artifact_sha256):
        raise ValueError("quality_evidence_artifact_digest_invalid")
    if actual_digest != artifact_sha256:
        raise ValueError("quality_evidence_artifact_digest_mismatch")
    try:
        artifact = json.loads(artifact_json)
    except (TypeError, ValueError) as exc:
        raise ValueError("quality_evidence_artifact_json_invalid") from exc
    if not isinstance(artifact, dict):
        raise ValueError("quality_evidence_artifact_shape_invalid")

    certification = payload.get("certification")
    if not isinstance(certification, dict):
        raise ValueError("quality_evidence_certification_missing")
    commit_sha = certification.get("commit_sha")
    if not isinstance(commit_sha, str) or not SHA_RE.fullmatch(commit_sha):
        raise ValueError("quality_evidence_commit_sha_invalid")
    if artifact.get("commit_sha") != commit_sha:
        raise ValueError("quality_evidence_artifact_commit_mismatch")
    if artifact.get("repository") != EXPECTED_REPOSITORY:
        raise ValueError("quality_evidence_artifact_repository_mismatch")
    if artifact.get("workflow_event") != "push":
        raise ValueError("quality_evidence_source_event_not_authorized")
    if artifact.get("gate_result") != "passed" or artifact.get("quality_test_result") != "passed":
        raise ValueError("quality_evidence_source_gate_not_passed")
    if not HEX_64_RE.fullmatch(str(artifact.get("quality_contract_register_sha256") or "")):
        raise ValueError("quality_evidence_contract_registry_hash_invalid")
    job_results = artifact.get("job_results")
    required_jobs = artifact.get("required_jobs")
    expected_jobs = {"backend_tests", "postgres_migration", "qwen_image_build"}
    if (
        not isinstance(job_results, dict)
        or not isinstance(required_jobs, list)
        or set(required_jobs) != expected_jobs
        or any(job_results.get(name) != "success" for name in expected_jobs)
    ):
        raise ValueError("quality_evidence_required_backend_jobs_not_passed")
    if artifact.get("accuracy_evaluation_status") == "invalid":
        raise ValueError("quality_evidence_accuracy_dataset_invalid")

    quality_tests = artifact.get("quality_test_evidence")
    if (
        not isinstance(quality_tests, dict)
        or quality_tests.get("available") is not True
        or quality_tests.get("result") != "passed"
        or int(quality_tests.get("mapped_node_count") or 0) <= 0
        or int(quality_tests.get("contract_count") or 0) <= 0
        or quality_tests.get("errors") not in (None, [])
        or not HEX_64_RE.fullmatch(str(quality_tests.get("report_sha256") or ""))
    ):
        raise ValueError("quality_evidence_exact_test_report_not_passed")

    workflow_runs = certification.get("workflow_runs")
    if not isinstance(workflow_runs, list) or len(workflow_runs) != len(REQUIRED_WORKFLOWS):
        raise ValueError("quality_evidence_required_workflow_set_invalid")
    seen_ids: set[int] = set()
    seen_run_ids: set[int] = set()
    for item in workflow_runs:
        if not isinstance(item, dict):
            raise ValueError("quality_evidence_workflow_result_invalid")
        try:
            workflow_id = int(item.get("workflow_id") or 0)
            run_id = int(item.get("run_id") or 0)
            run_number = int(item.get("run_number") or 0)
            run_attempt = int(item.get("run_attempt") or 0)
        except (TypeError, ValueError) as exc:
            raise ValueError("quality_evidence_workflow_identity_invalid") from exc
        if (
            workflow_id in seen_ids
            or workflow_id not in REQUIRED_WORKFLOWS
            or run_id in seen_run_ids
        ):
            raise ValueError("quality_evidence_workflow_identity_invalid")
        seen_ids.add(workflow_id)
        seen_run_ids.add(run_id)
        if item.get("name") != REQUIRED_WORKFLOWS[workflow_id]:
            raise ValueError("quality_evidence_workflow_name_mismatch")
        if (
            run_id <= 0 or run_number <= 0 or run_attempt <= 0
            or item.get("head_sha") != commit_sha
            or item.get("head_branch") != "main" or item.get("event") != "push"
            or item.get("status") != "completed" or item.get("conclusion") != "success"
            or item.get("url") != (
                f"https://github.com/{EXPECTED_REPOSITORY}/actions/runs/{run_id}"
            )
        ):
            raise ValueError("quality_evidence_required_workflow_not_successful_for_exact_sha")
    if seen_ids != set(REQUIRED_WORKFLOWS):
        raise ValueError("quality_evidence_required_workflow_set_incomplete")

    source_run = next(item for item in workflow_runs if int(item["workflow_id"]) == 390605466)
    try:
        artifact_run_id = int(artifact.get("workflow_run_id") or 0)
        artifact_run_attempt = int(artifact.get("workflow_run_attempt") or 0)
        ingestion_run_id = int(certification.get("ingestion_run_id") or 0)
        ingestion_run_attempt = int(certification.get("ingestion_run_attempt") or 0)
    except (TypeError, ValueError) as exc:
        raise ValueError("quality_evidence_workflow_run_identity_invalid") from exc
    if (
        artifact_run_id != int(source_run["run_id"])
        or artifact_run_attempt != int(source_run["run_attempt"])
    ):
        raise ValueError("quality_evidence_artifact_source_run_mismatch")
    if artifact.get("workflow") != REQUIRED_WORKFLOWS[390605466]:
        raise ValueError("quality_evidence_artifact_source_workflow_mismatch")
    if ingestion_run_id != int(claims["run_id"]) or ingestion_run_attempt != int(claims["run_attempt"]):
        raise ValueError("quality_evidence_ingestion_run_claim_mismatch")
    if certification.get("workflow_ref") != claims.get("workflow_ref"):
        raise ValueError("quality_evidence_ingestion_workflow_claim_mismatch")
    if certification.get("repository") != EXPECTED_REPOSITORY:
        raise ValueError("quality_evidence_ingestion_repository_mismatch")

    source_run_url = artifact.get("workflow_run_url")
    if not isinstance(source_run_url, str) or source_run_url != source_run["url"]:
        raise ValueError("quality_evidence_source_run_url_mismatch")
    certification_run_url = certification.get("ingestion_run_url")
    expected_certification_url = (
        "https://github.com/getmycareos-star/SolenOS_backend/actions/runs/"
        + str(ingestion_run_id)
    )
    if certification_run_url != expected_certification_url:
        raise ValueError("quality_evidence_ingestion_run_url_invalid")

    manifest = {
        "schema_version": 1,
        "repository": EXPECTED_REPOSITORY,
        "commit_sha": commit_sha,
        "workflow_runs": workflow_runs,
        "ingestion_run_id": ingestion_run_id,
        "ingestion_run_attempt": ingestion_run_attempt,
        "ingestion_run_url": certification_run_url,
        "workflow_ref": claims.get("workflow_ref"),
        "artifact_sha256": actual_digest,
    }
    return artifact, manifest, actual_digest
