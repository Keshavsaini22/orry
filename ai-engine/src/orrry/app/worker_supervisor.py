"""Singleton WorkerSupervisor: bounded workers, leases, containment, and recovery."""

from __future__ import annotations

import contextlib
import json
import logging
import multiprocessing
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import uuid
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import psycopg
from langchain_core.language_models import BaseChatModel

from orrry.app.process_control import (
    ContainmentCapabilities,
    ManagedWorkerHandle,
    PopenProcessAdapter,
    derive_worker_scope_unit,
    detect_containment_capabilities,
    list_scope_subtree_pids,
    process_group_exists,
    terminate_and_exclude_scope,
    terminate_worker_process_group,
)
from orrry.app.worker import (
    WorkerAttemptContext,
    callable_to_dotted_path,
    run_worker_attempt,
)
from orrry.config.engine import ConfigError, EngineConfig
from orrry.config.repository_profile import load_repository_profile
from orrry.domain.job_contracts import TERMINAL_JOB_STATUSES, JobRecord, JobStatus
from orrry.domain.review_contracts import ReviewVerdict
from orrry.domain.run_contracts import ArtifactRef, Outcome, RunResult, UsageSummary
from orrry.security.audit_logging import configure_logging
from orrry.storage.artifact_store import ArtifactStore
from orrry.storage.errors import (
    JobTransitionError,
    OwnershipLostError,
    PersistenceError,
    RunLockError,
)
from orrry.storage.postgres_job_repository import PostgresJobRepository
from orrry.storage.postgres_run_lock import AdvisoryRunLock
from orrry.storage.postgres_run_repository import (
    WORKFLOW_VERSION,
    PostgresRunRepository,
    RunRecord,
    connect_postgres_dict_rows,
    open_langgraph_postgres_checkpointer,
)
from orrry.workspace.docker_runner import DockerSandboxRunner
from orrry.workspace.git_snapshot import remove_tree_force


@dataclass(frozen=True)
class SupervisorTickSummary:
    """Observable snapshot returned by a single `WorkerSupervisor.step()` pass."""

    active_slots: int
    claimed_count: int
    reaped_count: int
    terminated_count: int
    renewed_count: int
    connectivity_lost: bool
    lock_lost: bool
    recovering_slots: int = 0
    unresolved_blocked_slots: int = 0
    recovered_count: int = 0


@dataclass(frozen=True)
class _RecoveryTaskResult:
    run_id: str
    execution_generation: int
    unresolved_blocked: bool = False
    reason: str | None = None


