"""Core run lifecycle contracts, outcomes, check results, artifacts, and usage schemas."""

from __future__ import annotations

from enum import StrEnum
from typing import Any, Literal

from pydantic import Field, field_validator, model_validator

from orrry.domain.review_contracts import ReviewReport, ReviewVerdict
from orrry.domain.validation import (
    HEX_SHA_RE,
    SHA256_HEX_RE,
    SHORT_OR_FULL_SHA_RE,
    BoundedText,
    SafeIdentifier,
    StrictModel,
    canonical_json_sha256,
    validate_relative_path,
    validate_safe_identifier,
)


class RunStatus(StrEnum):
    """Operational lifecycle status persisted in the runs table."""

    QUEUED = "QUEUED"
    RUNNING = "RUNNING"
    INTERRUPTED = "INTERRUPTED"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"
    CANCELLED = "CANCELLED"


class Outcome(StrEnum):
    """Phase 1 terminal engine outcomes (excludes MR publication outcomes)."""

    VERIFIED_CANDIDATE = "VERIFIED_CANDIDATE"
    RESEARCH_COMPLETED = "RESEARCH_COMPLETED"
    NEEDS_HUMAN_INPUT = "NEEDS_HUMAN_INPUT"
    BLOCKED = "BLOCKED"
    FAILED = "FAILED"
    CANCELLED = "CANCELLED"


class ReproductionStatus(StrEnum):
    """Classification of bug reproduction attempts."""

    REPRODUCED = "REPRODUCED"
    PARTIALLY_REPRODUCED = "PARTIALLY_REPRODUCED"
    NOT_REPRODUCED = "NOT_REPRODUCED"
    BLOCKED = "BLOCKED"
    NOT_APPLICABLE = "NOT_APPLICABLE"


class CheckStatus(StrEnum):
    """Outcome of a single configured verification check."""

    PASS = "PASS"
    FAIL = "FAIL"
    ERROR = "ERROR"
    SKIP = "SKIP"


class IssueInput(StrictModel):
    """Normalized bug/issue payload supplied in a RunRequest."""

    id: SafeIdentifier
    title: str = Field(min_length=1, max_length=500)
    description: str = Field(min_length=1, max_length=20000)
    expected_behavior: str | None = Field(default=None, min_length=1, max_length=5000)
    actual_behavior: str | None = Field(default=None, min_length=1, max_length=5000)
    reproduction_steps: list[BoundedText] = Field(default_factory=list, max_length=50)
    acceptance_criteria: list[BoundedText] = Field(default_factory=list, max_length=50)
    evidence_links: list[BoundedText] = Field(default_factory=list, max_length=50)

    @field_validator("id")
    @classmethod
    def _check_id(cls, value: str) -> str:
        return validate_safe_identifier(value, "issue.id")

    @field_validator("title", "description")
    @classmethod
    def _check_non_blank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("must not be blank")
        return value


class RunRequest(StrictModel):
    """Validated input request for a single investigation run."""

    schema_version: Literal[1] = 1
    run_id: SafeIdentifier
    repository_id: SafeIdentifier
    base_commit_override: str | None = Field(default=None, min_length=7, max_length=40)
    issue: IssueInput

    @field_validator("run_id")
    @classmethod
    def _check_run_id(cls, value: str) -> str:
        return validate_safe_identifier(value, "run_id")

    @field_validator("repository_id")
    @classmethod
    def _check_repository_id(cls, value: str) -> str:
        return validate_safe_identifier(value, "repository_id")

    @field_validator("base_commit_override")
    @classmethod
    def _check_base_commit_override(cls, value: str | None) -> str | None:
        if value is None:
            return None
        if not SHORT_OR_FULL_SHA_RE.match(value):
            raise ValueError("base_commit_override must be a 7-40 character hex commit SHA")
        return value.lower()

    def canonical_hash(self) -> str:
        """Return deterministic SHA-256 hash of this request."""
        return canonical_json_sha256(self)


class CheckResult(StrictModel):
    """Execution outcome of a profile check computed by trusted verification code."""

    name: SafeIdentifier
    status: CheckStatus
    required: bool
    duration_seconds: float = Field(ge=0.0)
    exit_code: int | None = None
    evidence_ref: str | None = Field(default=None, min_length=1, max_length=512)

    @field_validator("name")
    @classmethod
    def _check_name(cls, value: str) -> str:
        return validate_safe_identifier(value, "check.name")


