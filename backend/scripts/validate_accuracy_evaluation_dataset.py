#!/usr/bin/env python3
"""Validate independently adjudicated held-out accuracy evaluation cases.

This validator refuses to turn draft labels or model-generated labels into gold
ground truth. An empty or draft-only dataset is NOT_READY, not a zero accuracy score.
"""
from __future__ import annotations

import hashlib
import json
import re
import sys
from datetime import datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
POLICY_PATH = ROOT / "backend" / "quality" / "accuracy_evaluation_policy.json"
DATASET_PATH = ROOT / "backend" / "quality" / "accuracy_evaluation_dataset.json"
SHA256 = re.compile(r"^[0-9a-f]{64}$")
REVIEWER_ID = re.compile(r"^[A-Za-z0-9_-]{3,64}$")
REQUIRED_CASE_FIELDS = {
    "case_id", "domain", "split", "data_class", "fixture_path",
    "fixture_sha256", "expected_behavior", "annotation",
}


def validate_dataset(
    dataset: dict[str, Any],
    policy: dict[str, Any],
    *,
    root: Path = ROOT,
) -> tuple[list[str], str]:
    errors: list[str] = []
    domains = {
        item.get("id")
        for item in policy.get("domains", [])
        if isinstance(item, dict) and isinstance(item.get("id"), str)
    }
    rules = policy.get("dataset_rules", {})
    if rules.get("minimum_independent_annotators") != 2:
        errors.append("policy must require at least two independent annotators")
    if rules.get("require_human_ground_truth") is not True:
        errors.append("policy must require human ground truth")
    if rules.get("prohibit_model_self_grading") is not True:
        errors.append("policy must prohibit model self-grading")
    if policy.get("reporting_rules", {}).get("no_aggregate_accuracy_score") is not True:
        errors.append("policy must prohibit unvalidated aggregate accuracy scores")

    cases = dataset.get("cases")
    if not isinstance(cases, list):
        return errors + ["dataset.cases must be an array"], "invalid"

    seen: set[str] = set()
    all_adjudicated = bool(cases)
    for index, case in enumerate(cases):
        prefix = f"cases[{index}]"
        if not isinstance(case, dict):
            errors.append(f"{prefix} must be an object")
            all_adjudicated = False
            continue
        missing = REQUIRED_CASE_FIELDS - set(case)
        if missing:
            errors.append(f"{prefix} missing fields: {', '.join(sorted(missing))}")
            all_adjudicated = False
            continue

        case_id = case.get("case_id")
        if not isinstance(case_id, str) or not case_id.strip():
            errors.append(f"{prefix}.case_id must be non-empty")
        elif case_id in seen:
            errors.append(f"duplicate evaluation case_id: {case_id}")
        else:
            seen.add(case_id)

        if case.get("domain") not in domains:
            errors.append(f"{prefix}.domain is not declared by the evaluation policy")
        if case.get("split") != "held_out":
            errors.append(f"{prefix}.split must be held_out")
        if case.get("data_class") not in rules.get("allowed_data_classes", []):
            errors.append(f"{prefix}.data_class is not permitted")
        expected = case.get("expected_behavior")
        if not isinstance(expected, dict) or not expected:
            errors.append(f"{prefix}.expected_behavior must contain independently reviewable labels")

        fixture_path = case.get("fixture_path")
        fixture_hash = case.get("fixture_sha256")
        if not isinstance(fixture_path, str) or not fixture_path.startswith("backend/quality/evaluation_fixtures/"):
            errors.append(f"{prefix}.fixture_path must reference a repository-local evaluation fixture")
        elif ".." in Path(fixture_path).parts:
            errors.append(f"{prefix}.fixture_path cannot traverse outside the evaluation fixture directory")
        else:
            fixture = (root / fixture_path).resolve()
            try:
                fixture.relative_to(root.resolve())
            except ValueError:
                errors.append(f"{prefix}.fixture_path escapes the repository")
                fixture = None
            if fixture is not None:
                if not fixture.is_file():
                    errors.append(f"{prefix}.fixture_path does not exist")
                elif not isinstance(fixture_hash, str) or not SHA256.fullmatch(fixture_hash):
                    errors.append(f"{prefix}.fixture_sha256 must be a full SHA-256 digest")
                elif hashlib.sha256(fixture.read_bytes()).hexdigest() != fixture_hash:
                    errors.append(f"{prefix}.fixture_sha256 does not match the fixture bytes")

        annotation = case.get("annotation")
        if not isinstance(annotation, dict):
            errors.append(f"{prefix}.annotation must be an object")
            all_adjudicated = False
            continue
        if annotation.get("ground_truth_origin") != "human":
            errors.append(f"{prefix} gold labels must originate from human annotation")
        if annotation.get("model_self_graded") is not False:
            errors.append(f"{prefix} model self-grading is prohibited")

        annotators = annotation.get("annotators")
        independent_ids = set()
        if isinstance(annotators, list):
            for item in annotators:
                if not isinstance(item, dict):
                    continue
                reviewer_id = item.get("reviewer_id")
                if not isinstance(reviewer_id, str) or not REVIEWER_ID.fullmatch(reviewer_id):
                    errors.append(f"{prefix} reviewer IDs must be opaque non-PII identifiers")
                    continue
                if item.get("independent") is True:
                    independent_ids.add(reviewer_id)
        if case.get("data_class") == "deidentified":
            deid_reviewer = annotation.get("deidentification_reviewer_id")
            if annotation.get("deidentification_reviewed") is not True or not isinstance(deid_reviewer, str) or not REVIEWER_ID.fullmatch(deid_reviewer):
                errors.append(f"{prefix} deidentified fixtures require explicit de-identification review by an opaque reviewer ID")
        if annotation.get("status") == "adjudicated":
            if len(independent_ids) < 2:
                errors.append(f"{prefix} requires two distinct independent human annotators")
            adjudicator_id = annotation.get("adjudicator_id")
            if (
                not isinstance(adjudicator_id, str)
                or not REVIEWER_ID.fullmatch(adjudicator_id)
                or adjudicator_id in independent_ids
            ):
                errors.append(
                    f"{prefix} requires an independent adjudicator distinct from the annotators"
                )
            adjudicated_at = annotation.get("adjudicated_at")
            try:
                parsed_adjudicated_at = (
                    datetime.fromisoformat(adjudicated_at.replace("Z", "+00:00"))
                    if isinstance(adjudicated_at, str) else None
                )
            except ValueError:
                parsed_adjudicated_at = None
            if (
                parsed_adjudicated_at is None
                or parsed_adjudicated_at.tzinfo is None
                or parsed_adjudicated_at.utcoffset() is None
            ):
                errors.append(f"{prefix} requires a timezone-aware adjudicated_at timestamp")
            expected_decision = (
                "resolved" if annotation.get("disagreement_present") is True else "consensus"
            )
            if annotation.get("adjudication_decision") != expected_decision:
                errors.append(
                    f"{prefix} requires an explicit {expected_decision} adjudication decision"
                )
        else:
            all_adjudicated = False
            if annotation.get("status") not in {"draft", "pending_review"}:
                errors.append(f"{prefix}.annotation.status is unsupported")

    computed_status = "ready" if all_adjudicated and cases and not errors else "not_ready"
    declared_status = dataset.get("status")
    if declared_status != computed_status:
        errors.append(
            f"dataset.status must be {computed_status!r} for the current cases and annotations"
        )
        computed_status = "invalid" if errors else computed_status
    return errors, computed_status


def main() -> int:
    try:
        policy = json.loads(POLICY_PATH.read_text(encoding="utf-8"))
        dataset = json.loads(DATASET_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        print(f"ACCURACY EVALUATION DATASET INVALID: {exc}", file=sys.stderr)
        return 1
    errors, status = validate_dataset(dataset, policy)
    if errors:
        for error in errors:
            print(f"ACCURACY EVALUATION DATASET INVALID: {error}", file=sys.stderr)
        return 1
    if status == "not_ready":
        print(
            f"ACCURACY_EVALUATION=NOT_READY cases={len(dataset.get('cases', []))}; "
            "no accuracy score or clinical accuracy claim is permitted."
        )
        return 0
    print(f"ACCURACY_EVALUATION=READY cases={len(dataset['cases'])}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