class WorkerSupervisor:
    """Single-instance supervisor coordinating workers, leases, containment, and recovery."""

    def __init__(
        self,
        config: EngineConfig,
        *,
        concurrency: int | None = None,
        runner: DockerSandboxRunner | None = None,
        git_token: str | None = None,
        allow_local_remote: bool = False,
        remote_override: str | None = None,
        supervisor_id: str | None = None,
        max_execution_seconds: float | None = None,
        prefer_systemd_scope: bool = True,
        model_factory: Callable[[EngineConfig], BaseChatModel | None] | None = None,
        attempt_executor: Callable[[WorkerAttemptContext], RunResult | None] | None = None,
        logger: logging.Logger | None = None,
    ) -> None:
        self.config = config
        self.concurrency = config.scheduler.concurrency if concurrency is None else concurrency
        if self.concurrency < 1:
            raise ValueError(f"concurrency must be >= 1, got {self.concurrency}")
        self.runner = runner or DockerSandboxRunner(
            artifacts_root=config.artifacts_dir,
            compose_trusted_roots=([config.profiles_dir] if config.profiles_dir.is_dir() else []),
        )
        self.runner.bind_compose_context(
            artifacts_root=config.artifacts_dir,
            trusted_roots=([config.profiles_dir] if config.profiles_dir.is_dir() else []),
        )
        self.git_token = git_token
        self.allow_local_remote = allow_local_remote
        self.remote_override = remote_override
        self.supervisor_id = supervisor_id or f"sup-{os.getpid()}-{uuid.uuid4().hex[:8]}"
        self.max_execution_seconds = (
            float(config.budgets.max_active_minutes * 60)
            if max_execution_seconds is None
            else float(max_execution_seconds)
        )
        if self.max_execution_seconds <= 0:
            raise ValueError("max_execution_seconds must be > 0")
        self._prefer_systemd_scope = prefer_systemd_scope
        self.model_factory = model_factory
        self.attempt_executor = attempt_executor
        self.logger = logger or configure_logging(
            level=config.log_level,
            log_format=config.log_format,
            secrets=[
                *config.collect_secret_values(),
                *([git_token] if git_token else []),
            ],
        )

        self._mp_ctx = multiprocessing.get_context("spawn")
        self._slots: dict[str, ManagedWorkerHandle] = {}
        self._ready_events: dict[str, Any] = {}
        self._temp_files: dict[str, list[Path]] = {}
        self._recovery_tasks: dict[tuple[str, int], Future[_RecoveryTaskResult]] = {}
        self._recovering_runs: set[str] = set()
        self._unresolved_blocked_runs: dict[str, int] = {}
        self._recovery_executor: ThreadPoolExecutor | None = None

        self._supervisor_lock: AdvisoryRunLock | None = None
        self._dispatch_conn: psycopg.Connection[dict[str, Any]] | None = None
        self._heartbeat_conn: psycopg.Connection[dict[str, Any]] | None = None
        self._dispatch_repo: PostgresJobRepository | None = None
        self._heartbeat_repo: PostgresJobRepository | None = None
        self._worker_seq = 0
        self._shutting_down = False
        self._connectivity_failed = False
        self._lock_lost = False
        self._started = False
        self.containment_capabilities: ContainmentCapabilities | None = None

    @property
    def active_slots(self) -> dict[str, ManagedWorkerHandle]:
        """Return a shallow snapshot of currently running worker slots."""
        return dict(self._slots)

    @property
    def occupied_capacity(self) -> int:
        """Total capacity consumed by live workers, active recoveries, and unresolved blocks."""
        occupied = set(self._slots) | self._recovering_runs | set(self._unresolved_blocked_runs)
        return len(occupied)

    @property
    def unresolved_blocked_runs(self) -> set[str]:
        """Run IDs currently held against capacity due to unresolved BLOCKED cleanup/exclusion."""
        return set(self._unresolved_blocked_runs)

    def _require_dsn(self) -> str:
        dsn = self.config.resolve_database_dsn()
        if not dsn:
            raise ConfigError(
                f"Database DSN environment variable {self.config.database_dsn_env_var!r} is not set"
            )
        return dsn

    def _secrets_list(self, dsn: str) -> list[str]:
        return [
            *self.config.collect_secret_values(),
            dsn,
            *([self.git_token] if self.git_token else []),
        ]

    def start(self) -> WorkerSupervisor:
        """Acquire singleton lock, open independent connections, and reconcile leftover state."""
        if self._started:
            return self
        dsn = self._require_dsn()
        secrets = self._secrets_list(dsn)

        lock = AdvisoryRunLock.for_supervisor(dsn)
        lock.acquire()
        try:
            dispatch_conn = connect_postgres_dict_rows(dsn)
            try:
                heartbeat_conn = connect_postgres_dict_rows(dsn)
            except Exception:
                dispatch_conn.close()
                raise
        except Exception:
            lock.release()
            raise

        self._supervisor_lock = lock
        self._dispatch_conn = dispatch_conn
        self._heartbeat_conn = heartbeat_conn
        self._dispatch_repo = PostgresJobRepository(dispatch_conn, secrets_to_redact=secrets)
        self._heartbeat_repo = PostgresJobRepository(heartbeat_conn, secrets_to_redact=secrets)
        self.containment_capabilities = detect_containment_capabilities(
            prefer_systemd_scope=self._prefer_systemd_scope
        )
        self._recovery_executor = ThreadPoolExecutor(
            max_workers=max(2, self.concurrency),
            thread_name_prefix="orrry-recovery",
        )
        self._shutting_down = False
        self._connectivity_failed = False
        self._lock_lost = False
        self._started = True

        self.logger.info(
            "supervisor_started supervisor_id=%s concurrency=%s containment=%s unattended_safe=%s",
            self.supervisor_id,
            self.concurrency,
            self.containment_capabilities.containment_mode,
            self.containment_capabilities.unattended_recovery_safe,
        )
        self._reconcile_on_startup()
        return self

    def __enter__(self) -> WorkerSupervisor:
        return self.start()

    def __exit__(self, *args: object) -> None:
        self.shutdown()

    def _require_started(
        self,
    ) -> tuple[AdvisoryRunLock, PostgresJobRepository, PostgresJobRepository]:
        if (
            not self._started
            or self._supervisor_lock is None
            or self._dispatch_repo is None
            or self._heartbeat_repo is None
        ):
            raise RuntimeError("WorkerSupervisor must be started before stepping or running")
        return self._supervisor_lock, self._dispatch_repo, self._heartbeat_repo

    def _sync_handle_containment(self, handle: ManagedWorkerHandle) -> None:
        if handle.containment_established:
            return
        evt = self._ready_events.get(handle.run_id)
        if evt is not None and evt.is_set() and handle.process.pid:
            handle.pgid = handle.process.pid
            handle.containment_established = True
            return
        for path in self._temp_files.get(handle.run_id, []):
            if path.name.endswith(".ready") and path.is_file() and handle.process.pid:
                handle.pgid = handle.process.pid
                handle.containment_established = True
                return

    def _cleanup_attempt_runtime(
        self, run_id: str, execution_generation: int
    ) -> tuple[bool, str | None]:
        docker_clean = True
        docker_err: str | None = None
        try:
            self.runner.cleanup_orphans(run_id, generation=execution_generation)
            self.runner.verify_no_orphans(run_id, generation=execution_generation)
        except Exception as exc:
            docker_clean = False
            docker_err = f"Docker cleanup/verification failed: {exc}"
            self.logger.error(
                "supervisor_docker_cleanup_incomplete run_id=%s generation=%s error=%s",
                run_id,
                execution_generation,
                exc,
            )

        attempt_dir = (
            self.config.workspaces_dir.resolve() / run_id / f"attempt-{execution_generation}"
        )
        try:
            remove_tree_force(attempt_dir)
        except Exception as exc:
            self.logger.warning(
                "supervisor_workspace_cleanup_warning run_id=%s generation=%s error=%s",
                run_id,
                execution_generation,
                exc,
            )
        return docker_clean, docker_err

    def _cleanup_launch_temp_files(self, run_id: str) -> None:
        for path in self._temp_files.pop(run_id, []):
            with contextlib.suppress(OSError):
                path.unlink(missing_ok=True)

    def _release_active_slot(self, run_id: str) -> None:
        self._slots.pop(run_id, None)
        self._ready_events.pop(run_id, None)
        self._cleanup_launch_temp_files(run_id)

    def _has_unresolved_runtime_resources(self, job: JobRecord) -> bool:
        """Inspect whether Docker, scope, exclusion uncertainty, or workspace resources linger."""
        run_id = job.run_id
        execution_generation = job.execution_generation
        if execution_generation < 1:
            return False
        scope_unit = derive_worker_scope_unit(run_id, execution_generation)
        if list_scope_subtree_pids(scope_unit):
            return True
        attempt_dir = (
            self.config.workspaces_dir.resolve() / run_id / f"attempt-{execution_generation}"
        )
        if attempt_dir.exists():
            return True
        try:
            self.runner.verify_no_orphans(run_id, generation=execution_generation)
        except Exception:
            return True

        err = job.last_error or ""
        exclusion_uncertain = (
            "process_group_only" in err
            or "exclude systemd scope" in err
            or "Per-run advisory lock" in err
        )
        return bool(
            exclusion_uncertain
            and (
                not self.containment_capabilities
                or self.containment_capabilities.containment_mode != "systemd_user_scope"
            )
        )

    def _reconcile_on_startup(self) -> None:
        """Reconcile leftover blocked resources and active/recovering jobs before dispatch."""
        if self._dispatch_repo is None:
            return
        try:
            blocked_jobs = self._dispatch_repo.list_jobs(statuses=[JobStatus.BLOCKED], limit=500)
        except (psycopg.Error, OSError) as exc:
            self.logger.error("supervisor_startup_blocked_scan_error error=%s", exc)
            return

        for blocked in blocked_jobs:
            if self._has_unresolved_runtime_resources(blocked):
                self._unresolved_blocked_runs[blocked.run_id] = blocked.execution_generation

        try:
            candidates = self._dispatch_repo.list_recovery_candidates()
        except (psycopg.Error, OSError) as exc:
            self.logger.error("supervisor_startup_recovery_scan_error error=%s", exc)
            return

        for job in candidates:
            if job.run_id in self._slots:
                continue
            reason = (
                job.last_error
                or "Orphaned active/recovering execution reconciled during supervisor startup"
            )
            self._schedule_recovery(
                run_id=job.run_id,
                execution_generation=job.execution_generation,
                worker_id=job.worker_id,
                reason=reason,
                local_handle=None,
                is_unattended=True,
                launch_settle_seconds=1.5 if job.status == JobStatus.RUNNING else 0.5,
            )

    def _check_cumulative_budget_exhausted(self, usage: UsageSummary) -> str | None:
        limits = self.config.budgets
        if usage.active_seconds >= float(limits.max_active_minutes * 60):
            return (
                f"Cumulative active execution budget exhausted "
                f"({usage.active_seconds:.1f}s >= {limits.max_active_minutes * 60}s)"
            )
        if usage.tool_calls >= limits.max_tool_calls:
            return (
                "Cumulative tool-call budget exhausted "
                f"({usage.tool_calls}/{limits.max_tool_calls})"
            )
        if (
            usage.cost_estimation_status == "estimated"
            and usage.estimated_cost_usd >= limits.max_estimated_cost_usd
        ):
            return (
                f"Cumulative estimated cost budget exhausted "
                f"(${usage.estimated_cost_usd:.4f} >= ${limits.max_estimated_cost_usd:.2f})"
            )
        if usage.hypotheses_evaluated > limits.max_hypotheses:
            return (
                f"Cumulative hypothesis budget exhausted "
                f"({usage.hypotheses_evaluated}/{limits.max_hypotheses})"
            )
        return None

    def _validate_compatibility_and_checkpoints(
        self,
        *,
        dsn: str,
        run_rec: RunRecord,
        job: JobRecord,
        artifacts: ArtifactStore,
    ) -> tuple[bool, str | None]:
        if run_rec.workflow_version != WORKFLOW_VERSION:
            return (
                False,
                f"Incompatible workflow_version {run_rec.workflow_version!r} "
                f"(expected {WORKFLOW_VERSION!r})",
            )
        if run_rec.request.canonical_hash() != run_rec.request_hash:
            return False, f"Stored request hash mismatch for run {run_rec.run_id!r}"

        try:
            _, current_prof_hash = load_repository_profile(
                self.config.profiles_dir, run_rec.request.repository_id
            )
        except ConfigError as exc:
            return False, f"Repository profile unavailable or invalid: {exc}"

        if current_prof_hash != run_rec.profile_hash:
            return (
                False,
                f"Repository profile changed since run {run_rec.run_id!r} started; "
                "refusing incompatible recovery",
            )

        with open_langgraph_postgres_checkpointer(dsn) as saver:
            ckpt = saver.get_tuple({"configurable": {"thread_id": run_rec.run_id}})
            if ckpt is not None and isinstance(ckpt.checkpoint, dict):
                vals = ckpt.checkpoint.get("channel_values") or {}
                if isinstance(vals, dict):
                    raw_frozen = vals.get("frozen_repro_artifact")
                    if isinstance(raw_frozen, dict):
                        try:
                            frozen_ref = ArtifactRef.model_validate(raw_frozen)
                            if not artifacts.verify_artifact(run_rec.run_id, frozen_ref):
                                return (
                                    False,
                                    "Checkpoint frozen reproduction artifact failed SHA-256 check",
                                )
                        except Exception as exc:
                            return False, f"Corrupt checkpoint frozen reproduction ref: {exc}"

                    patch_ref_str = vals.get("patch_ref")
                    if isinstance(patch_ref_str, str) and patch_ref_str:
                        try:
                            _ = artifacts.read_bytes(run_rec.run_id, patch_ref_str)
                        except Exception as exc:
                            return False, f"Checkpoint patch artifact unreadable: {exc}"

        return True, None

    def _validate_uncommitted_result_artifact(
        self,
        *,
        run_rec: RunRecord,
        job: JobRecord,
        artifacts: ArtifactStore,
    ) -> tuple[RunResult | None, str | None]:
        rel_path = f"attempts/{job.execution_generation}/result.json"
        try:
            target = artifacts.resolve_artifact_path(run_rec.run_id, rel_path)
        except Exception as exc:
            return None, f"Unsafe attempt result path {rel_path!r}: {exc}"
        if not target.is_file():
            return None, None

        try:
            candidate = RunResult.model_validate(json.loads(target.read_text(encoding="utf-8")))
        except Exception:
            return None, None

        if candidate.run_id != run_rec.run_id:
            return None, None
        if candidate.repository_id != run_rec.request.repository_id:
            return None, None
        if (
            run_rec.base_commit
            and candidate.base_commit
            and candidate.base_commit != run_rec.base_commit
        ):
            return None, None
        if candidate.outcome == Outcome.CANCELLED:
            return None, None

        # Verify all referenced artifact SHA-256 checksums before adopting uncommitted output.
        for ref in candidate.artifacts:
            try:
                if not artifacts.verify_artifact(run_rec.run_id, ref):
                    return (
                        None,
                        f"Uncommitted result artifact {ref.relative_path!r} failed checksum",
                    )
            except Exception:
                return None, None

        if candidate.outcome == Outcome.VERIFIED_CANDIDATE and (
            candidate.review is None
            or candidate.review.verdict != ReviewVerdict.APPROVED
            or not candidate.candidate_hash
            or candidate.review.candidate_hash != candidate.candidate_hash
        ):
            return None, None

        return candidate, rel_path

    def _block_recovering_job_best_effort(
        self,
        repo: PostgresJobRepository,
        *,
        run_id: str,
        expected_generation: int,
        reason: str,
    ) -> None:
        with contextlib.suppress(
            JobTransitionError, OwnershipLostError, PersistenceError, psycopg.Error
        ):
            repo.finalize_recovered_job_terminal(
                run_id=run_id,
                expected_generation=expected_generation,
                target_status=JobStatus.BLOCKED,
                outcome=Outcome.BLOCKED,
                error_reason=reason,
            )

    def _recover_attempt_worker(
        self,
        *,
        run_id: str,
        execution_generation: int,
        worker_id: str | None,
        reason: str,
        local_handle: ManagedWorkerHandle | None,
        is_unattended: bool,
        launch_settle_seconds: float,
    ) -> _RecoveryTaskResult:
        dsn = self._require_dsn()
        secrets = self._secrets_list(dsn)
        artifacts = ArtifactStore(self.config.artifacts_dir)
        scope_unit = (
            local_handle.scope_unit
            if local_handle is not None and local_handle.scope_unit is not None
            else (
                derive_worker_scope_unit(run_id, execution_generation)
                if self.containment_capabilities
                and self.containment_capabilities.containment_mode == "systemd_user_scope"
                else None
            )
        )

        with connect_postgres_dict_rows(dsn) as conn:
            repo = PostgresJobRepository(conn, secrets_to_redact=secrets)
            run_repo = PostgresRunRepository(conn)

            job = repo.get_job(run_id)
            if job is None or job.execution_generation != execution_generation:
                return _RecoveryTaskResult(run_id=run_id, execution_generation=execution_generation)
            if job.status in TERMINAL_JOB_STATUSES or job.status == JobStatus.PENDING:
                docker_clean, docker_err = self._cleanup_attempt_runtime(
                    run_id, execution_generation
                )
                if job.status == JobStatus.BLOCKED and not docker_clean:
                    return _RecoveryTaskResult(
                        run_id=run_id,
                        execution_generation=execution_generation,
                        unresolved_blocked=True,
                        reason=docker_err,
                    )
                return _RecoveryTaskResult(run_id=run_id, execution_generation=execution_generation)

            # Step 1: Atomically move RUNNING -> RECOVERING (runs.status = INTERRUPTED).
            if job.status == JobStatus.RUNNING:
                try:
                    _, job = repo.mark_job_recovering(
                        run_id=run_id,
                        expected_generation=execution_generation,
                        expected_worker_id=worker_id,
                        error_reason=reason,
                        require_expired_lease=False,
                    )
                except (OwnershipLostError, PersistenceError):
                    return _RecoveryTaskResult(
                        run_id=run_id, execution_generation=execution_generation
                    )

            # Step 2: Stop old execution and conclusively verify process exclusion.
            excluded = False
            excl_err: str | None = None
            if local_handle is not None:
                self._sync_handle_containment(local_handle)
                bounded_grace = min(
                    float(self.config.scheduler.termination_grace_seconds),
                    local_handle.remaining_safe_lease_seconds(),
                )
                if local_handle.scope_unit is not None:
                    excluded, excl_err = terminate_and_exclude_scope(
                        local_handle.scope_unit,
                        grace_seconds=bounded_grace,
                        process=local_handle.process,
                        pgid=local_handle.pgid,
                    )
                else:
                    terminate_worker_process_group(
                        local_handle.process,
                        local_handle.pgid,
                        grace_seconds=bounded_grace,
                    )
                    excluded = not local_handle.process.is_alive() and (
                        local_handle.pgid is None or not process_group_exists(local_handle.pgid)
                    )
                    if not excluded:
                        excl_err = "Failed to verify process-group exit for managed worker handle"
            else:
                if scope_unit is not None:
                    excluded, excl_err = terminate_and_exclude_scope(
                        scope_unit,
                        grace_seconds=float(self.config.scheduler.termination_grace_seconds),
                        launch_settle_seconds=launch_settle_seconds,
                    )
                elif not self.config.scheduler.require_verified_containment_for_recovery:
                    excluded = True
                else:
                    excluded = False
                    excl_err = (
                        "Cannot prove old worker process exclusion in process_group_only mode "
                        "without verified systemd cgroup scope containment"
                    )

            if not excluded:
                self._block_recovering_job_best_effort(
                    repo,
                    run_id=run_id,
                    expected_generation=execution_generation,
                    reason=excl_err or "Process exclusion verification failed",
                )
                return _RecoveryTaskResult(
                    run_id=run_id,
                    execution_generation=execution_generation,
                    unresolved_blocked=True,
                    reason=excl_err,
                )

            # Confirm per-run DB session advisory lock is also released (stale child disconnect).
            run_lock = AdvisoryRunLock.for_run(dsn, run_id)
            lock_acquired = False
            lock_deadline = time.monotonic() + 2.0
            while time.monotonic() < lock_deadline:
                try:
                    run_lock.acquire()
                    lock_acquired = True
                    break
                except RunLockError:
                    time.sleep(0.05)

            if not lock_acquired:
                lock_err = f"Per-run advisory lock remains held after excluding {run_id!r}"
                self._block_recovering_job_best_effort(
                    repo,
                    run_id=run_id,
                    expected_generation=execution_generation,
                    reason=lock_err,
                )
                return _RecoveryTaskResult(
                    run_id=run_id,
                    execution_generation=execution_generation,
                    unresolved_blocked=True,
                    reason=lock_err,
                )

            try:
                # Step 3: Attempt-scoped Docker & workspace cleanup.
                docker_clean, docker_err = self._cleanup_attempt_runtime(
                    run_id, execution_generation
                )
                if not docker_clean:
                    self._block_recovering_job_best_effort(
                        repo,
                        run_id=run_id,
                        expected_generation=execution_generation,
                        reason=docker_err or "Docker resource cleanup verification failed",
                    )
                    return _RecoveryTaskResult(
                        run_id=run_id,
                        execution_generation=execution_generation,
                        unresolved_blocked=True,
                        reason=docker_err,
                    )

                # Refresh job & run state inside lock after cleanup (cancellation may have arrived).
                job = repo.get_job(run_id)
                run_rec = run_repo.get_run(run_id)
                if (
                    job is None
                    or run_rec is None
                    or job.execution_generation != execution_generation
                ):
                    return _RecoveryTaskResult(
                        run_id=run_id, execution_generation=execution_generation
                    )
                if job.status != JobStatus.RECOVERING:
                    return _RecoveryTaskResult(
                        run_id=run_id, execution_generation=execution_generation
                    )

                # Step 4a: Cancellation requested before commit beats uncommitted artifacts.
                if job.cancel_requested_at is not None:
                    repo.finalize_recovered_job_terminal(
                        run_id=run_id,
                        expected_generation=execution_generation,
                        target_status=JobStatus.CANCELLED,
                        outcome=Outcome.CANCELLED,
                        error_reason="Cancelled after safe attempt cleanup",
                    )
                    return _RecoveryTaskResult(
                        run_id=run_id, execution_generation=execution_generation
                    )

                # Step 4b: Validate profile/request/workflow/checkpoint compatibility.
                compat_ok, compat_err = self._validate_compatibility_and_checkpoints(
                    dsn=dsn,
                    run_rec=run_rec,
                    job=job,
                    artifacts=artifacts,
                )
                if not compat_ok:
                    self._block_recovering_job_best_effort(
                        repo,
                        run_id=run_id,
                        expected_generation=execution_generation,
                        reason=compat_err or "Incompatible recovery state",
                    )
                    return _RecoveryTaskResult(
                        run_id=run_id,
                        execution_generation=execution_generation,
                        unresolved_blocked=False,
                        reason=compat_err,
                    )

                # Step 4c: Reconcile validated uncommitted result artifact if present.
                uncommitted_result, adopted_ref = self._validate_uncommitted_result_artifact(
                    run_rec=run_rec,
                    job=job,
                    artifacts=artifacts,
                )
                if adopted_ref is not None and uncommitted_result is None:
                    self._block_recovering_job_best_effort(
                        repo,
                        run_id=run_id,
                        expected_generation=execution_generation,
                        reason=f"Corrupt or mismatched artifact referenced by {adopted_ref!r}",
                    )
                    return _RecoveryTaskResult(
                        run_id=run_id,
                        execution_generation=execution_generation,
                        reason="Artifact integrity check failed during recovery",
                    )
                if uncommitted_result is not None and adopted_ref is not None:
                    target_job_status = (
                        JobStatus.FAILED
                        if uncommitted_result.outcome == Outcome.FAILED
                        else (
                            JobStatus.BLOCKED
                            if uncommitted_result.outcome == Outcome.BLOCKED
                            else JobStatus.COMPLETED
                        )
                    )
                    merged_usage = uncommitted_result.usage
                    if run_rec.usage.model_calls > merged_usage.model_calls:
                        merged_usage = run_rec.usage
                    repo.finalize_recovered_job_terminal(
                        run_id=run_id,
                        expected_generation=execution_generation,
                        target_status=target_job_status,
                        outcome=uncommitted_result.outcome,
                        error_reason=None,
                        result_ref=adopted_ref,
                        usage=merged_usage,
                        base_commit=uncommitted_result.base_commit,
                    )
                    return _RecoveryTaskResult(
                        run_id=run_id, execution_generation=execution_generation
                    )

                # Step 5: Check cumulative budgets & max_attempts; otherwise requeue with backoff.
                budget_err = self._check_cumulative_budget_exhausted(run_rec.usage)
                if budget_err is not None:
                    repo.finalize_recovered_job_terminal(
                        run_id=run_id,
                        expected_generation=execution_generation,
                        target_status=JobStatus.FAILED,
                        outcome=Outcome.FAILED,
                        error_reason=budget_err,
                    )
                    return _RecoveryTaskResult(
                        run_id=run_id, execution_generation=execution_generation
                    )

                if job.execution_generation >= job.max_attempts:
                    exhausted_msg = (
                        "Retry attempts exhausted "
                        f"({job.execution_generation}/{job.max_attempts}): {reason}"
                    )
                    repo.finalize_recovered_job_terminal(
                        run_id=run_id,
                        expected_generation=execution_generation,
                        target_status=JobStatus.FAILED,
                        outcome=Outcome.FAILED,
                        error_reason=exhausted_msg,
                    )
                    return _RecoveryTaskResult(
                        run_id=run_id, execution_generation=execution_generation
                    )

                backoff_seconds = min(
                    float(self.config.scheduler.retry_cap_seconds),
                    float(self.config.scheduler.retry_initial_seconds)
                    * (2 ** max(0, job.execution_generation - 1)),
                )
                available_at = datetime.now(UTC) + timedelta(seconds=backoff_seconds)
                repo.requeue_recovered_job(
                    run_id=run_id,
                    expected_generation=execution_generation,
                    available_at=available_at,
                    error_reason=reason,
                )
                return _RecoveryTaskResult(run_id=run_id, execution_generation=execution_generation)
            finally:
                with contextlib.suppress(Exception):
                    run_lock.release()

    def _schedule_recovery(
        self,
        *,
        run_id: str,
        execution_generation: int,
        worker_id: str | None,
        reason: str,
        local_handle: ManagedWorkerHandle | None,
        is_unattended: bool,
        launch_settle_seconds: float = 0.0,
    ) -> bool:
        key = (run_id, execution_generation)
        if key in self._recovery_tasks or self._recovery_executor is None:
            return False

        self._recovering_runs.add(run_id)
        if local_handle is not None:
            local_handle.termination_requested_at = time.monotonic()
            local_handle.termination_reason = reason
            self._release_active_slot(run_id)

        future = self._recovery_executor.submit(
            self._recover_attempt_worker,
            run_id=run_id,
            execution_generation=execution_generation,
            worker_id=worker_id,
            reason=reason,
            local_handle=local_handle,
            is_unattended=is_unattended,
            launch_settle_seconds=launch_settle_seconds,
        )
        self._recovery_tasks[key] = future
        return True

    def _poll_recovery_tasks(self) -> int:
        completed = 0
        for key, future in list(self._recovery_tasks.items()):
            if not future.done():
                continue
            self._recovery_tasks.pop(key, None)
            run_id, generation = key
            try:
                res = future.result()
                if res.unresolved_blocked:
                    self._unresolved_blocked_runs[run_id] = generation
                completed += 1
            except Exception as exc:
                self.logger.error(
                    "supervisor_recovery_task_failed run_id=%s generation=%s error=%s",
                    run_id,
                    generation,
                    exc,
                )
                self._unresolved_blocked_runs[run_id] = generation
            finally:
                if not any(k[0] == run_id for k in self._recovery_tasks):
                    self._recovering_runs.discard(run_id)
        return completed

    def _refresh_unresolved_blocked_runs(self) -> None:
        if not self._unresolved_blocked_runs or self._dispatch_repo is None:
            return
        for run_id in list(self._unresolved_blocked_runs):
            job = self._dispatch_repo.get_job(run_id)
            if job is None or job.status != JobStatus.BLOCKED:
                self._unresolved_blocked_runs.pop(run_id, None)
                continue
            if not self._has_unresolved_runtime_resources(job):
                self._unresolved_blocked_runs.pop(run_id, None)

    def _terminate_all_fail_closed(self, *, reason: str) -> int:
        handles = list(self._slots.values())
        if not handles:
            return 0

        supervisor_pgid = os.getpgid(0)
        grace_windows: list[float] = []
        for handle in handles:
            self._sync_handle_containment(handle)
            remaining_safe = handle.remaining_safe_lease_seconds()
            grace_windows.append(
                min(float(self.config.scheduler.termination_grace_seconds), remaining_safe)
            )
            handle.termination_requested_at = time.monotonic()
            handle.termination_reason = reason
            if handle.pgid is not None and handle.pgid > 1 and handle.pgid != supervisor_pgid:
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(handle.pgid, signal.SIGTERM)
            elif handle.process.is_alive():
                handle.process.terminate()

        tightest_grace = max(0.0, min(grace_windows))
        deadline = time.monotonic() + tightest_grace
        while time.monotonic() < deadline:
            if all(not h.process.is_alive() for h in handles):
                break
            time.sleep(min(0.05, max(0.0, deadline - time.monotonic())))

        terminated = 0
        for handle in handles:
            terminate_worker_process_group(
                handle.process,
                handle.pgid,
                grace_seconds=0.0,
                scope_unit=handle.scope_unit,
            )
            if not handle.process.is_alive():
                docker_clean, _ = self._cleanup_attempt_runtime(
                    handle.run_id, handle.execution_generation
                )
                self._release_active_slot(handle.run_id)
                if not docker_clean:
                    self._unresolved_blocked_runs[handle.run_id] = handle.execution_generation
                terminated += 1
        return terminated

    def _reap_finished_slots(self) -> int:
        reaped = 0
        for handle in list(self._slots.values()):
            self._sync_handle_containment(handle)
            if handle.process.is_alive():
                continue

            handle.process.join(timeout=0.5)
            job = self._dispatch_repo.get_job(handle.run_id) if self._dispatch_repo else None
            if (
                job is not None
                and job.execution_generation == handle.execution_generation
                and job.status in (JobStatus.RUNNING, JobStatus.RECOVERING)
            ):
                reason = (
                    handle.termination_reason
                    or f"Worker exited unexpectedly (code={handle.process.exitcode})"
                )
                self._schedule_recovery(
                    run_id=handle.run_id,
                    execution_generation=handle.execution_generation,
                    worker_id=handle.worker_id,
                    reason=reason,
                    local_handle=handle,
                    is_unattended=False,
                )
                reaped += 1
                continue

            if handle.scope_unit is not None:
                excluded, excl_err = terminate_and_exclude_scope(
                    handle.scope_unit,
                    grace_seconds=0.0,
                    process=handle.process,
                    pgid=handle.pgid,
                )
                if not excluded:
                    self.logger.error(
                        "supervisor_post_exit_scope_unclean run_id=%s err=%s",
                        handle.run_id,
                        excl_err,
                    )
                    self._unresolved_blocked_runs[handle.run_id] = handle.execution_generation
                    self._release_active_slot(handle.run_id)
                    reaped += 1
                    continue
            elif handle.pgid is not None and process_group_exists(handle.pgid):
                terminate_worker_process_group(handle.process, handle.pgid, grace_seconds=0.0)

            docker_clean, _ = self._cleanup_attempt_runtime(
                handle.run_id, handle.execution_generation
            )
            if not docker_clean:
                continue

            handle.cleanup_completed = True
            self._release_active_slot(handle.run_id)
            reaped += 1
        return reaped

    def _check_database_connectivity(self) -> bool:
        if self._heartbeat_conn is None or self._dispatch_conn is None:
            return False
        try:
            with self._heartbeat_conn.transaction():
                self._heartbeat_conn.execute("SELECT 1").fetchone()
            with self._dispatch_conn.transaction():
                self._dispatch_conn.execute("SELECT 1").fetchone()
            return True
        except (psycopg.Error, OSError):
            return False

    def _monitor_and_renew_active_slots(
        self,
        heartbeat_repo: PostgresJobRepository,
    ) -> tuple[int, int, bool]:
        renewed = 0
        terminated = 0
        for handle in list(self._slots.values()):
            self._sync_handle_containment(handle)
            now = time.monotonic()

            if handle.elapsed_seconds(now) >= handle.max_execution_seconds:
                self._schedule_recovery(
                    run_id=handle.run_id,
                    execution_generation=handle.execution_generation,
                    worker_id=handle.worker_id,
                    reason=(
                        f"Worker execution exceeded limit ({handle.max_execution_seconds:.1f}s)"
                    ),
                    local_handle=handle,
                    is_unattended=False,
                )
                terminated += 1
                continue

            if handle.remaining_safe_lease_seconds(now) <= 0.0:
                self._schedule_recovery(
                    run_id=handle.run_id,
                    execution_generation=handle.execution_generation,
                    worker_id=handle.worker_id,
                    reason="Conservative worker lease window elapsed without confirmed renewal",
                    local_handle=handle,
                    is_unattended=False,
                )
                terminated += 1
                continue

            try:
                job = heartbeat_repo.get_job(handle.run_id)
            except (psycopg.Error, OSError) as exc:
                self.logger.error("supervisor_heartbeat_db_error error=%s", exc)
                return renewed, terminated, True

            if (
                job is None
                or job.execution_generation != handle.execution_generation
                or job.worker_id != handle.worker_id
            ):
                terminate_worker_process_group(
                    handle.process,
                    handle.pgid,
                    grace_seconds=min(
                        float(self.config.scheduler.termination_grace_seconds),
                        handle.remaining_safe_lease_seconds(now),
                    ),
                    scope_unit=handle.scope_unit,
                )
                docker_clean, _ = self._cleanup_attempt_runtime(
                    handle.run_id, handle.execution_generation
                )
                self._release_active_slot(handle.run_id)
                if not docker_clean:
                    self._unresolved_blocked_runs[handle.run_id] = handle.execution_generation
                terminated += 1
                continue

            if job.status in TERMINAL_JOB_STATUSES:
                # Hold slot until worker process exits and Docker/workspace cleanup finishes.
                continue

            if job.status == JobStatus.RECOVERING or job.cancel_requested_at is not None:
                reason = (
                    "Job cancellation requested"
                    if job.cancel_requested_at is not None
                    else "Job moved to RECOVERING"
                )
                self._schedule_recovery(
                    run_id=handle.run_id,
                    execution_generation=handle.execution_generation,
                    worker_id=handle.worker_id,
                    reason=reason,
                    local_handle=handle,
                    is_unattended=False,
                )
                terminated += 1
                continue

            since_confirm = now - handle.last_confirmed_lease_monotonic
            half_lease = float(self.config.scheduler.lease_seconds) / 2.0
            if (
                since_confirm >= float(self.config.scheduler.heartbeat_interval_seconds)
                or handle.remaining_safe_lease_seconds(now) <= half_lease
            ):
                before_call = time.monotonic()
                try:
                    heartbeat_repo.renew_lease(
                        run_id=handle.run_id,
                        worker_id=handle.worker_id,
                        expected_generation=handle.execution_generation,
                        lease_seconds=self.config.scheduler.lease_seconds,
                    )
                except OwnershipLostError as exc:
                    self._schedule_recovery(
                        run_id=handle.run_id,
                        execution_generation=handle.execution_generation,
                        worker_id=handle.worker_id,
                        reason=f"Lease renewal rejected: {exc}",
                        local_handle=handle,
                        is_unattended=False,
                    )
                    terminated += 1
                    continue
                except (psycopg.Error, OSError) as exc:
                    self.logger.error("supervisor_renew_lease_db_error error=%s", exc)
                    return renewed, terminated, True

                handle.last_confirmed_lease_monotonic = before_call
                handle.confirmed_lease_seconds = self.config.scheduler.lease_seconds
                renewed += 1

        return renewed, terminated, False

    def _scan_orphaned_recoverable_jobs(self, dispatch_repo: PostgresJobRepository) -> bool:
        """Schedule recovery for any RUNNING (expired/cancelled) or RECOVERING jobs not in slots."""
        try:
            candidates = dispatch_repo.list_recovery_candidates()
        except (psycopg.Error, OSError) as exc:
            self.logger.error("supervisor_recovery_scan_db_error error=%s", exc)
            return True

        now_utc = datetime.now(UTC)
        for job in candidates:
            if job.run_id in self._slots:
                continue
            if (job.run_id, job.execution_generation) in self._recovery_tasks:
                continue
            if job.status == JobStatus.RECOVERING:
                self._schedule_recovery(
                    run_id=job.run_id,
                    execution_generation=job.execution_generation,
                    worker_id=job.worker_id,
                    reason=job.last_error or "Recovering interrupted job",
                    local_handle=None,
                    is_unattended=True,
                )
            elif job.status == JobStatus.RUNNING and (
                job.cancel_requested_at is not None
                or (job.lease_expires_at is not None and job.lease_expires_at <= now_utc)
            ):
                reason = (
                    "Job cancellation requested"
                    if job.cancel_requested_at is not None
                    else "Orphaned worker lease expired"
                )
                self._schedule_recovery(
                    run_id=job.run_id,
                    execution_generation=job.execution_generation,
                    worker_id=job.worker_id,
                    reason=reason,
                    local_handle=None,
                    is_unattended=True,
                    launch_settle_seconds=1.0,
                )
        return False

    def _spawn_worker_for_claim(
        self,
        *,
        run_id: str,
        worker_id: str,
        execution_generation: int,
        before_claim_monotonic: float,
    ) -> ManagedWorkerHandle:
        dsn = self._require_dsn()
        use_systemd = bool(
            self.containment_capabilities
            and self.containment_capabilities.containment_mode == "systemd_user_scope"
        )
        scope_unit = derive_worker_scope_unit(run_id, execution_generation) if use_systemd else None

        if scope_unit is not None:
            systemd_run = shutil.which("systemd-run")
            if not systemd_run:
                raise RuntimeError("systemd-run unavailable despite systemd_user_scope mode")

            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                prefix=f"orrry-cfg-{run_id}-",
                suffix=".json",
                delete=False,
            ) as cfg_tmp:
                cfg_tmp.write(self.config.model_dump_json())
                cfg_path = Path(cfg_tmp.name)
            os.chmod(cfg_path, 0o600)
            ready_path = cfg_path.with_suffix(".ready")
            self._temp_files[run_id] = [cfg_path, ready_path]

            cmd = [
                systemd_run,
                "--user",
                "--scope",
                "--quiet",
                "--unit",
                scope_unit,
                sys.executable,
                "-m",
                "orrry.app.worker_main",
                "--config-file",
                str(cfg_path),
                "--run-id",
                run_id,
                "--worker-id",
                worker_id,
                "--generation",
                str(execution_generation),
                "--scope-unit",
                scope_unit,
                "--ready-file",
                str(ready_path),
            ]
            if self.allow_local_remote:
                cmd.append("--allow-local-remote")
            if self.remote_override:
                cmd.extend(["--remote-override", self.remote_override])
            if self.model_factory is not None:
                cmd.extend(["--model-factory-path", callable_to_dotted_path(self.model_factory)])
            if self.attempt_executor is not None:
                cmd.extend(
                    ["--attempt-executor-path", callable_to_dotted_path(self.attempt_executor)]
                )

            child_env = dict(os.environ)
            child_env[self.config.database_dsn_env_var] = dsn
            if self.git_token:
                child_env["ORRRY_WORKER_GIT_TOKEN"] = self.git_token
            py_entries = [str(Path.cwd()), *[p for p in sys.path if p]]
            if child_env.get("PYTHONPATH"):
                py_entries.append(child_env["PYTHONPATH"])
            child_env["PYTHONPATH"] = os.pathsep.join(dict.fromkeys(py_entries))

            popen = subprocess.Popen(cmd, env=child_env)
            adapter = PopenProcessAdapter(popen)

            containment_ok = False
            wait_deadline = time.monotonic() + 3.0
            while time.monotonic() < wait_deadline:
                if ready_path.is_file() and adapter.pid:
                    containment_ok = True
                    break
                if not adapter.is_alive():
                    break
                time.sleep(0.03)

            handle = ManagedWorkerHandle(
                run_id=run_id,
                execution_generation=execution_generation,
                worker_id=worker_id,
                process=adapter,
                pgid=adapter.pid if containment_ok else None,
                started_monotonic=time.monotonic(),
                last_confirmed_lease_monotonic=before_claim_monotonic,
                confirmed_lease_seconds=self.config.scheduler.lease_seconds,
                max_execution_seconds=self.max_execution_seconds,
                scope_unit=scope_unit,
                containment_established=containment_ok,
            )
            self._slots[run_id] = handle
            return handle

        ready_event = self._mp_ctx.Event()
        process = self._mp_ctx.Process(
            target=run_worker_attempt,
            kwargs={
                "config_json": self.config.model_dump_json(),
                "dsn": dsn,
                "run_id": run_id,
                "worker_id": worker_id,
                "execution_generation": execution_generation,
                "allow_local_remote": self.allow_local_remote,
                "remote_override": self.remote_override,
                "git_token": self.git_token,
                "containment_ready_event": ready_event,
                "model_factory": self.model_factory,
                "attempt_executor": self.attempt_executor,
            },
            name=f"orrry-worker-{run_id}-g{execution_generation}",
            daemon=False,
        )
        process.start()

        containment_ok = False
        wait_deadline = time.monotonic() + 2.0
        while time.monotonic() < wait_deadline:
            if ready_event.wait(timeout=0.05):
                containment_ok = bool(process.pid)
                break
            if not process.is_alive():
                break

        self._ready_events[run_id] = ready_event
        handle = ManagedWorkerHandle(
            run_id=run_id,
            execution_generation=execution_generation,
            worker_id=worker_id,
            process=process,
            pgid=process.pid if containment_ok else None,
            started_monotonic=time.monotonic(),
            last_confirmed_lease_monotonic=before_claim_monotonic,
            confirmed_lease_seconds=self.config.scheduler.lease_seconds,
            max_execution_seconds=self.max_execution_seconds,
            scope_unit=None,
            containment_established=containment_ok,
        )
        self._slots[run_id] = handle
        return handle

    def _dispatch_pending_slots(self, dispatch_repo: PostgresJobRepository) -> tuple[int, bool]:
        claimed_count = 0
        while (
            not self._shutting_down
            and not self._connectivity_failed
            and not self._lock_lost
            and self.occupied_capacity < self.concurrency
        ):
            self._worker_seq += 1
            worker_id = f"{self.supervisor_id}-w-{self._worker_seq}"
            before_claim = time.monotonic()
            try:
                claimed = dispatch_repo.claim_next_pending_job(
                    worker_id=worker_id,
                    lease_seconds=self.config.scheduler.lease_seconds,
                )
            except (psycopg.Error, OSError) as exc:
                self.logger.error("supervisor_claim_db_error error=%s", exc)
                return claimed_count, True

            if claimed is None:
                break

            if claimed.job.run_id in self._slots or claimed.job.run_id in self._recovering_runs:
                self.logger.error(
                    "supervisor_duplicate_active_slot run_id=%s",
                    claimed.job.run_id,
                )
                break

            try:
                self._spawn_worker_for_claim(
                    run_id=claimed.job.run_id,
                    worker_id=worker_id,
                    execution_generation=claimed.job.execution_generation,
                    before_claim_monotonic=before_claim,
                )
            except Exception as exc:
                self.logger.error(
                    "supervisor_spawn_failed run_id=%s worker_id=%s generation=%s error=%s",
                    claimed.job.run_id,
                    worker_id,
                    claimed.job.execution_generation,
                    exc,
                )
                self._schedule_recovery(
                    run_id=claimed.job.run_id,
                    execution_generation=claimed.job.execution_generation,
                    worker_id=worker_id,
                    reason=f"Worker spawn failed after claim: {exc}",
                    local_handle=None,
                    is_unattended=True,
                    launch_settle_seconds=0.5,
                )
            claimed_count += 1
        return claimed_count, False

    def step(self) -> SupervisorTickSummary:
        """Execute one fail-closed poll -> reap -> monitor/renew -> recover -> claim cycle."""
        lock, dispatch_repo, heartbeat_repo = self._require_started()

        if not lock.is_healthy():
            self._lock_lost = True
            self._shutting_down = True
            terminated = self._terminate_all_fail_closed(
                reason="Singleton supervisor PostgreSQL advisory lock lost"
            )
            return SupervisorTickSummary(
                active_slots=len(self._slots),
                claimed_count=0,
                reaped_count=0,
                terminated_count=terminated,
                renewed_count=0,
                connectivity_lost=self._connectivity_failed,
                lock_lost=True,
                recovering_slots=len(self._recovering_runs),
                unresolved_blocked_slots=len(self._unresolved_blocked_runs),
            )

        if not self._check_database_connectivity():
            self._connectivity_failed = True
            self._shutting_down = True
            terminated = self._terminate_all_fail_closed(
                reason="Supervisor lost PostgreSQL database connectivity"
            )
            return SupervisorTickSummary(
                active_slots=len(self._slots),
                claimed_count=0,
                reaped_count=0,
                terminated_count=terminated,
                renewed_count=0,
                connectivity_lost=True,
                lock_lost=False,
                recovering_slots=len(self._recovering_runs),
                unresolved_blocked_slots=len(self._unresolved_blocked_runs),
            )

        recovered_count = self._poll_recovery_tasks()
        self._refresh_unresolved_blocked_runs()
        reaped = self._reap_finished_slots()
        renewed, terminated, db_error = self._monitor_and_renew_active_slots(heartbeat_repo)
        if db_error:
            self._connectivity_failed = True
            self._shutting_down = True
            terminated += self._terminate_all_fail_closed(
                reason="Supervisor database heartbeat failed"
            )
            return SupervisorTickSummary(
                active_slots=len(self._slots),
                claimed_count=0,
                reaped_count=reaped,
                terminated_count=terminated,
                renewed_count=renewed,
                connectivity_lost=True,
                lock_lost=self._lock_lost,
                recovering_slots=len(self._recovering_runs),
                unresolved_blocked_slots=len(self._unresolved_blocked_runs),
                recovered_count=recovered_count,
            )

        if not self._shutting_down:
            scan_err = self._scan_orphaned_recoverable_jobs(dispatch_repo)
            if scan_err:
                self._connectivity_failed = True
                self._shutting_down = True
                terminated += self._terminate_all_fail_closed(
                    reason="Supervisor recovery scan query failed"
                )
                return SupervisorTickSummary(
                    active_slots=len(self._slots),
                    claimed_count=0,
                    reaped_count=reaped,
                    terminated_count=terminated,
                    renewed_count=renewed,
                    connectivity_lost=True,
                    lock_lost=self._lock_lost,
                    recovering_slots=len(self._recovering_runs),
                    unresolved_blocked_slots=len(self._unresolved_blocked_runs),
                    recovered_count=recovered_count,
                )

        claimed = 0
        if not self._shutting_down and not self._connectivity_failed and not self._lock_lost:
            claimed, dispatch_db_err = self._dispatch_pending_slots(dispatch_repo)
            if dispatch_db_err:
                self._connectivity_failed = True
                self._shutting_down = True
                terminated += self._terminate_all_fail_closed(
                    reason="Supervisor database dispatch query failed"
                )

        return SupervisorTickSummary(
            active_slots=len(self._slots),
            claimed_count=claimed,
            reaped_count=reaped,
            terminated_count=terminated,
            renewed_count=renewed,
            connectivity_lost=self._connectivity_failed,
            lock_lost=self._lock_lost,
            recovering_slots=len(self._recovering_runs),
            unresolved_blocked_slots=len(self._unresolved_blocked_runs),
            recovered_count=recovered_count,
        )

    def _has_scheduled_queue_work(self) -> bool:
        if self._dispatch_repo is None:
            return False
        pending = self._dispatch_repo.list_jobs(
            statuses=[JobStatus.PENDING, JobStatus.RUNNING, JobStatus.RECOVERING],
            limit=500,
        )
        return any(
            not (j.status == JobStatus.PENDING and j.cancel_requested_at is not None)
            for j in pending
        )

    def run_until_idle(
        self,
        *,
        poll_interval_seconds: float | None = None,
        timeout_seconds: float = 120.0,
    ) -> list[SupervisorTickSummary]:
        """Run supervisor ticks until active workers, recoveries, and eligible jobs drain."""
        self.start()
        poll = (
            self.config.scheduler.poll_interval_seconds
            if poll_interval_seconds is None
            else poll_interval_seconds
        )
        summaries: list[SupervisorTickSummary] = []
        deadline = time.monotonic() + timeout_seconds

        while time.monotonic() < deadline:
            summary = self.step()
            summaries.append(summary)
            if summary.lock_lost:
                raise RunLockError("Supervisor lost singleton PostgreSQL advisory lock")
            if summary.connectivity_lost:
                raise PersistenceError("Supervisor lost PostgreSQL database connectivity")
            if (
                summary.active_slots == 0
                and summary.recovering_slots == 0
                and summary.claimed_count == 0
                and summary.reaped_count == 0
                and not self._has_scheduled_queue_work()
            ):
                return summaries
            time.sleep(max(0.01, min(poll, max(0.01, deadline - time.monotonic()))))

        raise TimeoutError(
            f"WorkerSupervisor did not become idle within {timeout_seconds:.1f}s "
            f"(active_slots={len(self._slots)}, recovering={len(self._recovering_runs)}, "
            f"blocked={len(self._unresolved_blocked_runs)})"
        )

    def shutdown(self, *, drain_timeout_seconds: float | None = None) -> None:
        """Stop dispatching, drain active workers/recoveries boundedly, then release locks."""
        if not self._started:
            return
        self._shutting_down = True
        drain_limit = (
            float(self.config.scheduler.drain_timeout_seconds)
            if drain_timeout_seconds is None
            else max(0.0, float(drain_timeout_seconds))
        )

        deadline = time.monotonic() + drain_limit
        while (self._slots or self._recovery_tasks) and time.monotonic() < deadline:
            if not (self._supervisor_lock and self._supervisor_lock.is_healthy()):
                break
            if not self._check_database_connectivity():
                break
            self._poll_recovery_tasks()
            self._reap_finished_slots()
            if (not self._slots and not self._recovery_tasks) or self._heartbeat_repo is None:
                break
            _, _, db_err = self._monitor_and_renew_active_slots(self._heartbeat_repo)
            if db_err:
                break
            time.sleep(min(0.1, max(0.01, deadline - time.monotonic())))

        if self._slots:
            for handle in list(self._slots.values()):
                if (
                    self._supervisor_lock
                    and self._supervisor_lock.is_healthy()
                    and self._check_database_connectivity()
                ):
                    self._schedule_recovery(
                        run_id=handle.run_id,
                        execution_generation=handle.execution_generation,
                        worker_id=handle.worker_id,
                        reason="Supervisor shutdown drain deadline reached",
                        local_handle=handle,
                        is_unattended=False,
                    )
                else:
                    self._terminate_all_fail_closed(
                        reason="Supervisor shutdown drain deadline reached (DB/lock unavailable)"
                    )
                    break

        recovery_wait_deadline = time.monotonic() + min(
            float(self.config.scheduler.recovery_timeout_seconds), 15.0
        )
        while self._recovery_tasks and time.monotonic() < recovery_wait_deadline:
            self._poll_recovery_tasks()
            time.sleep(0.05)

        if self._recovery_executor is not None:
            self._recovery_executor.shutdown(wait=False)
            self._recovery_executor = None

        for run_id in list(self._temp_files):
            self._cleanup_launch_temp_files(run_id)

        for conn in (self._dispatch_conn, self._heartbeat_conn):
            if conn is not None:
                with contextlib.suppress(Exception):
                    conn.close()
        self._dispatch_conn = None
        self._heartbeat_conn = None
        self._dispatch_repo = None
        self._heartbeat_repo = None

        if self._supervisor_lock is not None:
            with contextlib.suppress(Exception):
                self._supervisor_lock.release()
            self._supervisor_lock = None
        self._started = False
