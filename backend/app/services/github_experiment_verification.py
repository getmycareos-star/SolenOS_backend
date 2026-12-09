"""Independent GitHub Actions verification for learning experiment evidence.

Only the canonical SolenOS backend repository and its main-branch backend
validation workflow are accepted. Verification fails closed on API errors,
missing artifacts, stale/mismatched SHAs, unsuccessful jobs or test outcomes.
"""
from __future__ import annotations

import base64
import hashlib
import io
import json
import os
import urllib.error
import urllib.request
import zipfile
from datetime import datetime, timezone

REPOSITORY = "getmycareos-star/SolenOS_backend"
WORKFLOW_NAME = "Backend tests — main validation"
WORKFLOW_PATH = ".github/workflows/backend-tests.yml"
TRUSTED_WORKFLOW_BLOB_SHA = "1fbf379958572afd4f1c2c8db4774313578aeb90"
TRUSTED_REPORT_PLUGIN_BLOB_SHA = "a1488844402bca74d94a5709589fc0326b9a00a3"
TRUSTED_CONTRACT_REGISTRY_BLOB_SHA = "d6dc2deddc5b994da8165e9c6210e4ab0dacfa5b"
TRUSTED_TEST_RUNNER_BLOB_SHA = "3d3b245bbf074f705ad4d9fa2f0c8a7530a750df"
TRUSTED_TEST_IMAGE_BLOB_SHA = "2efeb1ed1a1c7913125d5a8599f8d45fa0c90bc4"
TRUSTED_RESULT_VALIDATOR_BLOB_SHA = "9f8ced812f2700d8e9e5ec74e428be2eb56008f6"
API_ROOT = "https://api.github.com"


class GitHubEvidenceError(ValueError):
    pass


class GitHubEvidenceUnavailable(GitHubEvidenceError):
    pass


def _api_json(path: str):
    headers = {
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "SolenOS-learning-evidence-verifier",
    }
    token = os.getenv("GITHUB_TOKEN") or os.getenv("GH_TOKEN")
    if token:
        headers["Authorization"] = f"Bearer {token}"
    request = urllib.request.Request(API_ROOT + path, headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=12) as response:
            return json.loads(response.read().decode("utf-8"))
    except (urllib.error.URLError, TimeoutError, ValueError) as exc:
        raise GitHubEvidenceUnavailable("GitHub verification service is temporarily unavailable.") from exc


class _NoCredentialRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Do not forward API credentials to GitHub's signed artifact storage URL."""
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        redirected = super().redirect_request(req, fp, code, msg, headers, newurl)
        if redirected is not None:
            redirected.remove_header("Authorization")
            redirected.remove_header("Cookie")
        return redirected


def _artifact_zip(artifact_id: int, max_bytes: int = 10 * 1024 * 1024) -> bytes:
    headers = {
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "SolenOS-learning-evidence-verifier",
    }
    token = os.getenv("GITHUB_TOKEN") or os.getenv("GH_TOKEN")
    if token:
        headers["Authorization"] = f"Bearer {token}"
    request = urllib.request.Request(
        f"{API_ROOT}/repos/{REPOSITORY}/actions/artifacts/{artifact_id}/zip",
        headers=headers,
    )
    try:
        opener = urllib.request.build_opener(_NoCredentialRedirectHandler())
        with opener.open(request, timeout=20) as response:
            payload = response.read(max_bytes + 1)
            if len(payload) > max_bytes:
                raise GitHubEvidenceError("The exact-commit quality artifact exceeds the verification size limit.")
            return payload
    except (urllib.error.URLError, TimeoutError) as exc:
        raise GitHubEvidenceUnavailable("GitHub test evidence artifact could not be downloaded.") from exc


