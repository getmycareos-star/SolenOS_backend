#!/usr/bin/env python3
"""Validate critical quality-contract traceability without pretending to certify behavior.

This gate checks that critical invariants have real test-file anchors and that any
claimed verification carries exact-commit workflow evidence. It deliberately does
not infer correctness, accuracy, clinical validity, or runtime health from mappings.
"""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_REGISTRY = ROOT / "backend" / "quality" / "quality_contracts.json"
CONTRACT_ID = re.compile(r"^QG-[A-Z0-9-]+$")
SHA = re.compile(r"^[0-9a-f]{40}$")
TEST_DECLARATION = re.compile(
    r"^\s*(?:async\s+)?def\s+test_[A-Za-z0-9_]+\s*\(|\bit\s*\(|\btest\s*\(",
    re.MULTILINE,
)
REQUIRED_FIELDS = {
    "id", "domain", "severity", "invariant", "authoritative_boundary",
    "required_failure_modes", "test_files", "test_nodeids", "failure_mode_coverage", "uncovered_failure_modes", "known_gaps", "verification_state",
}


def _unique_json_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate JSON object key: {key}")
        result[key] = value
    return result


def _inside(root: Path, candidate: Path) -> bool:
    try:
        candidate.resolve().relative_to(root.resolve())
        return True
    except ValueError:
        return False


