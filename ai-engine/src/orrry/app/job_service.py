"""Thin scheduling service coordinating durable job submission, queries, and cancellation."""

from __future__ import annotations

import shutil
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path

from orrry.config.engine import ConfigError, EngineConfig
from orrry.config.repository_profile import load_repository_profile
from orrry.domain.job_contracts import JobRecord, JobStatus
from orrry.domain.run_contracts import RunRequest
from orrry.domain.validation import validate_safe_identifier
from orrry.storage.artifact_store import ArtifactStore
from orrry.storage.errors import PersistenceError
from orrry.storage.postgres_job_repository import PostgresJobRepository, SubmissionResult
from orrry.storage.postgres_run_repository import (
    WORKFLOW_VERSION,
    RunRecord,
    connect_postgres_dict_rows,
)


class JobService:
    """Operator-facing durable scheduling service (no process spawn or recovery bypass)."""

    def __init__(self, config: EngineConfig) -> None:
        self.config = config
        self._secrets = config.collect_secret_values()

    def _require_dsn(self) -> str:
        dsn = self.config.resolve_database_dsn()
        if not dsn:
            raise ConfigError(
                f"Database DSN environment variable {self.config.database_dsn_env_var!r} is not set"
            )
        return dsn

    def submit(self, request: RunRequest) -> SubmissionResult:
        """Validate profile and atomically enqueue (or idempotently return) a run & job."""
        dsn = self._require_dsn()
        _, profile_hash = load_repository_profile(self.config.profiles_dir, request.repository_id)
        with connect_postgres_dict_rows(dsn) as conn:
            repo = PostgresJobRepository(conn, secrets_to_redact=self._secrets)
            return repo.submit_run_and_job(
                request,
                profile_hash=profile_hash,
                max_attempts=self.config.scheduler.max_attempts,
                workflow_version=WORKFLOW_VERSION,
            )

    def get_status(self, run_id: str) -> tuple[RunRecord, JobRecord | None]:
        """Return RunRecord and optional JobRecord (supports historical Phase 1 runs)."""
        safe_run = validate_safe_identifier(run_id, "run_id")
        dsn = self._require_dsn()
        with connect_postgres_dict_rows(dsn) as conn:
            found = PostgresJobRepository(conn, secrets_to_redact=self._secrets).get_run_and_job(
                safe_run
            )
        if found is None:
            raise PersistenceError(f"Run not found: {safe_run!r}")
        return found

    def list_jobs(
        self,
        *,
        statuses: Sequence[JobStatus] | None = None,
        limit: int = 100,
    ) -> list[JobRecord]:
        """List scheduled jobs ordered by availability, creation time, and run_id."""
        dsn = self._require_dsn()
        with connect_postgres_dict_rows(dsn) as conn:
            return PostgresJobRepository(conn, secrets_to_redact=self._secrets).list_jobs(
                statuses=statuses, limit=limit
            )

    def request_cancel(self, run_id: str) -> tuple[RunRecord, JobRecord]:
        """Durably cancel a PENDING job or record cancel_requested_at on active jobs."""
        safe_run = validate_safe_identifier(run_id, "run_id")
        dsn = self._require_dsn()
        with connect_postgres_dict_rows(dsn) as conn:
            return PostgresJobRepository(
                conn, secrets_to_redact=self._secrets
            ).request_cancellation(safe_run)

    def prune_artifacts(
        self,
        *,
        older_than_days: int,
        dry_run: bool = False,
        protect_checkpoints: bool = True,
        protect_results: bool = True,
        now_epoch: float | None = None,
    ) -> list[str]:
        """Prune expired run artifacts under per-run advisory locks and DB rechecks."""
        dsn = self._require_dsn()
        store = ArtifactStore(self.config.artifacts_dir)
        with connect_postgres_dict_rows(dsn) as conn:
            repo = PostgresJobRepository(conn, secrets_to_redact=self._secrets)

            def _prune_guarded(
                run_id: str,
                cutoff_epoch: float,
                run_path: Path,
                is_dry_run: bool,
            ) -> bool:
                cutoff_utc = datetime.fromtimestamp(cutoff_epoch, tz=UTC)

                def _delete_when_unprotected() -> bool:
                    if not is_dry_run:
                        shutil.rmtree(run_path)
                    return True

                return repo.try_locked_run_prune(
                    run_id=run_id,
                    cutoff_utc=cutoff_utc,
                    protect_checkpoints=protect_checkpoints,
                    protect_results=protect_results,
                    on_unprotected=_delete_when_unprotected,
                )

            return store.prune_expired_runs(
                older_than_days=older_than_days,
                dry_run=dry_run,
                now_epoch=now_epoch,
                run_action=_prune_guarded,
            )
