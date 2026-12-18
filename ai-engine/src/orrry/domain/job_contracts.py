"""Durable job scheduling and ownership contracts for Phase 2."""

from __future__ import annotations

from datetime import datetime
from enum import StrEnum

from pydantic import Field

from orrry.domain.validation import StrictModel


class JobStatus(StrEnum):
    """Scheduling and ownership state stored in the PostgreSQL `jobs` table."""

    PENDING = "PENDING"
    RUNNING = "RUNNING"
    RECOVERING = "RECOVERING"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"
    CANCELLED = "CANCELLED"
    BLOCKED = "BLOCKED"


TERMINAL_JOB_STATUSES: frozenset[JobStatus] = frozenset(
    {
        JobStatus.COMPLETED,
        JobStatus.FAILED,
        JobStatus.CANCELLED,
        JobStatus.BLOCKED,
    }
)

ALLOWED_JOB_TRANSITIONS: dict[JobStatus, frozenset[JobStatus]] = {
    JobStatus.PENDING: frozenset({JobStatus.RUNNING, JobStatus.CANCELLED}),
    JobStatus.RUNNING: frozenset(
        {JobStatus.RECOVERING, JobStatus.COMPLETED, JobStatus.FAILED, JobStatus.BLOCKED}
    ),
    JobStatus.RECOVERING: frozenset(
        {
            JobStatus.PENDING,
            JobStatus.COMPLETED,
            JobStatus.CANCELLED,
            JobStatus.FAILED,
            JobStatus.BLOCKED,
        }
    ),
    JobStatus.COMPLETED: frozenset(),
    JobStatus.FAILED: frozenset(),
    JobStatus.CANCELLED: frozenset(),
    JobStatus.BLOCKED: frozenset(),
}


class JobRecord(StrictModel):
    """Typed row projection from the PostgreSQL `jobs` table."""

    run_id: str
    status: JobStatus
    worker_id: str | None = None
    execution_generation: int = Field(ge=0)
    max_attempts: int = Field(ge=1)
    available_at: datetime
    heartbeat_at: datetime | None = None
    lease_expires_at: datetime | None = None
    cancel_requested_at: datetime | None = None
    last_error: str | None = None
    created_at: datetime
    updated_at: datetime
