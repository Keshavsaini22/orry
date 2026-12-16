"""Review verdict and finding schemas shared by review agents and run results."""

from __future__ import annotations

from enum import StrEnum

from pydantic import Field, field_validator, model_validator

from orrry.domain.validation import SHA256_HEX_RE, StrictModel


class ReviewVerdict(StrEnum):
    """Structured verdict produced by the independent read-only review agent."""

    APPROVED = "APPROVED"
    CHANGES_REQUIRED = "CHANGES_REQUIRED"
    INCONCLUSIVE = "INCONCLUSIVE"


class FindingSeverity(StrEnum):
    """Severity level for review findings."""

    BLOCKING = "BLOCKING"
    NONBLOCKING = "NONBLOCKING"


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
