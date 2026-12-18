"""Transactional PostgreSQL job queue, lease fencing, and state-transition repository."""

from __future__ import annotations

import threading
from collections.abc import Callable, Iterable, Sequence
from datetime import datetime
from typing import Any

import psycopg
from psycopg.types.json import Jsonb
from pydantic import BaseModel, ConfigDict

from orrry.domain.job_contracts import TERMINAL_JOB_STATUSES, JobRecord, JobStatus
from orrry.domain.run_contracts import Outcome, RunRequest, RunResult, RunStatus, UsageSummary
from orrry.security.secret_redaction import redact_secrets
from orrry.storage.errors import (
    JobTransitionError,
    OwnershipLostError,
    PersistenceError,
    RunConflictError,
)
from orrry.storage.postgres_run_lock import derive_advisory_lock_key
from orrry.storage.postgres_run_repository import WORKFLOW_VERSION, RunRecord, row_to_run_record

MAX_LAST_ERROR_CHARS = 2000


class SubmissionResult(BaseModel):
    """Atomic result of durable run/job submission."""

    model_config = ConfigDict(extra="forbid")

    run: RunRecord
    job: JobRecord
    created: bool


class ClaimedJob(BaseModel):
    """Atomically claimed job paired with its run projection."""

    model_config = ConfigDict(extra="forbid")

    run: RunRecord
    job: JobRecord


def _sanitize_error(reason: str | None, secrets: Iterable[str] = ()) -> str | None:
    if reason is None:
        return None
    scrubbed = redact_secrets(reason.strip(), extra_secrets=secrets)
    if not scrubbed:
        return None
    if len(scrubbed) > MAX_LAST_ERROR_CHARS:
        return scrubbed[:MAX_LAST_ERROR_CHARS]
    return scrubbed


