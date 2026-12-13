import base64
import hashlib
import json
import time
from types import SimpleNamespace

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from jose import jwt

from app.services import quality_engine_evidence as quality_evidence
from app.services.quality_engine_evidence import (
    EXPECTED_REPOSITORY,
    EXPECTED_WORKFLOW_REF,
    GITHUB_ISSUER,
    GITHUB_OIDC_AUDIENCE,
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
            "run_number": 2000 + index,
            "run_attempt": 1,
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
        "workflow_run_attempt": backend_run["run_attempt"],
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


def test_quality_evidence_rejects_missing_or_invalid_workflow_attempt_identity():
    payload, claims = _envelope()
    payload["certification"]["workflow_runs"][0]["run_attempt"] = 0
    with pytest.raises(ValueError, match="required_workflow_not_successful_for_exact_sha"):
        validate_quality_evidence_envelope(payload, claims)

    payload, claims = _envelope()
    payload["certification"]["workflow_runs"][0]["run_number"] = 0
    with pytest.raises(ValueError, match="required_workflow_not_successful_for_exact_sha"):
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


def test_quality_evidence_rejects_artifact_from_an_older_backend_run_attempt():
    payload, claims = _envelope()
    payload["artifact_json"] = payload["artifact_json"].replace(
        '"workflow_run_attempt": 1',
        '"workflow_run_attempt": 2',
    )
    payload["artifact_sha256"] = hashlib.sha256(
        payload["artifact_json"].encode("utf-8")
    ).hexdigest()
    with pytest.raises(ValueError, match="artifact_source_run_mismatch"):
        validate_quality_evidence_envelope(payload, claims)


def test_quality_evidence_rejects_a_mismatched_ingestion_oidc_run_claim():
    payload, claims = _envelope()
    claims["run_id"] = "10000"
    with pytest.raises(ValueError, match="ingestion_run_claim_mismatch"):
        validate_quality_evidence_envelope(payload, claims)


def test_quality_evidence_rejects_invalid_oidc_tokens_without_network_access():
    with pytest.raises(ValueError, match="oidc_header_invalid|oidc_verification_failed"):
        verify_github_actions_oidc_token("not-a-jwt")

def _base64url(value):
    return base64.urlsafe_b64encode(value).rstrip(b"=").decode("ascii")


def _signed_github_token(*, repository=EXPECTED_REPOSITORY, ref="refs/heads/main",
                         workflow_ref=EXPECTED_WORKFLOW_REF, event_name="workflow_run"):
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    public_numbers = private_key.public_key().public_numbers()
    jwk = {
        "kty": "RSA",
        "kid": "quality-test-key",
        "use": "sig",
        "alg": "RS256",
        "n": _base64url(public_numbers.n.to_bytes((public_numbers.n.bit_length() + 7) // 8, "big")),
        "e": _base64url(public_numbers.e.to_bytes((public_numbers.e.bit_length() + 7) // 8, "big")),
    }
    now = int(time.time())
    claims = {
        "iss": GITHUB_ISSUER,
        "aud": GITHUB_OIDC_AUDIENCE,
        "iat": now,
        "nbf": now,
        "exp": now + 300,
        "repository": repository,
        "ref": ref,
        "workflow_ref": workflow_ref,
        "event_name": event_name,
        "run_id": "9999",
        "run_attempt": "1",
    }
    private_pem = private_key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    token = jwt.encode(claims, private_pem, algorithm="RS256", headers={"kid": "quality-test-key"})
    return token, jwk


def test_github_oidc_verifier_accepts_only_the_trusted_main_certification_workflow(monkeypatch):
    token, jwk = _signed_github_token()
    quality_evidence._github_signing_keys.cache_clear()
    monkeypatch.setattr(
        quality_evidence.httpx,
        "get",
        lambda *args, **kwargs: SimpleNamespace(
            raise_for_status=lambda: None,
            json=lambda: {"keys": [jwk]},
        ),
    )
    claims = verify_github_actions_oidc_token(token)
    assert claims["repository"] == EXPECTED_REPOSITORY
    assert claims["workflow_ref"] == EXPECTED_WORKFLOW_REF

    token, jwk = _signed_github_token(ref="refs/heads/feature/untrusted")
    monkeypatch.setattr(
        quality_evidence.httpx,
        "get",
        lambda *args, **kwargs: SimpleNamespace(
            raise_for_status=lambda: None,
            json=lambda: {"keys": [jwk]},
        ),
    )
    quality_evidence._github_signing_keys.cache_clear()
    with pytest.raises(ValueError, match="ref_not_authorized"):
        verify_github_actions_oidc_token(token)

    token, jwk = _signed_github_token(workflow_ref="attacker/repository/.github/workflows/other.yml@refs/heads/main")
    monkeypatch.setattr(
        quality_evidence.httpx,
        "get",
        lambda *args, **kwargs: SimpleNamespace(
            raise_for_status=lambda: None,
            json=lambda: {"keys": [jwk]},
        ),
    )
    quality_evidence._github_signing_keys.cache_clear()
    with pytest.raises(ValueError, match="workflow_not_authorized"):
        verify_github_actions_oidc_token(token)

