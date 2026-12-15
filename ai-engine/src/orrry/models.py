"""Strict Pydantic contracts for Orrry Phase 1."""

from __future__ import annotations

import hashlib
import json
import re
from enum import StrEnum
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

IDENTIFIER_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
HEX_SHA_RE = re.compile(r"^[0-9a-fA-F]{40}$")
SHORT_OR_FULL_SHA_RE = re.compile(r"^[0-9a-fA-F]{7,40}$")
SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")


def validate_safe_identifier(value: str, field_name: str = "identifier") -> str:
    """Validate an identifier has no whitespace or path traversal characters."""
    if not IDENTIFIER_RE.match(value):
        raise ValueError(f"{field_name} must match {IDENTIFIER_RE.pattern!r} (got {value!r})")
    if ".." in value:
        raise ValueError(f"{field_name} must not contain '..'")
    return value


def validate_relative_path(value: str, field_name: str = "path") -> str:
    """Validate a safe relative POSIX path with no traversal or leading slash."""
    if not value or len(value) > 512:
        raise ValueError(f"{field_name} length must be between 1 and 512")
    if value.startswith("/") or "\\" in value or "\x00" in value:
        raise ValueError(f"{field_name} must be a relative POSIX path")
    parts = value.split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise ValueError(f"{field_name} must not contain empty, '.', or '..' segments")
    return value


def canonical_json_sha256(model: BaseModel) -> str:
    """Compute a deterministic SHA-256 hex digest of a Pydantic model."""
    payload = model.model_dump(mode="json")
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


class StrictModel(BaseModel):
    """Base contract model rejecting unknown fields."""

    model_config = ConfigDict(extra="forbid")


SafeIdentifier = Annotated[str, Field(min_length=1, max_length=128)]
BoundedText = Annotated[str, Field(min_length=1, max_length=2000)]


class RunStatus(StrEnum):
    """Operational lifecycle status persisted in the runs table."""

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


class ReviewVerdict(StrEnum):
    """Structured verdict produced by the independent read-only review agent."""

    APPROVED = "APPROVED"
    CHANGES_REQUIRED = "CHANGES_REQUIRED"
    INCONCLUSIVE = "INCONCLUSIVE"


class FindingSeverity(StrEnum):
    """Severity level for review findings."""

    BLOCKING = "BLOCKING"
    NONBLOCKING = "NONBLOCKING"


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


class ReviewFinding(StrictModel):
    """Single structured finding raised by the independent review agent."""

    severity: FindingSeverity
    category: str
    file_path: str | None = None
    line: int | None = None
    evidence: str
    explanation: str
    recommendation: str

    @field_validator("category", "evidence", "explanation", "recommendation")
    @classmethod
    def _check_non_empty(cls, value: str) -> str:
        if not value or not value.strip():
            raise ValueError("must not be empty")
        if len(value) > 4000:
            raise ValueError("exceeds maximum length of 4000")
        return value

    @field_validator("line")
    @classmethod
    def _check_line(cls, value: int | None) -> int | None:
        if value is not None and value < 1:
            raise ValueError("line must be >= 1")
        return value


class ReviewReport(StrictModel):
    """Structured verdict tied to a specific candidate patch hash."""

    verdict: ReviewVerdict
    candidate_hash: str
    summary: str
    findings: list[ReviewFinding] = Field(default_factory=list)

    @field_validator("summary")
    @classmethod
    def _check_summary(cls, value: str) -> str:
        if not value or not value.strip() or len(value) > 4000:
            raise ValueError("summary must be 1..4000 chars")
        return value

    @field_validator("findings")
    @classmethod
    def _check_findings_count(cls, value: list[ReviewFinding]) -> list[ReviewFinding]:
        if len(value) > 100:
            raise ValueError("findings list must have <= 100 items")
        return value

    @field_validator("candidate_hash")
    @classmethod
    def _check_candidate_hash(cls, value: str) -> str:
        lowered = value.lower()
        if not SHA256_HEX_RE.match(lowered):
            raise ValueError("candidate_hash must be a 64-character hex digest")
        return lowered

    @model_validator(mode="after")
    def _check_blocking_consistency(self) -> ReviewReport:
        has_blocking = any(f.severity == FindingSeverity.BLOCKING for f in self.findings)
        if self.verdict == ReviewVerdict.APPROVED and has_blocking:
            raise ValueError("APPROVED review cannot contain BLOCKING findings")
        return self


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
