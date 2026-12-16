"""Run lifecycle orchestrator coordinating advisory locks, persistence, runner, and workflow."""

from __future__ import annotations

import json
import logging
import signal
import subprocess
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from langchain_core.language_models import BaseChatModel

from orrry.config.engine import ConfigError, EngineConfig
from orrry.config.repository_profile import RepositoryProfile, load_repository_profile
from orrry.domain.run_contracts import RunRequest, RunResult, RunStatus, UsageSummary
from orrry.domain.validation import validate_safe_identifier
from orrry.security.audit_logging import configure_logging
from orrry.security.budget_guard import RunBudgetEnforcer
from orrry.storage.artifact_store import ArtifactStore
from orrry.storage.errors import PersistenceError, RunConflictError
from orrry.storage.postgres_run_lock import AdvisoryRunLock
from orrry.storage.postgres_run_repository import (
    WORKFLOW_VERSION,
    PostgresRunRepository,
    connect_postgres_dict_rows,
    open_langgraph_postgres_checkpointer,
)
from orrry.workflow.graph import run_bugfix_workflow
from orrry.workflow.state import WorkflowDependencies
from orrry.workspace.docker_runner import DockerSandboxRunner
from orrry.workspace.git_snapshot import (
    PinnedSnapshot,
    clone_and_pin_snapshot,
    copy_snapshot_to_writable_workspace,
    remove_tree_force,
)


@contextmanager
def convert_sigterm_to_interrupt() -> Iterator[None]:
    """Convert SIGTERM to KeyboardInterrupt on the main thread for clean shutdown."""
    if threading.current_thread() is not threading.main_thread():
        yield
        return

    previous = signal.getsignal(signal.SIGTERM)

    def _raise_interrupt(signum: int, frame: object) -> None:
        raise KeyboardInterrupt(f"Received signal {signum}")

    signal.signal(signal.SIGTERM, _raise_interrupt)
    try:
        yield
    finally:
        signal.signal(signal.SIGTERM, previous)


