"""Spawned/scoped worker process entrypoint with per-run locks and ownership watchdogs."""

from __future__ import annotations

import argparse
import contextlib
import importlib
import os
import sys
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import psycopg
from langchain_core.language_models import BaseChatModel

from orrry.app.process_control import (
    establish_worker_containment,
    verify_current_cgroup_scope,
)
from orrry.app.run_orchestrator import RunOrchestrator
from orrry.config.engine import EngineConfig
from orrry.domain.job_contracts import JobStatus
from orrry.domain.run_contracts import Outcome, RunResult
from orrry.security.audit_logging import configure_logging
from orrry.storage.artifact_store import ArtifactStore
from orrry.storage.errors import (
    JobTransitionError,
    OwnershipLostError,
    PersistenceError,
    RunConflictError,
    RunLockError,
)
from orrry.storage.postgres_job_repository import PostgresJobRepository
from orrry.storage.postgres_run_lock import AdvisoryRunLock
from orrry.storage.postgres_run_repository import PostgresRunRepository, connect_postgres_dict_rows
from orrry.workspace.docker_runner import DockerSandboxRunner
from orrry.workspace.git_snapshot import remove_tree_force


def resolve_dotted_callable(dotted_path: str) -> Any:
    """Resolve a module:attribute or module.attribute reference for scoped worker launch."""
    if ":" in dotted_path:
        module_name, attr_name = dotted_path.split(":", 1)
    else:
        module_name, attr_name = dotted_path.rsplit(".", 1)
    mod = importlib.import_module(module_name)
    obj: Any = mod
    for part in attr_name.split("."):
        obj = getattr(obj, part)
    return obj


def callable_to_dotted_path(fn: Any) -> str:
    """Serialize a top-level callable to a dotted import string."""
    return f"{fn.__module__}:{fn.__qualname__}"


class WorkerLeaseWatchdog:
    """Fail-closed lease, advisory-lock, and cumulative execution deadline guard."""

    def __init__(
        self,
        *,
        run_id: str,
        worker_id: str,
        execution_generation: int,
        per_run_lock: AdvisoryRunLock,
        job_store: PostgresJobRepository,
        lease_seconds: int,
        max_execution_seconds: float,
        initial_remaining_lease_seconds: float | None = None,
    ) -> None:
        self.run_id = run_id
        self.worker_id = worker_id
        self.execution_generation = execution_generation
        self.per_run_lock = per_run_lock
        self.job_store = job_store
        self.lease_seconds = lease_seconds
        self.max_execution_seconds = max_execution_seconds
        now = time.monotonic()
        self.started_monotonic = now
        self.last_confirmed_monotonic = now
        self.remaining_lease_at_confirm = (
            float(lease_seconds)
            if initial_remaining_lease_seconds is None
            else min(float(lease_seconds), max(0.0, initial_remaining_lease_seconds))
        )
        self._aborted = False
        self._abort_reason: str | None = None
        self._lock = threading.Lock()

    @property
    def abort_reason(self) -> str | None:
        return self._abort_reason

    def abort(self, reason: str) -> None:
        """Mark the worker attempt aborted so all subsequent guards fail closed."""
        with self._lock:
            self._aborted = True
            if self._abort_reason is None:
                self._abort_reason = reason

    def is_healthy(self) -> bool:
        """Verify local monotonic deadlines, per-run advisory lock, and active DB lease."""
        with self._lock:
            if self._aborted:
                return False

            now = time.monotonic()
            if now - self.started_monotonic >= self.max_execution_seconds:
                self._aborted = True
                self._abort_reason = "Worker execution exceeded maximum allowed duration"
                return False

            conservative_deadline = self.last_confirmed_monotonic + min(
                float(self.lease_seconds), self.remaining_lease_at_confirm
            )
            if now >= conservative_deadline:
                self._aborted = True
                self._abort_reason = "Conservative worker lease deadline elapsed"
                return False

            if not self.per_run_lock.is_healthy():
                self._aborted = True
                self._abort_reason = "Per-run PostgreSQL advisory lock connection lost"
                return False

            before_call = time.monotonic()
            try:
                remaining = self.job_store.verify_active_ownership(
                    run_id=self.run_id,
                    worker_id=self.worker_id,
                    expected_generation=self.execution_generation,
                )
            except (OwnershipLostError, PersistenceError, psycopg.Error) as exc:
                self._aborted = True
                self._abort_reason = f"Active lease ownership check failed: {exc}"
                return False

            self.last_confirmed_monotonic = before_call
            self.remaining_lease_at_confirm = min(float(self.lease_seconds), max(0.0, remaining))
            return True


