from __future__ import annotations

import importlib.util
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
MODULE_PATH = ROOT / "backend" / "scripts" / "build_quality_run_evidence.py"
SPEC = importlib.util.spec_from_file_location("build_quality_run_evidence", MODULE_PATH)
assert SPEC and SPEC.loader
MODULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODULE)


def _jobs(test="success", postgres="success", qwen="success"):
    return {
        "test": {"result": test},
        "postgres-migration": {"result": postgres},
        "qwen-image-build": {"result": qwen},
    }


def test_push_gate_requires_backend_postgres_and_real_qwen_success(tmp_path: Path):
    report = MODULE.build_report(
        commit_sha="a" * 40,
        run_id=123,
        server_url="https://github.com",
        repository="owner/repo",
        workflow="Backend tests",
        event_name="push",
        job_results=_jobs(qwen="failure"),
        registry_path=tmp_path / "missing.json",
    )
    assert report["gate_result"] == "not_certified"
    assert report["required_jobs"] == ["backend_tests", "postgres_migration", "qwen_image_build"]
    assert report["scope"]["individual_contracts_verified"] is False


def test_pull_request_gate_does_not_require_unscheduled_qwen_job(tmp_path: Path):
    report = MODULE.build_report(
        commit_sha="b" * 40,
        run_id=124,
        server_url="https://github.com",
        repository="owner/repo",
        workflow="Backend tests",
        event_name="pull_request",
        job_results=_jobs(qwen="skipped"),
        registry_path=tmp_path / "missing.json",
    )
    assert report["gate_result"] == "passed"
    assert report["job_results"]["qwen_image_build"] == "skipped"
    assert report["scope"]["clinical_validity_established"] is False


def test_gate_fails_closed_when_postgres_job_is_missing(tmp_path: Path):
    report = MODULE.build_report(
        commit_sha="c" * 40,
        run_id=125,
        server_url="https://github.com",
        repository="owner/repo",
        workflow="Backend tests",
        event_name="push",
        job_results={"test": {"result": "success"}},
        registry_path=tmp_path / "missing.json",
    )
    assert report["gate_result"] == "not_certified"
    assert report["job_results"]["postgres_migration"] == "missing"


def test_gate_rejects_non_exact_commit_sha(tmp_path: Path):
    try:
        MODULE.build_report(
            commit_sha="short",
            run_id=126,
            server_url="https://github.com",
            repository="owner/repo",
            workflow="Backend tests",
            event_name="push",
            job_results=_jobs(),
            registry_path=tmp_path / "missing.json",
        )
    except ValueError as exc:
        assert "40-character" in str(exc)
    else:
        raise AssertionError("short commit SHA was accepted")