class RunOrchestrator:
    """Orchestrates exclusive run execution, validation, crash recovery, and cleanup."""

    def __init__(
        self,
        config: EngineConfig,
        *,
        model: BaseChatModel | None = None,
        runner: DockerSandboxRunner | None = None,
        git_token: str | None = None,
        allow_local_remote: bool = False,
        remote_override: str | None = None,
        logger: logging.Logger | None = None,
    ) -> None:
        self.config = config
        self.model = model
        self.runner = runner or DockerSandboxRunner()
        self.git_token = git_token
        self.allow_local_remote = allow_local_remote
        self.remote_override = remote_override
        self.logger = logger or configure_logging(
            level=config.log_level,
            log_format=config.log_format,
            secrets=[
                *config.collect_secret_values(),
                *([git_token] if git_token else []),
            ],
        )

    def _require_dsn(self) -> str:
        dsn = self.config.resolve_database_dsn()
        if not dsn:
            raise ConfigError(
                f"Database DSN environment variable {self.config.database_dsn_env_var!r} is not set"
            )
        return dsn

    def _make_dependencies(
        self,
        *,
        artifacts: ArtifactStore,
        run_store: PostgresRunRepository,
        budget: RunBudgetEnforcer,
        lock: AdvisoryRunLock,
    ) -> WorkflowDependencies:
        return WorkflowDependencies(
            config=self.config,
            artifacts=artifacts,
            runner=self.runner,
            workspace_root=self.config.workspaces_dir,
            model=self.model,
            run_store=run_store,
            budget=budget,
            logger=self.logger,
            git_token=self.git_token,
            allow_local_remote=self.allow_local_remote,
            remote_override=self.remote_override,
            lock_health_check=lock.is_healthy,
        )

    def _restore_workspaces_if_missing(
        self,
        *,
        state_values: dict[str, Any],
        request: RunRequest,
        profile: RepositoryProfile,
        artifacts: ArtifactStore,
    ) -> None:
        baseline_str = state_values.get("baseline_dir")
        base_commit = state_values.get("base_commit")
        if not baseline_str or not base_commit:
            return

        baseline_path = Path(baseline_str)
        run_work_dir = self.config.workspaces_dir.resolve() / request.run_id
        if not baseline_path.is_dir():
            if run_work_dir.exists():
                remove_tree_force(run_work_dir)
            snapshot = clone_and_pin_snapshot(
                repository_id=profile.repository_id,
                remote=self.remote_override or profile.remote,
                base_branch=profile.base_branch,
                dest_dir=run_work_dir,
                base_commit_override=base_commit,
                git_token=self.git_token,
                allow_local_remote=self.allow_local_remote,
                hide_future_commits=True,
            )
        else:
            snapshot = PinnedSnapshot(
                repository_id=profile.repository_id,
                base_branch=profile.base_branch,
                base_commit=base_commit,
                baseline_dir=baseline_path,
            )

        repro_str = state_values.get("reproduction_dir")
        if repro_str and not Path(repro_str).is_dir():
            repro_dir = copy_snapshot_to_writable_workspace(snapshot, Path(repro_str))
            frozen_path = state_values.get("frozen_repro_path")
            frozen_art = state_values.get("frozen_repro_artifact")
            if frozen_path and frozen_art:
                rel_art = frozen_art["relative_path"]
                test_bytes = artifacts.read_bytes(request.run_id, rel_art)
                dest = (repro_dir / frozen_path).resolve()
                if dest.is_relative_to(repro_dir.resolve()):
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    dest.write_bytes(test_bytes)

        cand_str = state_values.get("candidate_dir")
        if cand_str and not Path(cand_str).is_dir():
            cand_dir = copy_snapshot_to_writable_workspace(snapshot, Path(cand_str))
            patch_ref = state_values.get("patch_ref")
            if patch_ref:
                patch_bytes = artifacts.read_bytes(request.run_id, patch_ref)
                if patch_bytes.strip() and patch_bytes.strip() != b"(empty diff)":
                    subprocess.run(
                        ["git", "apply", "--whitespace=nowarn", "-"],
                        cwd=cand_dir,
                        input=patch_bytes,
                        capture_output=True,
                        check=True,
                    )

    def _execute_with_recovery(
        self,
        *,
        run_id: str,
        run_store: PostgresRunRepository,
        budget: RunBudgetEnforcer,
        fn: Callable[[], RunResult],
    ) -> RunResult:
        try:
            with convert_sigterm_to_interrupt():
                return fn()
        except (KeyboardInterrupt, Exception):
            run_store.update_run(
                run_id,
                status=RunStatus.INTERRUPTED,
                usage=budget.snapshot(),
            )
            self.runner.cleanup_orphans(run_id)
            raise

    def start_run(self, request: RunRequest) -> RunResult:
        """Start a new exclusive Phase 1 run from a validated RunRequest."""
        dsn = self._require_dsn()
        profile, profile_hash = load_repository_profile(
            self.config.profiles_dir, request.repository_id
        )
        artifacts = ArtifactStore(self.config.artifacts_dir)

        with AdvisoryRunLock(dsn) as lock:
            self.runner.verify_no_orphans()
            with connect_postgres_dict_rows(dsn) as conn:
                run_store = PostgresRunRepository(conn)
                run_store.create_run(
                    request,
                    profile_hash=profile_hash,
                    workflow_version=WORKFLOW_VERSION,
                )

                def _persist_usage(usage: UsageSummary) -> None:
                    run_store.update_run(
                        request.run_id,
                        status=RunStatus.RUNNING,
                        usage=usage,
                    )

                budget = RunBudgetEnforcer(self.config.budgets, on_update=_persist_usage)
                deps = self._make_dependencies(
                    artifacts=artifacts,
                    run_store=run_store,
                    budget=budget,
                    lock=lock,
                )

                def _run() -> RunResult:
                    with open_langgraph_postgres_checkpointer(dsn) as saver:
                        return run_bugfix_workflow(
                            request,
                            profile,
                            deps,
                            checkpointer=saver,
                            resume=False,
                        )

                return self._execute_with_recovery(
                    run_id=request.run_id,
                    run_store=run_store,
                    budget=budget,
                    fn=_run,
                )

    def resume_run(self, run_id: str) -> RunResult:
        """Resume an interrupted run after verifying versions, hashes, and runner state."""
        safe_run = validate_safe_identifier(run_id, "run_id")
        dsn = self._require_dsn()
        artifacts = ArtifactStore(self.config.artifacts_dir)

        with AdvisoryRunLock(dsn) as lock, connect_postgres_dict_rows(dsn) as conn:
            run_store = PostgresRunRepository(conn)
            record = run_store.get_run(safe_run)
            if record is None:
                raise PersistenceError(f"Run not found: {safe_run!r}")

            result_path = artifacts.run_dir(safe_run) / "result.json"
            if result_path.is_file():
                existing_result = RunResult.model_validate(
                    json.loads(result_path.read_text(encoding="utf-8"))
                )
                return run_store.reconcile_terminal_run(existing_result, result_ref="result.json")

            if record.status not in (RunStatus.INTERRUPTED, RunStatus.RUNNING):
                raise RunConflictError(
                    f"Cannot resume run {safe_run!r} with terminal status {record.status.value}"
                )
            if record.workflow_version != WORKFLOW_VERSION:
                raise RunConflictError(
                    f"Incompatible workflow_version {record.workflow_version!r} "
                    f"(expected {WORKFLOW_VERSION!r})"
                )
            if record.request.canonical_hash() != record.request_hash:
                raise RunConflictError(f"Stored request hash mismatch for run {safe_run!r}")

            profile, profile_hash = load_repository_profile(
                self.config.profiles_dir, record.request.repository_id
            )
            if profile_hash != record.profile_hash:
                raise RunConflictError(
                    f"Repository profile changed since run {safe_run!r} started; "
                    "refusing incompatible resume"
                )

            self.runner.cleanup_orphans(safe_run)
            self.runner.verify_no_orphans()
            run_store.update_run(safe_run, status=RunStatus.RUNNING)

            def _persist_usage(usage: UsageSummary) -> None:
                run_store.update_run(safe_run, status=RunStatus.RUNNING, usage=usage)

            budget = RunBudgetEnforcer(
                self.config.budgets,
                initial_usage=record.usage,
                on_update=_persist_usage,
            )
            deps = self._make_dependencies(
                artifacts=artifacts,
                run_store=run_store,
                budget=budget,
                lock=lock,
            )

            def _resume() -> RunResult:
                with open_langgraph_postgres_checkpointer(dsn) as saver:
                    ckpt = saver.get_tuple({"configurable": {"thread_id": safe_run}})
                    if ckpt is not None and isinstance(ckpt.checkpoint, dict):
                        channel_values = ckpt.checkpoint.get("channel_values", {})
                        if isinstance(channel_values, dict):
                            self._restore_workspaces_if_missing(
                                state_values=channel_values,
                                request=record.request,
                                profile=profile,
                                artifacts=artifacts,
                            )
                    return run_bugfix_workflow(
                        record.request,
                        profile,
                        deps,
                        checkpointer=saver,
                        resume=True,
                    )

            return self._execute_with_recovery(
                run_id=safe_run,
                run_store=run_store,
                budget=budget,
                fn=_resume,
            )