@dataclass(frozen=True)
class WorkerAttemptContext:
    """Explicit runtime resources bound to a single spawned worker execution attempt."""

    config: EngineConfig
    dsn: str
    run_id: str
    worker_id: str
    execution_generation: int
    pgid: int
    artifacts: ArtifactStore
    runner: DockerSandboxRunner
    per_run_lock: AdvisoryRunLock
    job_store: PostgresJobRepository
    run_store: PostgresRunRepository
    watchdog: WorkerLeaseWatchdog
    orchestrator: RunOrchestrator
    scope_unit: str | None = None


def _cleanup_attempt_resources(
    *,
    config: EngineConfig,
    runner: DockerSandboxRunner | None,
    run_id: str,
    execution_generation: int,
) -> None:
    if runner is not None:
        with contextlib.suppress(Exception):
            runner.cleanup_orphans(run_id, generation=execution_generation)
    attempt_workspace = config.workspaces_dir.resolve() / run_id / f"attempt-{execution_generation}"
    with contextlib.suppress(Exception):
        remove_tree_force(attempt_workspace)


def run_worker_attempt(
    *,
    config_json: str,
    dsn: str,
    run_id: str,
    worker_id: str,
    execution_generation: int,
    allow_local_remote: bool = False,
    remote_override: str | None = None,
    git_token: str | None = None,
    expected_scope_unit: str | None = None,
    containment_ready_event: Any | None = None,
    ready_file: str | None = None,
    model_factory: Callable[[EngineConfig], BaseChatModel | None] | None = None,
    attempt_executor: Callable[[WorkerAttemptContext], RunResult | None] | None = None,
    model_factory_path: str | None = None,
    attempt_executor_path: str | None = None,
) -> None:
    """Spawned child entrypoint owning one attempt with isolated DB/workspace/Docker state."""
    config = EngineConfig.model_validate_json(config_json)
    secrets = [
        *config.collect_secret_values(),
        dsn,
        *([git_token] if git_token else []),
    ]
    logger = configure_logging(
        level=config.log_level,
        log_format=config.log_format,
        secrets=secrets,
    )

    try:
        if expected_scope_unit is not None:
            verify_current_cgroup_scope(expected_scope_unit)
        pgid = establish_worker_containment()
    except Exception as exc:
        logger.error(
            "worker_containment_failed run_id=%s worker_id=%s generation=%s pid=%s error=%s",
            run_id,
            worker_id,
            execution_generation,
            os.getpid(),
            exc,
        )
        sys.exit(2)

    if ready_file is not None:
        with contextlib.suppress(Exception):
            Path(ready_file).write_text(f"{os.getpid()}:{pgid}", encoding="utf-8")
    if containment_ready_event is not None:
        with contextlib.suppress(Exception):
            containment_ready_event.set()

    runner: DockerSandboxRunner | None = None
    per_run_lock: AdvisoryRunLock | None = None
    ownership_conn: psycopg.Connection[dict[str, Any]] | None = None
    work_conn: psycopg.Connection[dict[str, Any]] | None = None

    try:
        resolved_model_factory = (
            model_factory
            if model_factory is not None
            else (resolve_dotted_callable(model_factory_path) if model_factory_path else None)
        )
        resolved_executor = (
            attempt_executor
            if attempt_executor is not None
            else (resolve_dotted_callable(attempt_executor_path) if attempt_executor_path else None)
        )

        runner = DockerSandboxRunner()
        artifacts = ArtifactStore(config.artifacts_dir)
        model = resolved_model_factory(config) if resolved_model_factory is not None else None

        per_run_lock = AdvisoryRunLock.for_run(dsn, run_id)
        per_run_lock.acquire()

        ownership_conn = connect_postgres_dict_rows(dsn)
        work_conn = connect_postgres_dict_rows(dsn)
        ownership_job_store = PostgresJobRepository(ownership_conn, secrets_to_redact=secrets)
        work_job_store = PostgresJobRepository(work_conn, secrets_to_redact=secrets)
        run_store = PostgresRunRepository(work_conn)

        initial_remaining = ownership_job_store.verify_active_ownership(
            run_id=run_id,
            worker_id=worker_id,
            expected_generation=execution_generation,
        )
        watchdog = WorkerLeaseWatchdog(
            run_id=run_id,
            worker_id=worker_id,
            execution_generation=execution_generation,
            per_run_lock=per_run_lock,
            job_store=ownership_job_store,
            lease_seconds=config.scheduler.lease_seconds,
            max_execution_seconds=float(config.budgets.max_active_minutes * 60),
            initial_remaining_lease_seconds=initial_remaining,
        )
        orchestrator = RunOrchestrator(
            config,
            model=model,
            runner=runner,
            git_token=git_token,
            allow_local_remote=allow_local_remote,
            remote_override=remote_override,
            logger=logger,
        )

        if resolved_executor is not None:
            context = WorkerAttemptContext(
                config=config,
                dsn=dsn,
                run_id=run_id,
                worker_id=worker_id,
                execution_generation=execution_generation,
                pgid=pgid,
                artifacts=artifacts,
                runner=runner,
                per_run_lock=per_run_lock,
                job_store=work_job_store,
                run_store=run_store,
                watchdog=watchdog,
                orchestrator=orchestrator,
                scope_unit=expected_scope_unit,
            )
            resolved_executor(context)
        else:
            orchestrator.execute_scheduled_attempt(
                run_id=run_id,
                worker_id=worker_id,
                execution_generation=execution_generation,
                job_store=work_job_store,
                run_store=run_store,
                ownership_check=watchdog.is_healthy,
            )
    except OwnershipLostError as exc:
        logger.warning(
            "worker_ownership_lost run_id=%s worker_id=%s generation=%s reason=%s",
            run_id,
            worker_id,
            execution_generation,
            exc,
        )
        sys.exit(2)
    except RunLockError as exc:
        logger.error(
            "worker_run_lock_failed run_id=%s worker_id=%s generation=%s reason=%s",
            run_id,
            worker_id,
            execution_generation,
            exc,
        )
        sys.exit(2)
    except RunConflictError as exc:
        logger.error(
            "worker_run_conflict run_id=%s worker_id=%s generation=%s reason=%s",
            run_id,
            worker_id,
            execution_generation,
            exc,
        )
        if work_conn is not None:
            with contextlib.suppress(
                OwnershipLostError, JobTransitionError, PersistenceError, psycopg.Error
            ):
                PostgresJobRepository(
                    work_conn, secrets_to_redact=secrets
                ).fail_or_block_job_from_owner(
                    run_id=run_id,
                    worker_id=worker_id,
                    expected_generation=execution_generation,
                    target_status=JobStatus.BLOCKED,
                    outcome=Outcome.BLOCKED,
                    error_reason=str(exc),
                )
        sys.exit(1)
    except (KeyboardInterrupt, Exception) as exc:
        logger.error(
            "worker_attempt_failed run_id=%s worker_id=%s generation=%s exc_type=%s reason=%s",
            run_id,
            worker_id,
            execution_generation,
            type(exc).__name__,
            exc,
        )
        if work_conn is not None:
            with contextlib.suppress(
                OwnershipLostError, JobTransitionError, PersistenceError, psycopg.Error
            ):
                PostgresJobRepository(work_conn, secrets_to_redact=secrets).mark_job_recovering(
                    run_id=run_id,
                    expected_generation=execution_generation,
                    expected_worker_id=worker_id,
                    error_reason=f"{type(exc).__name__}: {exc}",
                    require_expired_lease=False,
                )
        sys.exit(1)
    finally:
        _cleanup_attempt_resources(
            config=config,
            runner=runner,
            run_id=run_id,
            execution_generation=execution_generation,
        )
        for conn in (ownership_conn, work_conn):
            if conn is not None:
                with contextlib.suppress(Exception):
                    conn.close()
        if per_run_lock is not None:
            with contextlib.suppress(Exception):
                per_run_lock.release()


