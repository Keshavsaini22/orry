"""Unit tests for strict Pydantic contracts in orrry.models."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from orrry.models import (
    CheckResult,
    CheckStatus,
    FindingSeverity,
    Outcome,
    ReproductionStatus,
    ReviewFinding,
    ReviewReport,
    ReviewVerdict,
    RunRequest,
    RunResult,
)

VALID_SHA = "a" * 40
VALID_SHA256 = "b" * 64


def _valid_request_payload() -> dict[str, object]:
    return {
        "schema_version": 1,
        "run_id": "run-001",
        "repository_id": "sample-service",
        "issue": {
            "id": "BUG-123",
            "title": "Duplicate reservation",
            "description": "Concurrent requests reserve the same item",
            "expected_behavior": "Only one succeeds",
            "reproduction_steps": ["Send two concurrent POST requests"],
            "acceptance_criteria": ["Second request returns conflict"],
        },
    }


def test_run_request_accepts_valid_payload_and_canonical_hash_is_stable() -> None:
    req1 = RunRequest.model_validate(_valid_request_payload())
    req2 = RunRequest.model_validate(_valid_request_payload())
    assert req1.canonical_hash() == req2.canonical_hash()

    modified = _valid_request_payload()
    modified["run_id"] = "run-002"
    req3 = RunRequest.model_validate(modified)
    assert req1.canonical_hash() != req3.canonical_hash()


def test_run_request_rejects_unknown_fields_and_unsafe_identifiers() -> None:
    payload = _valid_request_payload()
    payload["unexpected"] = "nope"
    with pytest.raises(ValidationError):
        RunRequest.model_validate(payload)

    bad_repo = _valid_request_payload()
    bad_repo["repository_id"] = "../etc/passwd"
    with pytest.raises(ValidationError):
        RunRequest.model_validate(bad_repo)

    bad_sha = _valid_request_payload()
    bad_sha["base_commit_override"] = "not-a-sha"
    with pytest.raises(ValidationError):
        RunRequest.model_validate(bad_sha)


def test_run_request_normalizes_base_commit_override_lowercase() -> None:
    payload = _valid_request_payload()
    payload["base_commit_override"] = "ABCDEF1234"
    req = RunRequest.model_validate(payload)
    assert req.base_commit_override == "abcdef1234"


def test_review_report_rejects_approved_with_blocking_finding() -> None:
    with pytest.raises(ValidationError):
        ReviewReport(
            verdict=ReviewVerdict.APPROVED,
            candidate_hash=VALID_SHA256,
            summary="Looks good",
            findings=[
                ReviewFinding(
                    severity=FindingSeverity.BLOCKING,
                    category="correctness",
                    evidence="line 10",
                    explanation="Null check missing",
                    recommendation="Add guard",
                )
            ],
        )


def test_run_result_verified_candidate_enforces_honesty_invariants() -> None:
    base_kwargs = {
        "run_id": "run-001",
        "issue_id": "BUG-123",
        "repository_id": "sample-service",
        "outcome": Outcome.VERIFIED_CANDIDATE,
        "summary": "Fixed race condition",
        "base_commit": VALID_SHA,
        "candidate_hash": VALID_SHA256,
        "reproduction_status": ReproductionStatus.REPRODUCED,
        "patch_ref": "patches/candidate.diff",
        "checks": [
            CheckResult(
                name="unit",
                status=CheckStatus.PASS,
                required=True,
                duration_seconds=1.2,
                exit_code=0,
            )
        ],
        "review": ReviewReport(
            verdict=ReviewVerdict.APPROVED,
            candidate_hash=VALID_SHA256,
            summary="Verified minimal fix",
            findings=[],
        ),
    }
    valid = RunResult.model_validate(base_kwargs)
    assert valid.outcome == Outcome.VERIFIED_CANDIDATE

    # Missing reproduction cannot be VERIFIED_CANDIDATE
    not_reproduced = dict(base_kwargs, reproduction_status=ReproductionStatus.NOT_REPRODUCED)
    with pytest.raises(ValidationError):
        RunResult.model_validate(not_reproduced)

    # Failing required check cannot be VERIFIED_CANDIDATE
    failed_check = dict(
        base_kwargs,
        checks=[
            CheckResult(
                name="unit",
                status=CheckStatus.FAIL,
                required=True,
                duration_seconds=1.0,
                exit_code=1,
            )
        ],
    )
    with pytest.raises(ValidationError):
        RunResult.model_validate(failed_check)

    # Mismatched review candidate_hash cannot pass
    mismatched_review = dict(
        base_kwargs,
        review=ReviewReport(
            verdict=ReviewVerdict.APPROVED,
            candidate_hash="c" * 64,
            summary="Stale review",
            findings=[],
        ),
    )
    with pytest.raises(ValidationError):
        RunResult.model_validate(mismatched_review)


def test_run_result_allows_research_completed_without_patch() -> None:
    result = RunResult(
        run_id="run-001",
        issue_id="BUG-123",
        repository_id="sample-service",
        outcome=Outcome.RESEARCH_COMPLETED,
        summary="Could not reproduce locally; documented findings.",
        reproduction_status=ReproductionStatus.NOT_REPRODUCED,
        limitations=["Requires external fixture"],
    )
    assert result.patch_ref is None
