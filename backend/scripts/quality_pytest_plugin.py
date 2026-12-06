"""Pytest plugin that records exact outcomes for registered Quality Engine test nodes.

Only node IDs and pass/fail/skip metadata are recorded. Test output, care text,
credentials and fixture payloads are never copied into the quality report.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from typing import Any

ROOT = Path.cwd()
REGISTRY_PATH = ROOT / "backend" / "quality" / "quality_contracts.json"


def build_report(
    registry: dict[str, Any],
    outcomes: dict[str, str],
    *,
    commit_sha: str | None,
    workflow_run_id: int | None,
    registry_sha256: str,
) -> dict[str, Any]:
    expected = sorted({
        nodeid
        for contract in registry.get("contracts", [])
        for nodeid in contract.get("test_nodeids", [])
    })
    test_results = {
        nodeid: outcomes.get(nodeid, "not_collected")
        for nodeid in expected
    }
    contract_results = []
    for contract in registry.get("contracts", []):
        nodes = contract.get("test_nodeids", [])
        statuses = {nodeid: test_results.get(nodeid, "not_collected") for nodeid in nodes}
        result = "passed" if nodes and all(status == "passed" for status in statuses.values()) else (
            "failed" if any(status == "failed" for status in statuses.values()) else "incomplete"
        )
        contract_results.append({
            "contract_id": contract.get("id"),
            "verification_state": contract.get("verification_state"),
            "mapped_test_result": result,
            "test_results": statuses,
            "uncovered_failure_modes": contract.get("uncovered_failure_modes", []),
            "known_gaps": contract.get("known_gaps", []),
        })
    all_passed = bool(expected) and all(status == "passed" for status in test_results.values())
    return {
        "schema_version": 1,
        "artifact_type": "solenos_quality_contract_test_results",
        "commit_sha": commit_sha,
        "workflow_run_id": workflow_run_id,
        "quality_contract_register_sha256": registry_sha256,
        "expected_nodeids": expected,
        "test_results": test_results,
        "contract_results": contract_results,
        "overall_result": "passed" if all_passed else (
            "failed" if any(status == "failed" for status in test_results.values()) else "incomplete"
        ),
        "scope": {
            "test_outcomes_only": True,
            "contracts_with_known_gaps_remain_partial": True,
            "clinical_validity_established": False,
            "note": "A passing mapped test set does not close listed coverage gaps or certify clinical validity.",
        },
    }


def pytest_configure(config: Any) -> None:
    registry = json.loads(REGISTRY_PATH.read_text(encoding="utf-8"))
    plugin = config.pluginmanager.getplugin("solenos_quality_contracts")
    if plugin is not None:
        return
    state = _PluginState(registry)
    config.pluginmanager.register(state, "solenos_quality_contracts")


class _PluginState:
    def __init__(self, registry: dict[str, Any]) -> None:
        self.registry = registry
        self.expected = {
            nodeid
            for contract in registry.get("contracts", [])
            for nodeid in contract.get("test_nodeids", [])
        }
        self.phases: dict[str, dict[str, str]] = {}

    def pytest_runtest_logreport(self, report: Any) -> None:
        nodeid = report.nodeid
        if nodeid not in self.expected:
            return
        self.phases.setdefault(nodeid, {})[report.when] = report.outcome

    def pytest_sessionfinish(self, session: Any, exitstatus: int) -> None:
        outcomes: dict[str, str] = {}
        for nodeid, phases in self.phases.items():
            if "failed" in phases.values():
                outcomes[nodeid] = "failed"
            elif "skipped" in phases.values():
                outcomes[nodeid] = "skipped"
            elif phases.get("call") == "passed":
                outcomes[nodeid] = "passed"
            else:
                outcomes[nodeid] = "not_collected"

        registry_hash = hashlib.sha256(REGISTRY_PATH.read_bytes()).hexdigest()
        raw_run_id = os.environ.get("GITHUB_RUN_ID")
        report = build_report(
            self.registry,
            outcomes,
            commit_sha=os.environ.get("GITHUB_SHA"),
            workflow_run_id=int(raw_run_id) if raw_run_id and raw_run_id.isdigit() else None,
            registry_sha256=registry_hash,
        )
        output = Path(os.environ.get(
            "SOLENOS_QUALITY_TEST_REPORT",
            str(ROOT / "reports" / "quality-test-results.json"),
        ))
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
        print(
            "SOLENOS_QUALITY_CONTRACT_TESTS="
            + report["overall_result"].upper()
            + f" ({len(report['expected_nodeids'])} exact node IDs)"
        )
