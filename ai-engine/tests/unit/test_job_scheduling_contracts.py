"""Unit tests for Phase 2 Milestone 1 contracts, scheduler config, and migrations."""

from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import ValidationError

from orrry.app import JobService
from orrry.config import SchedulerConfig
from orrry.domain import (
    ALLOWED_JOB_TRANSITIONS,
    TERMINAL_JOB_STATUSES,
    JobStatus,
    RunStatus,
)
from orrry.storage import discover_migrations

MIGRATIONS_DIR = Path(__file__).resolve().parents[2] / "migrations"


def test_scheduler_config_validates_defaults_and_safety_margins() -> None:
    cfg = SchedulerConfig()
    assert cfg.concurrency == 2
    assert cfg.lease_seconds == 60
    assert cfg.heartbeat_interval_seconds == 15
    assert cfg.max_attempts == 3

    with pytest.raises(ValidationError, match="2x heartbeat"):
        SchedulerConfig(lease_seconds=20, heartbeat_interval_seconds=15)

    with pytest.raises(ValidationError, match="termination_grace_seconds"):
        SchedulerConfig(
            lease_seconds=30, heartbeat_interval_seconds=10, termination_grace_seconds=30
        )

    with pytest.raises(ValidationError, match="retry_cap_seconds"):
        SchedulerConfig(retry_initial_seconds=30, retry_cap_seconds=10)


def test_job_status_state_machine_and_migration_discovery() -> None:
    assert RunStatus.QUEUED.value == "QUEUED"
    assert JobStatus.RUNNING in ALLOWED_JOB_TRANSITIONS[JobStatus.PENDING]
    assert JobStatus.CANCELLED in ALLOWED_JOB_TRANSITIONS[JobStatus.PENDING]
    assert JobStatus.PENDING in ALLOWED_JOB_TRANSITIONS[JobStatus.RECOVERING]
    for terminal in TERMINAL_JOB_STATUSES:
        assert ALLOWED_JOB_TRANSITIONS[terminal] == frozenset()

    found = discover_migrations(MIGRATIONS_DIR)
    assert [version for version, _, _ in found] == ["001_runs", "002_jobs"]


def test_job_service_does_not_expose_unvalidated_recovery_or_requeue_methods() -> None:
    assert not hasattr(JobService, "recover_run")
    assert not hasattr(JobService, "requeue_run")
    assert not hasattr(JobService, "requeue_eligible_run")
