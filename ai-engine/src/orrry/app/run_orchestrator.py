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
from orrry.domain.run_contracts import ArtifactRef, RunRequest, RunResult, RunStatus, UsageSummary
from orrry.domain.validation import validate_safe_identifier
from orrry.security.audit_logging import configure_logging
from orrry.security.budget_guard import RunBudgetEnforcer
from orrry.storage.artifact_store import ArtifactStore
from orrry.storage.errors import PersistenceError, RunConflictError, RunLockError
from orrry.storage.postgres_job_repository import PostgresJobRepository
from orrry.storage.postgres_run_lock import AdvisoryRunLock
from orrry.storage.postgres_run_repository import (
    WORKFLOW_VERSION,
    PostgresRunRepository,
    connect_postgres_dict_rows,
    open_langgraph_postgres_checkpointer,
)
from orrry.workflow.graph import build_bugfix_workflow_graph, run_bugfix_workflow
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
        lock_health_check: Callable[[], bool],
        execution_generation: int | None = None,
        worker_id: str | None = None,
        base_commit_updater: Callable[[str], None] | None = None,
        terminal_committer: Callable[[RunResult, str], None] | None = None,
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
            lock_health_check=lock_health_check,
            execution_generation=execution_generation,
            worker_id=worker_id,
            base_commit_updater=base_commit_updater,
            terminal_committer=terminal_committer,
        )

    @contextmanager
    def _legacy_supervisor_exclusion(self, dsn: str) -> Iterator[None]:
        if not hasattr(AdvisoryRunLock, "for_supervisor"):
            yield
            return
        supervisor_lock = AdvisoryRunLock.for_supervisor(dsn)
        try:
            supervisor_lock.acquire()
        except RunLockError as exc:
            raise RunConflictError(
                "Active WorkerSupervisor holds the supervisor lock; "
                "legacy foreground execution cannot run alongside the durable scheduler"
            ) from exc
        try:
            yield
        finally:
            supervisor_lock.release()

    @staticmethod
    def _assert_no_scheduled_conflict(
        run_store: PostgresRunRepository,
        *,
        run_id: str | None = None,
    ) -> None:
        if (
            hasattr(run_store, "has_active_scheduled_jobs")
            and run_store.has_active_scheduled_jobs()
        ):
            raise RunConflictError(
                "Durable scheduled jobs are currently RUNNING or RECOVERING; "
                "legacy foreground execution cannot interfere with scheduled workers"
            )
        if (
            run_id is not None
            and hasattr(run_store, "has_scheduled_job")
            and run_store.has_scheduled_job(run_id)
        ):
            raise RunConflictError(
                f"Run {run_id!r} is managed by the durable scheduler; "
                "legacy foreground execution cannot bypass scheduling ownership"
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
                    try:
                        subprocess.run(
                            ["git", "apply", "--whitespace=nowarn", "-"],
                            cwd=cand_dir,
                            input=patch_bytes,
                            capture_output=True,
                            check=True,
                        )
                    except subprocess.CalledProcessError as exc:
                        raise RunConflictError(
                            f"Failed to replay checkpoint patch {patch_ref!r}: {exc.stderr}"
                        ) from exc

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

        with (
            self._legacy_supervisor_exclusion(dsn),
            AdvisoryRunLock(dsn) as lock,
            connect_postgres_dict_rows(dsn) as conn,
        ):
            run_store = PostgresRunRepository(conn)
            self._assert_no_scheduled_conflict(run_store, run_id=request.run_id)
            self.runner.verify_no_orphans()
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
                lock_health_check=lock.is_healthy,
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

    def _restore_attempt_workspaces(
        self,
        *,
        state_values: dict[str, Any],
        request: RunRequest,
        profile: RepositoryProfile,
        artifacts: ArtifactStore,
        dest_root: Path,
        reconstruct_candidate: bool,
    ) -> tuple[Path, Path, Path | None]:
        base_commit = state_values.get("base_commit")
        if not isinstance(base_commit, str) or not base_commit:
            raise RunConflictError(
                f"Checkpoint for run {request.run_id!r} lacks pinned base_commit"
            )

        if dest_root.exists():
            remove_tree_force(dest_root)

        snapshot = clone_and_pin_snapshot(
            repository_id=profile.repository_id,
            remote=self.remote_override or profile.remote,
            base_branch=profile.base_branch,
            dest_dir=dest_root,
            base_commit_override=base_commit,
            git_token=self.git_token,
            allow_local_remote=self.allow_local_remote,
            hide_future_commits=True,
        )
        repro_dir = copy_snapshot_to_writable_workspace(snapshot, dest_root / "reproduction")

        frozen_path = state_values.get("frozen_repro_path")
        raw_frozen_art = state_values.get("frozen_repro_artifact")
        if frozen_path and raw_frozen_art:
            frozen_ref = ArtifactRef.model_validate(raw_frozen_art)
            if not artifacts.verify_artifact(request.run_id, frozen_ref):
                raise RunConflictError(
                    f"Checkpoint frozen reproduction artifact failed SHA-256 verification "
                    f"for run {request.run_id!r}"
                )
            test_bytes = artifacts.read_bytes(request.run_id, frozen_ref.relative_path)
            dest = (repro_dir / str(frozen_path)).resolve()
            if not dest.is_relative_to(repro_dir.resolve()):
                raise RunConflictError(f"Unsafe checkpoint frozen_repro_path: {frozen_path!r}")
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(test_bytes)

        cand_dir: Path | None = None
        if reconstruct_candidate:
            cand_dir = copy_snapshot_to_writable_workspace(snapshot, dest_root / "candidate")
            patch_ref_str = state_values.get("patch_ref")
            if patch_ref_str:
                matching_ref: ArtifactRef | None = None
                for raw_art in state_values.get("artifacts") or []:
                    if isinstance(raw_art, dict) and raw_art.get("relative_path") == patch_ref_str:
                        matching_ref = ArtifactRef.model_validate(raw_art)
                if matching_ref is not None and not artifacts.verify_artifact(
                    request.run_id, matching_ref
                ):
                    raise RunConflictError(
                        f"Checkpoint patch artifact {patch_ref_str!r} failed SHA-256 verification"
                    )
                patch_bytes = artifacts.read_bytes(request.run_id, str(patch_ref_str))
                if patch_bytes.strip() and patch_bytes.strip() != b"(empty diff)":
                    try:
                        subprocess.run(
                            ["git", "apply", "--whitespace=nowarn", "-"],
                            cwd=cand_dir,
                            input=patch_bytes,
                            capture_output=True,
                            check=True,
                        )
                    except subprocess.CalledProcessError as exc:
                        raise RunConflictError(
                            f"Failed to replay checkpoint patch {patch_ref_str!r}: {exc.stderr}"
                        ) from exc

        return snapshot.baseline_dir, repro_dir, cand_dir

    def _prepare_scheduled_resume(
        self,
        *,
        saver: Any,
        request: RunRequest,
        profile: RepositoryProfile,
        profile_hash: str,
        deps: WorkflowDependencies,
        artifacts: ArtifactStore,
    ) -> bool:
        """Validate/rebind prior LangGraph checkpoint into the current attempt dir if resumable."""
        graph = build_bugfix_workflow_graph(deps, checkpointer=saver)
        config = {"configurable": {"thread_id": request.run_id}}
        snapshot = graph.get_state(config)
        state_values = snapshot.values if isinstance(snapshot.values, dict) else {}
        next_nodes = tuple(snapshot.next or ())

        # Crashes before first checkpoint or while initialize is pending must start fresh.
        if not next_nodes or next_nodes == ("initialize",) or not state_values.get("base_commit"):
            return False

        raw_req = state_values.get("request")
        raw_profile = state_values.get("profile")
        if raw_req is not None:
            ckpt_req = RunRequest.model_validate(raw_req)
            if ckpt_req.canonical_hash() != request.canonical_hash():
                raise RunConflictError(f"Checkpoint request mismatch for run {request.run_id!r}")
        if raw_profile is not None:
            ckpt_prof = RepositoryProfile.model_validate(raw_profile)
            if ckpt_prof.canonical_hash() != profile_hash:
                raise RunConflictError(
                    f"Checkpoint repository profile mismatch for run {request.run_id!r}"
                )

        prior_cand = state_values.get("candidate_dir")
        prior_patch = state_values.get("patch_ref")
        reconstruct_candidate = bool(
            prior_cand
            or prior_patch
            or any(n in ("implement", "verify", "review") for n in next_nodes)
        )
        attempt_dir = deps.run_workspace_dir(request.run_id)
        new_baseline, new_repro, new_cand = self._restore_attempt_workspaces(
            state_values=state_values,
            request=request,
            profile=profile,
            artifacts=artifacts,
            dest_root=attempt_dir,
            reconstruct_candidate=reconstruct_candidate,
        )

        updates: dict[str, Any] = {
            "baseline_dir": str(new_baseline),
            "reproduction_dir": str(new_repro),
            "candidate_dir": str(new_cand) if new_cand is not None else None,
        }
        prior_checks = list(state_values.get("checks") or [])
        prior_verified = bool(state_values.get("verification_passed"))

        # Reconstructed candidates must never skip verification/review using stale pre-crash flags.
        requires_reverify = bool(
            prior_verified
            or next_nodes in (("verify",), ("review",))
            or (next_nodes == ("finalize",) and state_values.get("implementation") is not None)
        )
        if requires_reverify and reconstruct_candidate and new_cand is not None:
            updates["verification_passed"] = False
            updates["review"] = None
            updates["checks"] = [
                c for c in prior_checks if str(c.get("name", "")).startswith("evidence-gate-")
            ]
            if next_nodes == ("review",) or (next_nodes == ("finalize",) and prior_verified):
                # Rewind cleanly via implement -> verify edge so verify & review re-run cleanly.
                graph.update_state(config, updates, as_node="implement")
                return True

        graph.update_state(config, updates)
        return True

    def execute_scheduled_attempt(
        self,
        *,
        run_id: str,
        worker_id: str,
        execution_generation: int,
        job_store: PostgresJobRepository,
        run_store: PostgresRunRepository,
        ownership_check: Callable[[], bool],
    ) -> RunResult:
        """Execute a single fenced, generation-isolated attempt inside a scheduled worker."""
        safe_run = validate_safe_identifier(run_id, "run_id")
        if execution_generation < 1:
            raise ValueError(f"execution_generation must be >= 1, got {execution_generation}")
        dsn = self._require_dsn()
        artifacts = ArtifactStore(self.config.artifacts_dir)

        record = run_store.get_run(safe_run)
        if record is None:
            raise PersistenceError(f"Run not found: {safe_run!r}")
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
                f"Repository profile changed since run {safe_run!r} was submitted; "
                "refusing incompatible execution"
            )

        self.runner.verify_no_orphans(safe_run, generation=execution_generation)

        def _persist_usage(usage: UsageSummary) -> None:
            job_store.update_owned_run_progress(
                run_id=safe_run,
                worker_id=worker_id,
                expected_generation=execution_generation,
                usage=usage,
            )

        def _update_base_commit(base_commit: str) -> None:
            job_store.update_owned_run_progress(
                run_id=safe_run,
                worker_id=worker_id,
                expected_generation=execution_generation,
                base_commit=base_commit,
            )

        def _commit_terminal_result(result: RunResult, result_ref: str) -> None:
            job_store.complete_job_from_owner(
                result=result,
                result_ref=result_ref,
                worker_id=worker_id,
                expected_generation=execution_generation,
            )

        budget = RunBudgetEnforcer(
            self.config.budgets,
            initial_usage=record.usage,
            on_update=_persist_usage,
        )
        deps = self._make_dependencies(
            artifacts=artifacts,
            run_store=run_store,
            budget=budget,
            lock_health_check=ownership_check,
            execution_generation=execution_generation,
            worker_id=worker_id,
            base_commit_updater=_update_base_commit,
            terminal_committer=_commit_terminal_result,
        )

        stop_flush = threading.Event()
        flush_interval = max(1.0, min(5.0, float(self.config.scheduler.heartbeat_interval_seconds)))

        def _active_time_flusher() -> None:
            while not stop_flush.wait(timeout=flush_interval):
                if not ownership_check():
                    break
                try:
                    budget.flush_active_time()
                except Exception:
                    break

        flush_thread = threading.Thread(
            target=_active_time_flusher,
            name=f"orrry-active-time-{safe_run}",
            daemon=True,
        )
        flush_thread.start()
        try:
            with convert_sigterm_to_interrupt(), open_langgraph_postgres_checkpointer(dsn) as saver:
                resume = self._prepare_scheduled_resume(
                    saver=saver,
                    request=record.request,
                    profile=profile,
                    profile_hash=profile_hash,
                    deps=deps,
                    artifacts=artifacts,
                )
                return run_bugfix_workflow(
                    record.request,
                    profile,
                    deps,
                    checkpointer=saver,
                    resume=resume,
                )
        finally:
            stop_flush.set()
            flush_thread.join(timeout=1.0)

    def resume_run(self, run_id: str) -> RunResult:
        """Resume an interrupted run after verifying versions, hashes, and runner state."""
        safe_run = validate_safe_identifier(run_id, "run_id")
        dsn = self._require_dsn()
        artifacts = ArtifactStore(self.config.artifacts_dir)

        with (
            self._legacy_supervisor_exclusion(dsn),
            AdvisoryRunLock(dsn) as lock,
            connect_postgres_dict_rows(dsn) as conn,
        ):
            run_store = PostgresRunRepository(conn)
            self._assert_no_scheduled_conflict(run_store, run_id=safe_run)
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
                lock_health_check=lock.is_healthy,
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
