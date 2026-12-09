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