def verify_github_actions_evidence(evidence, required_test_ids: list[str]) -> dict:
    """Return independently verified metadata or raise GitHubEvidenceError."""
    if evidence.repository != REPOSITORY:
        raise GitHubEvidenceError("Evidence repository is not the trusted SolenOS repository.")
    if evidence.workflow_name != WORKFLOW_NAME:
        raise GitHubEvidenceError("Only the canonical backend validation workflow is accepted.")

    run = _api_json(f"/repos/{REPOSITORY}/actions/runs/{evidence.workflow_run_id}")
    repository = (run.get("repository") or {}).get("full_name")
    if not repository or repository.lower() != REPOSITORY.lower():
        raise GitHubEvidenceError("Workflow run repository identity is missing or mismatched.")
    if int(run.get("id") or 0) != evidence.workflow_run_id:
        raise GitHubEvidenceError("GitHub returned a different workflow run identifier.")
    if (run.get("path") or "").split("@", 1)[0] != WORKFLOW_PATH or run.get("name") != WORKFLOW_NAME:
        raise GitHubEvidenceError("Workflow run does not match the trusted workflow definition.")
    workflow_blob = _api_json(
        f"/repos/{REPOSITORY}/contents/{WORKFLOW_PATH}?ref={evidence.commit_sha}"
    )
    if workflow_blob.get("sha") != TRUSTED_WORKFLOW_BLOB_SHA:
        raise GitHubEvidenceError("The workflow definition at this commit is not the pinned trusted version.")
    report_plugin = _api_json(
        f"/repos/{REPOSITORY}/contents/backend/scripts/quality_pytest_plugin.py?ref={evidence.commit_sha}"
    )
    if report_plugin.get("sha") != TRUSTED_REPORT_PLUGIN_BLOB_SHA:
        raise GitHubEvidenceError("The test-result reporter at this commit is not the pinned trusted version.")
    contract_registry = _api_json(
        f"/repos/{REPOSITORY}/contents/backend/quality/quality_contracts.json?ref={evidence.commit_sha}"
    )
    if contract_registry.get("sha") != TRUSTED_CONTRACT_REGISTRY_BLOB_SHA:
        raise GitHubEvidenceError("The quality-contract registry at this commit is not the pinned trusted version.")
    encoded_registry = contract_registry.get("content")
    if not isinstance(encoded_registry, str):
        raise GitHubEvidenceError("GitHub did not return the pinned quality-contract registry content.")
    try:
        registry_bytes = base64.b64decode(encoded_registry, validate=False)
    except (ValueError, TypeError) as exc:
        raise GitHubEvidenceError("The pinned quality-contract registry content is not valid base64.") from exc
    registry_sha256 = hashlib.sha256(registry_bytes).hexdigest()
    trusted_execution_files = (
        ("ci/run-backend-tests.sh", TRUSTED_TEST_RUNNER_BLOB_SHA),
        ("ci/Dockerfile.backend-tests", TRUSTED_TEST_IMAGE_BLOB_SHA),
        ("backend/scripts/validate_quality_test_results.py", TRUSTED_RESULT_VALIDATOR_BLOB_SHA),
    )
    for trusted_path, expected_blob_sha in trusted_execution_files:
        trusted_file = _api_json(
            f"/repos/{REPOSITORY}/contents/{trusted_path}?ref={evidence.commit_sha}"
        )
        if trusted_file.get("sha") != expected_blob_sha:
            raise GitHubEvidenceError(
                f"The test execution component {trusted_path} is not the pinned trusted version."
            )
    if run.get("head_branch") != "main" or run.get("event") not in {"push", "workflow_dispatch"}:
        raise GitHubEvidenceError("Evidence must come from a main-branch backend validation run.")
    if run.get("head_sha") != evidence.commit_sha:
        raise GitHubEvidenceError("Workflow run commit SHA does not match submitted evidence.")
    if run.get("status") != "completed" or run.get("conclusion") != "success":
        raise GitHubEvidenceError("GitHub does not report this workflow run as successful.")
    if not isinstance(run.get("updated_at"), str) or not isinstance(run.get("created_at"), str):
        raise GitHubEvidenceError("GitHub workflow run timestamps are missing.")
    try:
        actual_completed_at = datetime.fromisoformat(run["updated_at"].replace("Z", "+00:00"))
        run_created_at = datetime.fromisoformat(run["created_at"].replace("Z", "+00:00"))
    except ValueError as exc:
        raise GitHubEvidenceError("GitHub workflow run timestamps are invalid.") from exc
    if actual_completed_at < run_created_at:
        raise GitHubEvidenceError("GitHub workflow completion timestamp is invalid.")
    submitted_completed_at = evidence.completed_at
    if submitted_completed_at.tzinfo is None:
        submitted_completed_at = submitted_completed_at.replace(tzinfo=timezone.utc)
    else:
        submitted_completed_at = submitted_completed_at.astimezone(timezone.utc)
    if abs((submitted_completed_at - actual_completed_at).total_seconds()) > 300:
        raise GitHubEvidenceError("Submitted completion time does not match GitHub's workflow timestamp.")

    jobs_payload = _api_json(f"/repos/{REPOSITORY}/actions/runs/{evidence.workflow_run_id}/jobs?per_page=100")
    jobs = jobs_payload.get("jobs", [])
    test_job = next((job for job in jobs if job.get("name") == "test"), None)
    if not test_job or test_job.get("status") != "completed" or test_job.get("conclusion") != "success":
        raise GitHubEvidenceError("The backend test job did not complete successfully.")
    if test_job.get("head_sha") and test_job["head_sha"] != evidence.commit_sha:
        raise GitHubEvidenceError("Backend test job ran against a different commit.")

    artifacts = _api_json(f"/repos/{REPOSITORY}/actions/runs/{evidence.workflow_run_id}/artifacts?per_page=100")
    expected_artifact_name = f"solenos-quality-contract-tests-{evidence.commit_sha}"
    artifact = next((
        item for item in artifacts.get("artifacts", [])
        if item.get("name") == expected_artifact_name and not item.get("expired")
    ), None)
    if not artifact:
        raise GitHubEvidenceError("The exact-commit quality test artifact is missing or expired.")
    artifact_size = artifact.get("size_in_bytes")
    if not isinstance(artifact_size, int) or artifact_size <= 0 or artifact_size > 10 * 1024 * 1024:
        raise GitHubEvidenceError("The exact-commit quality artifact has an invalid or excessive size.")

    try:
        archive = zipfile.ZipFile(io.BytesIO(_artifact_zip(int(artifact["id"]))))
    except (zipfile.BadZipFile, KeyError) as exc:
        raise GitHubEvidenceError("The quality test artifact is not a valid ZIP archive.") from exc
    report_file = next((name for name in archive.namelist() if name.endswith("quality-test-results.json")), None)
    if not report_file:
        raise GitHubEvidenceError("The quality test artifact contains no test-results report.")
    report_info = archive.getinfo(report_file)
    if report_info.file_size <= 0 or report_info.file_size > 5 * 1024 * 1024:
        raise GitHubEvidenceError("The quality test report has an invalid or excessive uncompressed size.")
    try:
        report = json.loads(archive.read(report_file).decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError, zipfile.BadZipFile) as exc:
        raise GitHubEvidenceError("The quality test report is not valid UTF-8 JSON.") from exc
    if not isinstance(report, dict) or report.get("schema_version") != 1 or report.get("artifact_type") != "solenos_quality_contract_test_results":
        raise GitHubEvidenceError("The uploaded test report has an unsupported schema.")
    if report.get("commit_sha") != evidence.commit_sha or int(report.get("workflow_run_id") or 0) != evidence.workflow_run_id:
        raise GitHubEvidenceError("The test report is not bound to this exact workflow run and commit.")
    if report.get("overall_result") != "passed":
        raise GitHubEvidenceError("The exact-commit quality test report is not fully passing.")
    if report.get("quality_contract_register_sha256") != registry_sha256:
        raise GitHubEvidenceError("The test report was generated from a different quality-contract registry.")

    results = report.get("test_results")
    expected_nodeids = report.get("expected_nodeids")
    if not isinstance(results, dict) or not isinstance(expected_nodeids, list):
        raise GitHubEvidenceError("The quality test report has no exact test-result map.")
    if set(results) != set(expected_nodeids):
        raise GitHubEvidenceError("The quality test report's expected test list and result map disagree.")
    requested = set(required_test_ids)
    missing = sorted(requested - results.keys())
    failed = sorted(test_id for test_id in requested if results.get(test_id) != "passed")
    if missing or failed:
        raise GitHubEvidenceError("One or more submitted test IDs are missing or not passed.")

    completed_at = actual_completed_at
    return {
        "verified": True,
        "repository": REPOSITORY,
        "workflow_path": WORKFLOW_PATH,
        "workflow_name": WORKFLOW_NAME,
        "workflow_run_id": evidence.workflow_run_id,
        "commit_sha": evidence.commit_sha,
        "run_conclusion": "success",
        "completed_at": completed_at.isoformat(),
        "verified_at": datetime.now(timezone.utc).isoformat(),
        "artifact_name": expected_artifact_name,
        "artifact_id": artifact["id"],
        "verified_test_count": len(requested),
        "verified_test_ids": sorted(requested),
    }
