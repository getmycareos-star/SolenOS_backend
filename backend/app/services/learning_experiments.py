"""Controlled-experiment rules for product-improvement proposals.

A proposal is a product-quality experiment, never a clinical change. Nothing here
modifies a model, prompt, policy or care record. Verification evidence is a
structured record bound to an exact commit, workflow run and named passing tests.
The API independently verifies the canonical GitHub Actions run, trusted workflow
and reporter revisions, test job, exact-commit artifact, report schema, registry
digest and requested test outcomes before it can mark a proposal verified.

"""
import hashlib
import json
import math
import re
from datetime import datetime, timedelta, timezone
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

MAX_TEST_WINDOW_DAYS = 90
ALLOWED_REPOSITORY = "getmycareos-star/SolenOS_backend"


class TestOutcome(BaseModel):
    __test__ = False
    model_config = ConfigDict(extra="forbid")
    test_id: str = Field(pattern=r"^backend/tests/[A-Za-z0-9_./-]+\.py::[A-Za-z0-9_\[\]-]+$", max_length=200)
    outcome: Literal["passed"]


class VerificationEvidence(BaseModel):
    model_config = ConfigDict(extra="forbid")
    repository: Literal["getmycareos-star/SolenOS_backend"]
    commit_sha: str = Field(pattern=r"^[0-9a-f]{40}$")
    workflow_name: str = Field(pattern=r"^[A-Za-z0-9 _\.\-—]{3,120}$")
    workflow_run_id: int = Field(gt=0, lt=10**13)
    run_conclusion: Literal["success"]
    completed_at: datetime
    tests: list[TestOutcome] = Field(min_length=1, max_length=50)


def canonical_hash(value) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"), default=str).encode()).hexdigest()


def baseline_hash(aggregate_fingerprint: str, baseline: dict) -> str:
    return canonical_hash({"aggregate": aggregate_fingerprint, "baseline": baseline})


def evidence_binding(improvement_id: str, baseline_sha256: str, evidence: dict, result_metrics: dict) -> str:
    return canonical_hash({"improvement": improvement_id, "baseline": baseline_sha256,
                           "evidence": evidence, "results": result_metrics})


def design_gaps(row) -> list[str]:
    """Names of experiment-design fields still missing before approval."""
    gaps = []
    if not (row.owner or "").strip():
        gaps.append("owner")
    start, end = row.test_window_start, row.test_window_end
    if not start or not end or end <= start or end - start > timedelta(days=MAX_TEST_WINDOW_DAYS):
        gaps.append("test_window")
    for name in ("cohort", "guardrails", "stop_conditions", "evaluation_plan"):
        if not getattr(row, name):
            gaps.append(name)
    for name in ("guardrails", "stop_conditions"):
        thresholds = getattr(row, name) or {}
        if thresholds and any(
            not isinstance(value, (int, float))
            or isinstance(value, bool)
            or not math.isfinite(float(value))
            for value in thresholds.values()
        ):
            gaps.append(f"{name}_numeric")
    return gaps


def _num(metrics: dict, key: str):
    value = metrics.get(key)
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def guardrail_breaches(row, results: dict) -> list[str]:
    """Guardrails are {metric: max_allowed}; a missing or exceeding metric is a breach."""
    breaches = []
    for key, limit in (row.guardrails or {}).items():
        value = _num(results, key)
        if value is None or not isinstance(limit, (int, float)) or isinstance(limit, bool) or value > limit:
            breaches.append(key)
    return sorted(breaches)


def stop_condition_hits(row, results: dict) -> list[str]:
    """Stop conditions are {metric: threshold}; reaching the threshold stops the experiment."""
    hits = []
    for key, limit in (row.stop_conditions or {}).items():
        value = _num(results, key)
        if (
            value is None
            or not isinstance(limit, (int, float))
            or isinstance(limit, bool)
            or not math.isfinite(float(limit))
            or value >= limit
        ):
            hits.append(key)
    return sorted(hits)


def as_utc(value: datetime) -> datetime:
    return value.astimezone(timezone.utc) if value.tzinfo else value.replace(tzinfo=timezone.utc)


def success_criteria_failures(criteria: dict, baseline: dict, results: dict) -> list[str]:
    """Evaluate numeric success criteria against a frozen baseline and measured results.

    Supported keys are <metric>_reduction_pct, <metric>_improvement_pct,
    <metric>_at_most and <metric>_at_least. Relative criteria resolve
    <metric>_pct first, then <metric>. Unsupported or unmeasurable criteria fail closed.
    """
    failures = []
    if not isinstance(criteria, dict) or not criteria:
        return ["success_criteria_missing"]
    if not isinstance(baseline, dict) or not isinstance(results, dict):
        return ["baseline_or_result_metrics_invalid"]
    for criterion, threshold in criteria.items():
        if (
            not isinstance(criterion, str)
            or not isinstance(threshold, (int, float))
            or isinstance(threshold, bool)
            or not math.isfinite(float(threshold))
            or threshold < 0
        ):
            failures.append(str(criterion))
            continue
        if criterion.endswith("_reduction_pct") or criterion.endswith("_improvement_pct"):
            suffix = "_reduction_pct" if criterion.endswith("_reduction_pct") else "_improvement_pct"
            metric = criterion[:-len(suffix)]
            metric_key = metric + "_pct" if metric + "_pct" in baseline or metric + "_pct" in results else metric
            before = _num(baseline, metric_key)
            after = _num(results, metric_key)
            if before is None or after is None or before == 0:
                failures.append(criterion)
                continue
            change_pct = ((before - after) / abs(before) * 100.0) if suffix == "_reduction_pct" else ((after - before) / abs(before) * 100.0)
            if not math.isfinite(change_pct) or change_pct < float(threshold):
                failures.append(criterion)
        elif criterion.endswith("_at_most"):
            value = _num(results, criterion[:-len("_at_most")])
            if value is None or value > threshold:
                failures.append(criterion)
        elif criterion.endswith("_at_least"):
            value = _num(results, criterion[:-len("_at_least")])
            if value is None or value < threshold:
                failures.append(criterion)
        else:
            failures.append(criterion)
    return sorted(set(failures))