def validate_registry(root: Path = ROOT, registry_path: Path = DEFAULT_REGISTRY) -> list[str]:
    """Return structural/traceability errors; an empty list is not a behavior certificate."""
    errors: list[str] = []
    root = root.resolve()
    registry_path = registry_path.resolve()
    if not _inside(root, registry_path):
        return ["registry path escapes repository root"]
    if not registry_path.is_file():
        return [f"quality contract register is missing: {registry_path}"]

    try:
        payload: Any = json.loads(registry_path.read_text(encoding="utf-8"), object_pairs_hook=_unique_json_object)
    except (OSError, json.JSONDecodeError, ValueError) as exc:
        return [f"quality contract register cannot be read as JSON: {exc}"]

    if not isinstance(payload, dict) or payload.get("schema_version") != 1:
        return ["quality contract register must be an object with schema_version=1"]
    policy = payload.get("evidence_policy")
    if not isinstance(policy, dict):
        errors.append("evidence_policy must be an object")
    else:
        allowed_states = {"mapped_unverified", "partially_mapped", "verified"}
        configured_states = policy.get("allowed_states")
        if not isinstance(configured_states, list) or any(not isinstance(item, str) for item in configured_states) or set(configured_states) != allowed_states:
            errors.append("evidence_policy.allowed_states must define the three supported states")
        if policy.get("no_aggregate_accuracy_score") is not True:
            errors.append("quality policy must prohibit an unvalidated aggregate accuracy score")
        required_evidence = {
            "commit_sha", "workflow_run_url", "workflow_run_id", "conclusion", "test_nodeids"
        }
        configured_evidence = policy.get("verified_requires")
        if not isinstance(configured_evidence, list) or any(not isinstance(item, str) for item in configured_evidence) or set(configured_evidence) != required_evidence:
            errors.append("verified_requires must require exact SHA, workflow run and test node IDs")

    contracts = payload.get("contracts") if isinstance(payload, dict) else None
    if not isinstance(contracts, list) or not contracts:
        return errors + ["contracts must be a non-empty array"]

    seen: set[str] = set()
    for index, contract in enumerate(contracts):
        prefix = f"contracts[{index}]"
        if not isinstance(contract, dict):
            errors.append(f"{prefix} must be an object")
            continue
        missing = REQUIRED_FIELDS - set(contract)
        if missing:
            errors.append(f"{prefix} missing fields: {', '.join(sorted(missing))}")
            continue

        contract_id = contract.get("id")
        if not isinstance(contract_id, str) or not CONTRACT_ID.fullmatch(contract_id):
            errors.append(f"{prefix}.id is invalid")
        elif contract_id in seen:
            errors.append(f"duplicate quality contract id: {contract_id}")
        else:
            seen.add(contract_id)

        if contract.get("severity") not in {"critical", "high", "medium"}:
            errors.append(f"{prefix}.severity must be critical, high or medium")
        for field in ("domain", "invariant", "authoritative_boundary"):
            if not isinstance(contract.get(field), str) or not contract[field].strip():
                errors.append(f"{prefix}.{field} must be non-empty text")

        failure_modes = contract.get("required_failure_modes")
        if not isinstance(failure_modes, list) or not failure_modes or any(
            not isinstance(mode, str) or not mode.strip() for mode in failure_modes
        ):
            errors.append(f"{prefix}.required_failure_modes must be a non-empty string array")

        if isinstance(failure_modes, list) and all(isinstance(mode, str) for mode in failure_modes) and len(failure_modes) != len(set(failure_modes)):
            errors.append(f"{prefix}.required_failure_modes contains duplicates")

        test_files = contract.get("test_files")
        if not isinstance(test_files, list) or not test_files:
            errors.append(f"{prefix}.test_files must be a non-empty array")
            test_files = []
        elif any(not isinstance(item, str) for item in test_files):
            errors.append(f"{prefix}.test_files entries must be strings")
            test_files = []
        elif len(test_files) != len(set(test_files)):
            errors.append(f"{prefix}.test_files contains duplicates")

        for relative in test_files:
            if not isinstance(relative, str) or not relative.startswith("backend/tests/"):
                errors.append(f"{prefix} test anchor must be under backend/tests/: {relative!r}")
                continue
            candidate = (root / relative).resolve()
            if not _inside(root, candidate):
                errors.append(f"{prefix} test anchor escapes repository root: {relative}")
                continue
            if not candidate.is_file():
                errors.append(f"{prefix} test anchor does not exist: {relative}")
                continue
            try:
                source = candidate.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError) as exc:
                errors.append(f"{prefix} test anchor cannot be read: {relative}: {exc}")
                continue
            if not TEST_DECLARATION.search(source):
                errors.append(f"{prefix} test anchor contains no discoverable test declaration: {relative}")

        nodeids = contract.get("test_nodeids")
        if not isinstance(nodeids, list) or not nodeids:
            errors.append(f"{prefix}.test_nodeids must contain exact pytest node IDs")
            nodeids = []
        elif any(not isinstance(nodeid, str) for nodeid in nodeids):
            errors.append(f"{prefix}.test_nodeids entries must be strings")
            nodeids = []
        elif len(nodeids) != len(set(nodeids)):
            errors.append(f"{prefix}.test_nodeids contains duplicates")
        for nodeid in nodeids:
            if not isinstance(nodeid, str) or "::" not in nodeid:
                errors.append(f"{prefix} has an invalid test node ID: {nodeid!r}")
                continue
            relative, symbol = nodeid.split("::", 1)
            # Pytest parameter IDs are suffixes, not part of the Python
            # function name. Validate the declared test function while
            # preserving the exact parameterized node ID in the registry.
            symbol = symbol.split("[", 1)[0]
            if relative not in test_files:
                errors.append(f"{prefix} node ID is not backed by a declared test file: {nodeid}")
                continue
            candidate = (root / relative).resolve()
            if not _inside(root, candidate) or not candidate.is_file():
                continue
            try:
                source = candidate.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                continue
            declaration = re.compile(
                r"^\s*(?:async\s+)?def\s+" + re.escape(symbol) + r"\s*\(",
                re.MULTILINE,
            )
            if not declaration.search(source):
                errors.append(f"{prefix} references a missing test function: {nodeid}")

        required_modes = contract.get("required_failure_modes")
        coverage = contract.get("failure_mode_coverage")
        uncovered = contract.get("uncovered_failure_modes")
        if not isinstance(coverage, dict):
            errors.append(f"{prefix}.failure_mode_coverage must be an object")
            coverage = {}
        if not isinstance(uncovered, list) or any(
            not isinstance(mode, str) or not mode.strip() for mode in uncovered
        ):
            errors.append(f"{prefix}.uncovered_failure_modes must be a string array")
            uncovered = []
        if isinstance(uncovered, list) and all(isinstance(mode, str) for mode in uncovered) and len(uncovered) != len(set(uncovered)):
            errors.append(f"{prefix}.uncovered_failure_modes contains duplicates")
        if isinstance(coverage, dict) and any(
            not isinstance(mode, str) or not mode.strip() for mode in coverage
        ):
            errors.append(f"{prefix}.failure_mode_coverage contains an invalid failure-mode key")
        covered_modes = set(coverage)
        uncovered_modes = set(uncovered)
        required_mode_set = set(required_modes) if isinstance(required_modes, list) and all(
            isinstance(mode, str) for mode in required_modes
        ) else set()
        if covered_modes & uncovered_modes:
            errors.append(f"{prefix} failure modes cannot be both covered and uncovered")
        if covered_modes | uncovered_modes != required_mode_set:
            errors.append(f"{prefix} covered and uncovered modes must partition required_failure_modes")
        for mode, references in coverage.items():
            if not isinstance(references, list) or not references:
                errors.append(f"{prefix} covered failure mode {mode!r} requires test node IDs")
                continue
            for reference in references:
                if reference not in nodeids:
                    errors.append(f"{prefix} failure mode {mode!r} references an undeclared test node: {reference!r}")

        known_gaps = contract.get("known_gaps")
        if not isinstance(known_gaps, list) or any(
            not isinstance(gap, str) or not gap.strip() for gap in known_gaps
        ):
            errors.append(f"{prefix}.known_gaps must be a string array")

        state = contract.get("verification_state")
        if state not in {"mapped_unverified", "partially_mapped", "verified"}:
            errors.append(f"{prefix}.verification_state is unsupported: {state!r}")
        if isinstance(known_gaps, list) and known_gaps and state != "partially_mapped":
            errors.append(f"{prefix} with known_gaps must remain partially_mapped")
        if state == "verified":
            if known_gaps or uncovered:
                errors.append(f"{prefix} cannot be verified while known_gaps or uncovered failure modes remain")
            evidence = contract.get("verification_evidence")
            if not isinstance(evidence, dict):
                errors.append(f"{prefix} verified state requires verification_evidence")
                continue
            sha = evidence.get("commit_sha")
            if not isinstance(sha, str) or not SHA.fullmatch(sha):
                errors.append(f"{prefix} verified evidence requires a full 40-character commit SHA")
            if not isinstance(evidence.get("workflow_run_url"), str) or not evidence["workflow_run_url"].startswith("https://"):
                errors.append(f"{prefix} verified evidence requires an HTTPS workflow_run_url")
            if not isinstance(evidence.get("workflow_run_id"), int) or evidence["workflow_run_id"] <= 0:
                errors.append(f"{prefix} verified evidence requires a positive workflow_run_id")
            if evidence.get("conclusion") != "success":
                errors.append(f"{prefix} verified evidence requires conclusion=success")
            evidence_nodeids = evidence.get("test_nodeids")
            if not isinstance(evidence_nodeids, list) or not evidence_nodeids or any(
                not isinstance(nodeid, str) or not nodeid.strip() for nodeid in evidence_nodeids
            ):
                errors.append(f"{prefix} verified evidence requires non-empty test_nodeids")
            elif set(evidence_nodeids) != set(nodeids):
                errors.append(f"{prefix} verified evidence must cover exactly the contract test_nodeids")
    return errors


def main() -> int:
    errors = validate_registry()
    if errors:
        for error in errors:
            print(f"QUALITY CONTRACT REGISTER INVALID: {error}", file=sys.stderr)
        return 1
    payload = json.loads(DEFAULT_REGISTRY.read_text(encoding="utf-8"))
    critical = sum(item["severity"] == "critical" for item in payload["contracts"])
    print(
        f"PASS: {len(payload['contracts'])} quality contracts have valid test-file anchors "
        f"({critical} critical). This validates traceability structure only; "
        "it does not certify test execution or application behavior."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