def _row_to_job_record(row: dict[str, Any]) -> JobRecord:
    return JobRecord(
        run_id=row["run_id"],
        status=JobStatus(row["status"]),
        worker_id=row["worker_id"],
        execution_generation=row["execution_generation"],
        max_attempts=row["max_attempts"],
        available_at=row["available_at"],
        heartbeat_at=row["heartbeat_at"],
        lease_expires_at=row["lease_expires_at"],
        cancel_requested_at=row["cancel_requested_at"],
        last_error=row["last_error"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )


class PostgresJobRepository:
    """Thread-safe PostgreSQL operations for durable Phase 2 `jobs` and fenced `runs` updates."""

    def __init__(
        self,
        conn: psycopg.Connection[dict[str, Any]],
        *,
        secrets_to_redact: Iterable[str] = (),
    ) -> None:
        self._conn = conn
        self._secrets = tuple(secrets_to_redact)
        self._lock = threading.RLock()

    def submit_run_and_job(
        self,
        request: RunRequest,
        *,
        profile_hash: str,
        max_attempts: int = 3,
        workflow_version: str = WORKFLOW_VERSION,
    ) -> SubmissionResult:
        """Atomically enqueue a new run + pending job, or return an idempotent match."""
        if max_attempts < 1:
            raise ValueError("max_attempts must be >= 1")
        request_payload = request.model_dump(mode="json")
        request_hash = request.canonical_hash()
        usage_payload = UsageSummary().model_dump(mode="json")

        with self._lock, self._conn.transaction():
            self._conn.execute(
                "SELECT pg_advisory_xact_lock(%s)",
                (derive_advisory_lock_key("run", request.run_id),),
            )
            run_row = self._conn.execute(
                """
                INSERT INTO runs (
                    run_id,
                    request,
                    request_hash,
                    profile_hash,
                    workflow_version,
                    status,
                    usage
                )
                VALUES (%s, %s, %s, %s, %s, 'QUEUED', %s)
                ON CONFLICT (run_id) DO NOTHING
                RETURNING *
                """,
                (
                    request.run_id,
                    Jsonb(request_payload),
                    request_hash,
                    profile_hash,
                    workflow_version,
                    Jsonb(usage_payload),
                ),
            ).fetchone()

            if run_row is not None:
                job_row = self._conn.execute(
                    """
                    INSERT INTO jobs (run_id, status, max_attempts)
                    VALUES (%s, 'PENDING', %s)
                    RETURNING *
                    """,
                    (request.run_id, max_attempts),
                ).fetchone()
                if job_row is None:
                    raise PersistenceError(f"Failed to insert job row for {request.run_id!r}")
                return SubmissionResult(
                    run=row_to_run_record(run_row),
                    job=_row_to_job_record(job_row),
                    created=True,
                )

            # Duplicate run_id: lock jobs before runs to preserve global lock order.
            existing_job = self._conn.execute(
                "SELECT * FROM jobs WHERE run_id = %s FOR UPDATE",
                (request.run_id,),
            ).fetchone()
            existing_run = self._conn.execute(
                "SELECT * FROM runs WHERE run_id = %s FOR UPDATE",
                (request.run_id,),
            ).fetchone()
            if existing_run is None:
                raise PersistenceError(
                    f"Run {request.run_id!r} vanished during concurrent submit reread"
                )
            if (
                existing_run["request_hash"] != request_hash
                or existing_run["profile_hash"] != profile_hash
                or existing_run["workflow_version"] != workflow_version
            ):
                raise RunConflictError(
                    f"Run {request.run_id!r} already exists with different request, "
                    "profile, or workflow version"
                )
            if existing_job is None:
                raise RunConflictError(
                    f"Run {request.run_id!r} exists as a historical unscheduled Phase 1 run "
                    "and cannot be submitted as a duplicate scheduled job"
                )
            return SubmissionResult(
                run=row_to_run_record(existing_run),
                job=_row_to_job_record(existing_job),
                created=False,
            )

    def get_job(self, run_id: str) -> JobRecord | None:
        """Fetch a job row by run_id or return None if absent."""
        with self._lock, self._conn.transaction():
            row = self._conn.execute(
                "SELECT * FROM jobs WHERE run_id = %s",
                (run_id,),
            ).fetchone()
            return _row_to_job_record(row) if row is not None else None

    def get_run_and_job(self, run_id: str) -> tuple[RunRecord, JobRecord | None] | None:
        """Fetch the run record and optional job record (preserving historical Phase 1 runs)."""
        with self._lock, self._conn.transaction():
            run_row = self._conn.execute(
                "SELECT * FROM runs WHERE run_id = %s",
                (run_id,),
            ).fetchone()
            if run_row is None:
                return None
            job_row = self._conn.execute(
                "SELECT * FROM jobs WHERE run_id = %s",
                (run_id,),
            ).fetchone()
            return (
                row_to_run_record(run_row),
                _row_to_job_record(job_row) if job_row is not None else None,
            )

    def list_jobs(
        self,
        *,
        statuses: Sequence[JobStatus] | None = None,
        limit: int = 100,
    ) -> list[JobRecord]:
        """List scheduled jobs ordered by availability, creation time, and run_id."""
        capped = max(1, min(limit, 500))
        with self._lock, self._conn.transaction():
            if statuses:
                status_values = [s.value for s in statuses]
                rows = self._conn.execute(
                    """
                    SELECT * FROM jobs
                    WHERE status = ANY(%s)
                    ORDER BY available_at, created_at, run_id
                    LIMIT %s
                    """,
                    (status_values, capped),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    """
                    SELECT * FROM jobs
                    ORDER BY available_at, created_at, run_id
                    LIMIT %s
                    """,
                    (capped,),
                ).fetchall()
            return [_row_to_job_record(row) for row in rows]

    def list_recovery_candidates(self) -> list[JobRecord]:
        """List active/recovering jobs requiring startup or periodic recovery inspection."""
        return self.list_jobs(statuses=[JobStatus.RUNNING, JobStatus.RECOVERING], limit=500)

    def try_locked_run_prune(
        self,
        *,
        run_id: str,
        cutoff_utc: datetime,
        protect_checkpoints: bool,
        protect_results: bool,
        on_unprotected: Callable[[], bool],
    ) -> bool:
        """Hold per-run lock and recheck DB lifecycle/checkpoint refs before deleting artifacts."""
        lock_key = derive_advisory_lock_key("run", run_id)
        with self._lock, self._conn.transaction():
            lock_row = self._conn.execute(
                "SELECT pg_try_advisory_xact_lock(%s) AS acquired",
                (lock_key,),
            ).fetchone()
            if not lock_row or not lock_row["acquired"]:
                return False

            job_row = self._conn.execute(
                "SELECT status, updated_at FROM jobs WHERE run_id = %s FOR SHARE",
                (run_id,),
            ).fetchone()
            if job_row is not None:
                job_status = JobStatus(job_row["status"])
                if job_status in (
                    JobStatus.PENDING,
                    JobStatus.RUNNING,
                    JobStatus.RECOVERING,
                    JobStatus.BLOCKED,
                ):
                    return False
                if job_row["updated_at"] > cutoff_utc:
                    return False

            run_row = self._conn.execute(
                "SELECT status, result_ref, updated_at FROM runs WHERE run_id = %s FOR SHARE",
                (run_id,),
            ).fetchone()
            if run_row is not None:
                if run_row["status"] in (
                    RunStatus.QUEUED.value,
                    RunStatus.RUNNING.value,
                    RunStatus.INTERRUPTED.value,
                ):
                    return False
                if run_row["updated_at"] > cutoff_utc:
                    return False
                if protect_results and run_row["result_ref"] is not None:
                    return False

            if protect_checkpoints:
                reg = self._conn.execute("SELECT to_regclass('checkpoints') AS tbl").fetchone()
                if reg and reg["tbl"] is not None:
                    ckpt = self._conn.execute(
                        "SELECT 1 FROM checkpoints WHERE thread_id = %s LIMIT 1",
                        (run_id,),
                    ).fetchone()
                    if ckpt is not None:
                        return False

            return on_unprotected()

    def claim_next_pending_job(self, *, worker_id: str, lease_seconds: int) -> ClaimedJob | None:
        """Atomically claim one eligible PENDING job and set runs.status='RUNNING'."""
        cleaned_worker = worker_id.strip()
        if not cleaned_worker:
            raise ValueError("worker_id must be non-empty")
        if lease_seconds < 1:
            raise ValueError("lease_seconds must be >= 1")

        with self._lock, self._conn.transaction():
            job_row = self._conn.execute(
                """
                WITH next_job AS (
                    SELECT run_id
                    FROM jobs
                    WHERE status = 'PENDING'
                      AND available_at <= clock_timestamp()
                      AND cancel_requested_at IS NULL
                      AND execution_generation < max_attempts
                    ORDER BY available_at, created_at, run_id
                    FOR UPDATE SKIP LOCKED
                    LIMIT 1
                )
                UPDATE jobs j
                SET
                    status = 'RUNNING',
                    worker_id = %(worker_id)s,
                    execution_generation = j.execution_generation + 1,
                    heartbeat_at = clock_timestamp(),
                    lease_expires_at = clock_timestamp() + make_interval(secs => %(lease_seconds)s),
                    updated_at = clock_timestamp()
                FROM next_job n
                WHERE j.run_id = n.run_id
                RETURNING j.*
                """,
                {"worker_id": cleaned_worker, "lease_seconds": lease_seconds},
            ).fetchone()
            if job_row is None:
                return None

            run_row = self._conn.execute(
                """
                UPDATE runs
                SET status = 'RUNNING', updated_at = clock_timestamp()
                WHERE run_id = %s
                RETURNING *
                """,
                (job_row["run_id"],),
            ).fetchone()
            if run_row is None:
                raise PersistenceError(f"Missing runs row for claimed job {job_row['run_id']!r}")
            return ClaimedJob(run=row_to_run_record(run_row), job=_row_to_job_record(job_row))

    def renew_lease(
        self,
        *,
        run_id: str,
        worker_id: str,
        expected_generation: int,
        lease_seconds: int,
    ) -> JobRecord:
        """Extend an active unexpired lease for the exact owning worker and generation."""
        if lease_seconds < 1:
            raise ValueError("lease_seconds must be >= 1")
        with self._lock, self._conn.transaction():
            row = self._conn.execute(
                """
                UPDATE jobs
                SET
                    heartbeat_at = clock_timestamp(),
                    lease_expires_at = clock_timestamp() + make_interval(secs => %(lease_seconds)s),
                    updated_at = clock_timestamp()
                WHERE run_id = %(run_id)s
                  AND status = 'RUNNING'
                  AND worker_id = %(worker_id)s
                  AND execution_generation = %(generation)s
                  AND lease_expires_at > clock_timestamp()
                  AND cancel_requested_at IS NULL
                RETURNING *
                """,
                {
                    "run_id": run_id,
                    "worker_id": worker_id,
                    "generation": expected_generation,
                    "lease_seconds": lease_seconds,
                },
            ).fetchone()
            if row is None:
                raise OwnershipLostError(
                    f"Cannot renew lease for run {run_id!r} "
                    f"(worker_id={worker_id!r}, generation={expected_generation})"
                )
            return _row_to_job_record(row)

    def verify_active_ownership(
        self,
        *,
        run_id: str,
        worker_id: str,
        expected_generation: int,
    ) -> float:
        """Confirm active unexpired ownership and return remaining lease seconds."""
        with self._lock, self._conn.transaction():
            row = self._conn.execute(
                """
                SELECT EXTRACT(
                    EPOCH FROM (lease_expires_at - clock_timestamp())
                ) AS remaining_seconds
                FROM jobs
                WHERE run_id = %(run_id)s
                  AND status = 'RUNNING'
                  AND worker_id = %(worker_id)s
                  AND execution_generation = %(generation)s
                  AND lease_expires_at > clock_timestamp()
                  AND cancel_requested_at IS NULL
                """,
                {
                    "run_id": run_id,
                    "worker_id": worker_id,
                    "generation": expected_generation,
                },
            ).fetchone()
            if row is None or float(row["remaining_seconds"]) <= 0.0:
                raise OwnershipLostError(
                    f"Active lease ownership lost for run {run_id!r} "
                    f"(worker_id={worker_id!r}, generation={expected_generation})"
                )
            return float(row["remaining_seconds"])

    def update_owned_run_progress(
        self,
        *,
        run_id: str,
        worker_id: str,
        expected_generation: int,
        usage: UsageSummary | None = None,
        base_commit: str | None = None,
    ) -> RunRecord:
        """Persist usage or base_commit on `runs` only while the owner holds an active lease."""
        with self._lock, self._conn.transaction():
            owned = self._conn.execute(
                """
                SELECT run_id
                FROM jobs
                WHERE run_id = %(run_id)s
                  AND status = 'RUNNING'
                  AND worker_id = %(worker_id)s
                  AND execution_generation = %(generation)s
                  AND lease_expires_at > clock_timestamp()
                  AND cancel_requested_at IS NULL
                FOR UPDATE
                """,
                {
                    "run_id": run_id,
                    "worker_id": worker_id,
                    "generation": expected_generation,
                },
            ).fetchone()
            if owned is None:
                raise OwnershipLostError(
                    f"Lost ownership before progress update for run {run_id!r} "
                    f"(worker_id={worker_id!r}, generation={expected_generation})"
                )
            run_row = self._conn.execute(
                """
                UPDATE runs
                SET
                    usage = COALESCE(%s, usage),
                    base_commit = COALESCE(%s, base_commit),
                    updated_at = clock_timestamp()
                WHERE run_id = %s
                RETURNING *
                """,
                (
                    Jsonb(usage.model_dump(mode="json")) if usage is not None else None,
                    base_commit,
                    run_id,
                ),
            ).fetchone()
            if run_row is None:
                raise PersistenceError(f"Run {run_id!r} not found")
            return row_to_run_record(run_row)

    def complete_job_from_owner(
        self,
        *,
        result: RunResult,
        result_ref: str,
        worker_id: str,
        expected_generation: int,
    ) -> tuple[RunRecord, JobRecord]:
        """Atomically commit a terminal result iff the caller still owns an uncancelled lease."""
        if result.outcome == Outcome.CANCELLED:
            raise JobTransitionError(
                "Owner completion cannot directly commit CANCELLED; use cancellation transitions"
            )
        if result.outcome == Outcome.FAILED:
            target_job_status = JobStatus.FAILED
            target_run_status = RunStatus.FAILED
        elif result.outcome == Outcome.BLOCKED:
            target_job_status = JobStatus.BLOCKED
            target_run_status = RunStatus.COMPLETED
        else:
            target_job_status = JobStatus.COMPLETED
            target_run_status = RunStatus.COMPLETED

        with self._lock, self._conn.transaction():
            job_row = self._conn.execute(
                """
                UPDATE jobs
                SET
                    status = %(job_status)s,
                    heartbeat_at = clock_timestamp(),
                    lease_expires_at = NULL,
                    updated_at = clock_timestamp()
                WHERE run_id = %(run_id)s
                  AND status = 'RUNNING'
                  AND worker_id = %(worker_id)s
                  AND execution_generation = %(generation)s
                  AND lease_expires_at > clock_timestamp()
                  AND cancel_requested_at IS NULL
                RETURNING *
                """,
                {
                    "job_status": target_job_status.value,
                    "run_id": result.run_id,
                    "worker_id": worker_id,
                    "generation": expected_generation,
                },
            ).fetchone()
            if job_row is None:
                raise OwnershipLostError(
                    f"Cannot commit completion for run {result.run_id!r} "
                    f"(worker_id={worker_id!r}, generation={expected_generation})"
                )

            run_row = self._conn.execute(
                """
                UPDATE runs
                SET
                    status = %s,
                    outcome = %s,
                    base_commit = COALESCE(%s, base_commit),
                    result_ref = %s,
                    usage = %s,
                    updated_at = clock_timestamp()
                WHERE run_id = %s
                RETURNING *
                """,
                (
                    target_run_status.value,
                    result.outcome.value,
                    result.base_commit,
                    result_ref,
                    Jsonb(result.usage.model_dump(mode="json")),
                    result.run_id,
                ),
            ).fetchone()
            if run_row is None:
                raise PersistenceError(f"Run {result.run_id!r} not found")
            return row_to_run_record(run_row), _row_to_job_record(job_row)

    def fail_or_block_job_from_owner(
        self,
        *,
        run_id: str,
        worker_id: str,
        expected_generation: int,
        target_status: JobStatus,
        error_reason: str,
        outcome: Outcome | None = None,
        result_ref: str | None = None,
        usage: UsageSummary | None = None,
    ) -> tuple[RunRecord, JobRecord]:
        """Atomically transition an active owned job to FAILED or BLOCKED."""
        if target_status not in (JobStatus.FAILED, JobStatus.BLOCKED):
            raise JobTransitionError(
                f"Expected FAILED or BLOCKED target, got {target_status.value}"
            )
        run_status = RunStatus.FAILED if target_status == JobStatus.FAILED else RunStatus.COMPLETED
        effective_outcome = outcome or (
            Outcome.FAILED if target_status == JobStatus.FAILED else Outcome.BLOCKED
        )
        sanitized_err = _sanitize_error(error_reason, self._secrets)

        with self._lock, self._conn.transaction():
            job_row = self._conn.execute(
                """
                UPDATE jobs
                SET
                    status = %(job_status)s,
                    lease_expires_at = NULL,
                    last_error = COALESCE(%(error_reason)s, last_error),
                    updated_at = clock_timestamp()
                WHERE run_id = %(run_id)s
                  AND status = 'RUNNING'
                  AND worker_id = %(worker_id)s
                  AND execution_generation = %(generation)s
                  AND lease_expires_at > clock_timestamp()
                  AND cancel_requested_at IS NULL
                RETURNING *
                """,
                {
                    "job_status": target_status.value,
                    "error_reason": sanitized_err,
                    "run_id": run_id,
                    "worker_id": worker_id,
                    "generation": expected_generation,
                },
            ).fetchone()
            if job_row is None:
                raise OwnershipLostError(
                    f"Cannot mark run {run_id!r} as {target_status.value} "
                    f"(worker_id={worker_id!r}, generation={expected_generation})"
                )

            run_row = self._conn.execute(
                """
                UPDATE runs
                SET
                    status = %s,
                    outcome = %s,
                    result_ref = COALESCE(%s, result_ref),
                    usage = COALESCE(%s, usage),
                    updated_at = clock_timestamp()
                WHERE run_id = %s
                RETURNING *
                """,
                (
                    run_status.value,
                    effective_outcome.value,
                    result_ref,
                    Jsonb(usage.model_dump(mode="json")) if usage is not None else None,
                    run_id,
                ),
            ).fetchone()
            if run_row is None:
                raise PersistenceError(f"Run {run_id!r} not found")
            return row_to_run_record(run_row), _row_to_job_record(job_row)

    def mark_job_recovering(
        self,
        *,
        run_id: str,
        expected_generation: int,
        expected_worker_id: str | None = None,
        error_reason: str | None = None,
        require_expired_lease: bool = False,
    ) -> tuple[RunRecord, JobRecord]:
        """Atomically move RUNNING -> RECOVERING for an exact execution generation."""
        sanitized_err = _sanitize_error(error_reason, self._secrets)
        with self._lock, self._conn.transaction():
            job_row = self._conn.execute(
                """
                UPDATE jobs
                SET
                    status = 'RECOVERING',
                    last_error = COALESCE(%(error_reason)s, last_error),
                    updated_at = clock_timestamp()
                WHERE run_id = %(run_id)s
                  AND status = 'RUNNING'
                  AND execution_generation = %(generation)s
                  AND (%(expected_worker_id)s::text IS NULL OR worker_id = %(expected_worker_id)s)
                  AND (NOT %(require_expired)s OR lease_expires_at <= clock_timestamp())
                RETURNING *
                """,
                {
                    "error_reason": sanitized_err,
                    "run_id": run_id,
                    "generation": expected_generation,
                    "expected_worker_id": expected_worker_id,
                    "require_expired": require_expired_lease,
                },
            ).fetchone()
            if job_row is None:
                raise OwnershipLostError(
                    f"Cannot move run {run_id!r} at generation {expected_generation} to RECOVERING"
                )

            run_row = self._conn.execute(
                """
                UPDATE runs
                SET status = 'INTERRUPTED', updated_at = clock_timestamp()
                WHERE run_id = %s
                RETURNING *
                """,
                (run_id,),
            ).fetchone()
            if run_row is None:
                raise PersistenceError(f"Run {run_id!r} not found")
            return row_to_run_record(run_row), _row_to_job_record(job_row)

    def requeue_recovered_job(
        self,
        *,
        run_id: str,
        expected_generation: int,
        available_at: datetime,
        error_reason: str | None = None,
    ) -> tuple[RunRecord, JobRecord]:
        """Transition an eligible uncancelled RECOVERING job back to PENDING."""
        sanitized_err = _sanitize_error(error_reason, self._secrets)
        with self._lock, self._conn.transaction():
            job_row = self._conn.execute(
                """
                UPDATE jobs
                SET
                    status = 'PENDING',
                    worker_id = NULL,
                    heartbeat_at = NULL,
                    lease_expires_at = NULL,
                    available_at = %(available_at)s,
                    last_error = COALESCE(%(error_reason)s, last_error),
                    updated_at = clock_timestamp()
                WHERE run_id = %(run_id)s
                  AND status = 'RECOVERING'
                  AND execution_generation = %(generation)s
                  AND cancel_requested_at IS NULL
                  AND execution_generation < max_attempts
                RETURNING *
                """,
                {
                    "available_at": available_at,
                    "error_reason": sanitized_err,
                    "run_id": run_id,
                    "generation": expected_generation,
                },
            ).fetchone()
            if job_row is None:
                raise JobTransitionError(
                    f"Job {run_id!r} at generation {expected_generation} "
                    "is not eligible for requeue"
                )

            run_row = self._conn.execute(
                """
                UPDATE runs
                SET status = 'QUEUED', updated_at = clock_timestamp()
                WHERE run_id = %s
                RETURNING *
                """,
                (run_id,),
            ).fetchone()
            if run_row is None:
                raise PersistenceError(f"Run {run_id!r} not found")
            return row_to_run_record(run_row), _row_to_job_record(job_row)

    def finalize_recovered_job_terminal(
        self,
        *,
        run_id: str,
        expected_generation: int,
        target_status: JobStatus,
        outcome: Outcome,
        error_reason: str | None = None,
        result_ref: str | None = None,
        usage: UsageSummary | None = None,
        base_commit: str | None = None,
    ) -> tuple[RunRecord, JobRecord]:
        """Transition a RECOVERING job after cleanup to a terminal state for exact generation."""
        if target_status not in TERMINAL_JOB_STATUSES:
            raise JobTransitionError(f"Expected terminal JobStatus, got {target_status.value}")

        if target_status == JobStatus.CANCELLED:
            run_status = RunStatus.CANCELLED
        elif target_status == JobStatus.FAILED:
            run_status = RunStatus.FAILED
        else:
            run_status = RunStatus.COMPLETED

        sanitized_err = _sanitize_error(error_reason, self._secrets)
        allow_cancelled = target_status == JobStatus.CANCELLED or result_ref is not None

        with self._lock, self._conn.transaction():
            job_row = self._conn.execute(
                """
                UPDATE jobs
                SET
                    status = %(target_status)s,
                    lease_expires_at = NULL,
                    last_error = COALESCE(%(error_reason)s, last_error),
                    updated_at = clock_timestamp()
                WHERE run_id = %(run_id)s
                  AND status = 'RECOVERING'
                  AND execution_generation = %(generation)s
                  AND (%(allow_cancelled)s OR cancel_requested_at IS NULL)
                RETURNING *
                """,
                {
                    "target_status": target_status.value,
                    "error_reason": sanitized_err,
                    "run_id": run_id,
                    "generation": expected_generation,
                    "allow_cancelled": allow_cancelled,
                },
            ).fetchone()
            if job_row is None:
                raise JobTransitionError(
                    f"Cannot finalize recovering job {run_id!r} "
                    f"(generation={expected_generation}, target={target_status.value})"
                )

            run_row = self._conn.execute(
                """
                UPDATE runs
                SET
                    status = %s,
                    outcome = %s,
                    base_commit = COALESCE(%s, base_commit),
                    result_ref = COALESCE(%s, result_ref),
                    usage = COALESCE(%s, usage),
                    updated_at = clock_timestamp()
                WHERE run_id = %s
                RETURNING *
                """,
                (
                    run_status.value,
                    outcome.value,
                    base_commit,
                    result_ref,
                    Jsonb(usage.model_dump(mode="json")) if usage is not None else None,
                    run_id,
                ),
            ).fetchone()
            if run_row is None:
                raise PersistenceError(f"Run {run_id!r} not found")
            return row_to_run_record(run_row), _row_to_job_record(job_row)

    def request_cancellation(self, run_id: str) -> tuple[RunRecord, JobRecord]:
        """Cancel a PENDING job atomically or mark a RUNNING/RECOVERING job cancel-requested."""
        with self._lock, self._conn.transaction():
            job_row = self._conn.execute(
                "SELECT * FROM jobs WHERE run_id = %s FOR UPDATE",
                (run_id,),
            ).fetchone()
            if job_row is None:
                run_row = self._conn.execute(
                    "SELECT * FROM runs WHERE run_id = %s",
                    (run_id,),
                ).fetchone()
                if run_row is None:
                    raise PersistenceError(f"Run {run_id!r} not found")
                raise RunConflictError(
                    f"Run {run_id!r} is a historical unscheduled run with no job row"
                )

            current_status = JobStatus(job_row["status"])
            if current_status == JobStatus.PENDING:
                updated_job = self._conn.execute(
                    """
                    UPDATE jobs
                    SET
                        status = 'CANCELLED',
                        cancel_requested_at = COALESCE(cancel_requested_at, clock_timestamp()),
                        worker_id = NULL,
                        heartbeat_at = NULL,
                        lease_expires_at = NULL,
                        updated_at = clock_timestamp()
                    WHERE run_id = %s
                    RETURNING *
                    """,
                    (run_id,),
                ).fetchone()
                updated_run = self._conn.execute(
                    """
                    UPDATE runs
                    SET status = 'CANCELLED', outcome = 'CANCELLED', updated_at = clock_timestamp()
                    WHERE run_id = %s
                    RETURNING *
                    """,
                    (run_id,),
                ).fetchone()
                if updated_job is None or updated_run is None:
                    raise PersistenceError(f"Failed to cancel pending run {run_id!r}")
                return row_to_run_record(updated_run), _row_to_job_record(updated_job)

            if current_status in (JobStatus.RUNNING, JobStatus.RECOVERING):
                updated_job = self._conn.execute(
                    """
                    UPDATE jobs
                    SET
                        cancel_requested_at = COALESCE(cancel_requested_at, clock_timestamp()),
                        updated_at = clock_timestamp()
                    WHERE run_id = %s
                    RETURNING *
                    """,
                    (run_id,),
                ).fetchone()
                run_row = self._conn.execute(
                    "SELECT * FROM runs WHERE run_id = %s FOR UPDATE",
                    (run_id,),
                ).fetchone()
                if updated_job is None or run_row is None:
                    raise PersistenceError(f"Failed to record cancellation for run {run_id!r}")
                return row_to_run_record(run_row), _row_to_job_record(updated_job)

            if current_status == JobStatus.CANCELLED:
                run_row = self._conn.execute(
                    "SELECT * FROM runs WHERE run_id = %s",
                    (run_id,),
                ).fetchone()
                if run_row is None:
                    raise PersistenceError(f"Run {run_id!r} not found")
                return row_to_run_record(run_row), _row_to_job_record(job_row)

            raise RunConflictError(
                f"Job {run_id!r} is already in terminal status {current_status.value} "
                "and cannot be cancelled"
            )