class UsageSummary(StrictModel):
    """Cumulative resource and model usage tracked across a run."""

    model_calls: int = Field(default=0, ge=0)
    input_tokens: int = Field(default=0, ge=0)
    output_tokens: int = Field(default=0, ge=0)
    estimated_cost_usd: float = Field(default=0.0, ge=0.0)
    cost_estimation_status: Literal["estimated", "unknown_pricing"] = "unknown_pricing"
    tool_calls: int = Field(default=0, ge=0)
    fix_attempts: int = Field(default=0, ge=0)
    hypotheses_evaluated: int = Field(default=0, ge=0)
    active_seconds: float = Field(default=0.0, ge=0.0)


class ArtifactRef(StrictModel):
    """Content-addressed metadata for a persisted private run artifact."""

    artifact_id: SafeIdentifier
    kind: SafeIdentifier
    relative_path: str = Field(min_length=1, max_length=512)
    sha256: str = Field(min_length=64, max_length=64)
    size_bytes: int = Field(ge=0)

    @field_validator("artifact_id", "kind")
    @classmethod
    def _check_ids(cls, value: str) -> str:
        return validate_safe_identifier(value, "artifact identifier")

    @field_validator("relative_path")
    @classmethod
    def _check_path(cls, value: str) -> str:
        return validate_relative_path(value, "relative_path")

    @field_validator("sha256")
    @classmethod
    def _check_sha256(cls, value: str) -> str:
        lowered = value.lower()
        if not SHA256_HEX_RE.match(lowered):
            raise ValueError("sha256 must be a 64-character hex digest")
        return lowered


class RunResult(StrictModel):
    """Versioned terminal run result emitted by trusted engine code."""

    schema_version: Literal[1] = 1
    run_id: SafeIdentifier
    issue_id: SafeIdentifier
    repository_id: SafeIdentifier
    outcome: Outcome
    summary: str = Field(min_length=1, max_length=8000)
    base_commit: str | None = Field(default=None, min_length=40, max_length=40)
    candidate_hash: str | None = Field(default=None, min_length=64, max_length=64)
    reproduction_status: ReproductionStatus
    evidence_refs: list[str] = Field(default_factory=list, max_length=200)
    patch_ref: str | None = Field(default=None, min_length=1, max_length=512)
    checks: list[CheckResult] = Field(default_factory=list, max_length=100)
    review: ReviewReport | None = None
    usage: UsageSummary = Field(default_factory=UsageSummary)
    limitations: list[BoundedText] = Field(default_factory=list, max_length=100)
    questions: list[BoundedText] = Field(default_factory=list, max_length=50)
    artifacts: list[ArtifactRef] = Field(default_factory=list, max_length=200)

    @field_validator("run_id", "issue_id", "repository_id")
    @classmethod
    def _check_ids(cls, value: str) -> str:
        return validate_safe_identifier(value, "result identifier")

    @field_validator("base_commit")
    @classmethod
    def _check_base_commit(cls, value: str | None) -> str | None:
        if value is None:
            return None
        if not HEX_SHA_RE.match(value):
            raise ValueError("base_commit must be a 40-character hex Git SHA")
        return value.lower()

    @field_validator("candidate_hash")
    @classmethod
    def _check_candidate_hash(cls, value: str | None) -> str | None:
        if value is None:
            return None
        lowered = value.lower()
        if not SHA256_HEX_RE.match(lowered):
            raise ValueError("candidate_hash must be a 64-character hex digest")
        return lowered

    @model_validator(mode="after")
    def _enforce_verification_honesty(self) -> RunResult:
        if self.outcome != Outcome.VERIFIED_CANDIDATE:
            return self

        if self.base_commit is None:
            raise ValueError("VERIFIED_CANDIDATE requires base_commit")
        if self.candidate_hash is None or self.patch_ref is None:
            raise ValueError("VERIFIED_CANDIDATE requires candidate_hash and patch_ref")
        if self.reproduction_status != ReproductionStatus.REPRODUCED:
            raise ValueError("VERIFIED_CANDIDATE requires REPRODUCED status")

        required_checks = [c for c in self.checks if c.required]
        if not required_checks:
            raise ValueError("VERIFIED_CANDIDATE requires at least one required check")
        failing = [c.name for c in required_checks if c.status != CheckStatus.PASS]
        if failing:
            raise ValueError(
                f"VERIFIED_CANDIDATE cannot have non-passing required checks: {failing}"
            )

        if self.review is None or self.review.verdict != ReviewVerdict.APPROVED:
            raise ValueError("VERIFIED_CANDIDATE requires an APPROVED review")
        if self.review.candidate_hash != self.candidate_hash:
            raise ValueError(
                "VERIFIED_CANDIDATE review.candidate_hash must match result candidate_hash"
            )
        return self

    def to_json_dict(self) -> dict[str, Any]:
        """Serialize as JSON-compatible dictionary."""
        return self.model_dump(mode="json")