def _main_from_cli(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Orrry scoped worker attempt entrypoint")
    parser.add_argument("--config-file", required=True)
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--worker-id", required=True)
    parser.add_argument("--generation", type=int, required=True)
    parser.add_argument("--scope-unit", default=None)
    parser.add_argument("--ready-file", default=None)
    parser.add_argument("--allow-local-remote", action="store_true")
    parser.add_argument("--remote-override", default=None)
    parser.add_argument("--model-factory-path", default=None)
    parser.add_argument("--attempt-executor-path", default=None)
    args = parser.parse_args(argv)

    config_json = Path(args.config_file).read_text(encoding="utf-8")
    config = EngineConfig.model_validate_json(config_json)
    dsn = config.resolve_database_dsn()
    if not dsn:
        raise RuntimeError(f"Worker missing required DSN env var {config.database_dsn_env_var!r}")
    git_token = os.environ.get("ORRRY_WORKER_GIT_TOKEN") or None

    run_worker_attempt(
        config_json=config_json,
        dsn=dsn,
        run_id=args.run_id,
        worker_id=args.worker_id,
        execution_generation=args.generation,
        allow_local_remote=args.allow_local_remote,
        remote_override=args.remote_override,
        git_token=git_token,
        expected_scope_unit=args.scope_unit,
        ready_file=args.ready_file,
        model_factory_path=args.model_factory_path,
        attempt_executor_path=args.attempt_executor_path,
    )


if __name__ == "__main__":
    _main_from_cli()
