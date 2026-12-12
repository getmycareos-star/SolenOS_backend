import base64
import hashlib
import io
import json
import zipfile
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from app.services.github_experiment_verification import (
    GitHubEvidenceError,
    verify_github_actions_evidence,
)


def _evidence():
    return SimpleNamespace(
        repository="getmycareos-star/SolenOS_backend",
        workflow_name="Backend tests — main validation",
        workflow_run_id=123456,
        commit_sha="a" * 40,
        completed_at=datetime.now(timezone.utc),
    )


def _registry_content():
    return b'{"contracts":[{"id":"learning","test_nodeids":["test_retention","test_aggregation"]}]}'


def _report():
    return {
        "schema_version": 1,
        "artifact_type": "solenos_quality_contract_test_results",
        "quality_contract_register_sha256": hashlib.sha256(_registry_content()).hexdigest(),
        "commit_sha": "a" * 40,
        "workflow_run_id": 123456,
        "overall_result": "passed",
        "expected_nodeids": [
            "backend/tests/test_learning_maintenance_postgres.py::test_retention",
            "backend/tests/test_learning_maintenance_postgres.py::test_aggregation",
        ],
        "test_results": {
            "backend/tests/test_learning_maintenance_postgres.py::test_retention": "passed",
            "backend/tests/test_learning_maintenance_postgres.py::test_aggregation": "passed",
        },
    }


def _archive():
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("quality-test-results.json", json.dumps(_report()))
    return buffer.getvalue()


def _api_responses():
    completed = datetime.now(timezone.utc)
    started = completed - timedelta(minutes=1)
    return [
        {
            "id": 123456,
            "repository": {"full_name": "getmycareos-star/SolenOS_backend"},
            "path": ".github/workflows/backend-tests.yml@refs/heads/main",
            "name": "Backend tests — main validation",
            "head_branch": "main",
            "event": "push",
            "head_sha": "a" * 40,
            "status": "completed",
            "conclusion": "success",
            "created_at": started.isoformat(),
            "updated_at": completed.isoformat(),
        },
        {"sha": "1fbf379958572afd4f1c2c8db4774313578aeb90"},
        {"sha": "a1488844402bca74d94a5709589fc0326b9a00a3"},
        {
            "sha": "13d037a88aa85e6a3c8709fa43589aae3d5d8bee",
            "content": base64.b64encode(_registry_content()).decode("ascii"),
            "encoding": "base64",
        },
        {"sha": "3d3b245bbf074f705ad4d9fa2f0c8a7530a750df"},
        {"sha": "2efeb1ed1a1c7913125d5a8599f8d45fa0c90bc4"},
        {"sha": "9f8ced812f2700d8e9e5ec74e428be2eb56008f6"},
        {"jobs": [{
            "name": "test", "status": "completed", "conclusion": "success",
            "head_sha": "a" * 40,
        }]},
        {"artifacts": [{
            "id": 777, "name": "solenos-quality-contract-tests-" + "a" * 40,
            "expired": False, "size_in_bytes": 1024,
        }]},
    ]


def test_github_evidence_verifies_exact_commit_run_and_test_report():
    evidence = _evidence()
    with patch(
        "app.services.github_experiment_verification._api_json",
        side_effect=_api_responses(),
    ), patch(
        "app.services.github_experiment_verification._artifact_zip",
        return_value=_archive(),
    ):
        result = verify_github_actions_evidence(evidence, [
            "backend/tests/test_learning_maintenance_postgres.py::test_retention",
            "backend/tests/test_learning_maintenance_postgres.py::test_aggregation",
        ])
    assert result["verified"] is True
    assert result["verified_test_count"] == 2
    assert result["artifact_id"] == 777


@pytest.mark.parametrize("mutation", [
    {"head_sha": "b" * 40},
    {"conclusion": "failure"},
    {"head_branch": "feature"},
    {"path": ".github/workflows/other.yml@refs/heads/main"},
])
def test_github_evidence_rejects_untrusted_workflow_run(mutation):
    evidence = _evidence()
    responses = _api_responses()
    responses[0] = {**responses[0], **mutation}
    with patch(
        "app.services.github_experiment_verification._api_json",
        side_effect=responses,
    ):
        with pytest.raises(GitHubEvidenceError):
            verify_github_actions_evidence(
                evidence,
                ["backend/tests/test_learning_maintenance_postgres.py::test_retention"],
            )


def test_github_evidence_rejects_report_built_from_different_registry():
    evidence = _evidence()
    report = _report()
    report["quality_contract_register_sha256"] = "0" * 64
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("quality-test-results.json", json.dumps(report))
    with patch(
        "app.services.github_experiment_verification._api_json",
        side_effect=_api_responses(),
    ), patch(
        "app.services.github_experiment_verification._artifact_zip",
        return_value=buffer.getvalue(),
    ):
        with pytest.raises(GitHubEvidenceError, match="different quality-contract registry"):
            verify_github_actions_evidence(
                evidence,
                ["backend/tests/test_learning_maintenance_postgres.py::test_retention"],
            )


@pytest.mark.parametrize("response_index", [4, 5, 6])
def test_github_evidence_rejects_unpinned_test_execution_components(response_index):
    evidence = _evidence()
    responses = _api_responses()
    responses[response_index] = {"sha": "b" * 40}
    with patch(
        "app.services.github_experiment_verification._api_json",
        side_effect=responses,
    ):
        with pytest.raises(GitHubEvidenceError, match="not the pinned trusted version"):
            verify_github_actions_evidence(
                evidence,
                ["backend/tests/test_learning_maintenance_postgres.py::test_retention"],
            )


def test_github_evidence_rejects_test_not_present_or_not_passed():
    evidence = _evidence()
    report = _report()
    report["test_results"]["backend/tests/test_learning_maintenance_postgres.py::test_aggregation"] = "failed"
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("quality-test-results.json", json.dumps(report))
    with patch(
        "app.services.github_experiment_verification._api_json",
        side_effect=_api_responses(),
    ), patch(
        "app.services.github_experiment_verification._artifact_zip",
        return_value=buffer.getvalue(),
    ):
        with pytest.raises(GitHubEvidenceError):
            verify_github_actions_evidence(
                evidence,
                ["backend/tests/test_learning_maintenance_postgres.py::test_aggregation"],
            )
