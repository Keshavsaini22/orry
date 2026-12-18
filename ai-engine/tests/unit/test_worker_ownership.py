"""Unit tests for Milestone 2 ownership watchdogs, locks, isolation, and process control."""

from __future__ import annotations

import multiprocessing
import os
import subprocess
import time
from pathlib import Path
from typing import Any

import pytest
import yaml

from orrry.app import RunOrchestrator
from orrry.app.process_control import (
    detect_containment_capabilities,
    establish_worker_containment,
    is_pid_alive,
    process_group_exists,
    terminate_worker_process_group,
    validate_containment_for_unattended_recovery,
)
from orrry.app.worker import WorkerLeaseWatchdog
from orrry.config import EngineConfig, RepositoryProfile
from orrry.domain import IssueInput, RunRequest, UsageSummary
from orrry.storage import (
    DEFAULT_RUN_LOCK_KEY,
    AdvisoryRunLock,
    OwnershipLostError,
    RunConflictError,
    derive_advisory_lock_key,
)
from orrry.workflow.state import WorkflowDependencies
from orrry.workspace import DockerSandboxRunner


def _spawn_worker_with_grandchild(pgid_queue: Any, child_pid_path: str) -> None:
    pgid = establish_worker_containment()
    proc = subprocess.Popen(["sleep", "30"])
    Path(child_pid_path).write_text(str(proc.pid), encoding="utf-8")
    pgid_queue.put(pgid)
    proc.wait()


def test_derive_advisory_lock_key_is_deterministic_namespaced_signed_int64() -> None:
    k1 = derive_advisory_lock_key("run", "run-123")
    k2 = derive_advisory_lock_key("run", "run-123")
    k3 = derive_advisory_lock_key("supervisor", "run-123")
    assert k1 == k2
    assert k1 != k3
    assert -(2**63) <= k1 < 2**63
    assert -(2**63) <= k3 < 2**63

    run_lock = AdvisoryRunLock.for_run("postgresql://unused:unused@localhost:5433/orrry", "run-123")
    sup_lock = AdvisoryRunLock.for_supervisor("postgresql://unused:unused@localhost:5433/orrry")
    assert run_lock.lock_key != sup_lock.lock_key
    assert run_lock.lock_key != DEFAULT_RUN_LOCK_KEY
    assert sup_lock.lock_key != DEFAULT_RUN_LOCK_KEY


def test_containment_capability_reporting_is_honest() -> None:
    caps = detect_containment_capabilities(probe_systemd=False)
    assert caps.os_setsid_supported is True
    assert caps.containment_mode == "process_group_only"
    assert caps.unattended_recovery_safe is False
    assert any("setsid" in item for item in caps.limitations)
    assert any("Docker" in item for item in caps.limitations)

    safe, reasons = validate_containment_for_unattended_recovery(caps)
    assert safe is False
    assert reasons == caps.limitations


def test_terminate_worker_process_group_kills_grandchild_and_reaps(tmp_path: Path) -> None:
    ctx = multiprocessing.get_context("spawn")
    pgid_queue = ctx.Queue()
    child_pid_file = tmp_path / "grandchild.pid"
    proc = ctx.Process(
        target=_spawn_worker_with_grandchild,
        args=(pgid_queue, str(child_pid_file)),
        daemon=False,
    )
    proc.start()
    pgid = pgid_queue.get(timeout=5.0)
    assert pgid == proc.pid
    assert pgid != os.getpgid(0)
    assert process_group_exists(pgid) is True

    grandchild_pid = int(child_pid_file.read_text(encoding="utf-8"))
    os.kill(grandchild_pid, 0)

    exitcode = terminate_worker_process_group(proc, pgid, grace_seconds=0.25)
    assert exitcode is not None
    assert not proc.is_alive()
    assert process_group_exists(pgid) is False
    assert is_pid_alive(grandchild_pid) is False


def test_worker_lease_watchdog_enforces_lock_db_and_monotonic_deadlines() -> None:
    class _LockStub:
        def __init__(self) -> None:
            self.healthy = True

        def is_healthy(self) -> bool:
            return self.healthy

    class _JobStoreStub:
        def __init__(self) -> None:
            self.remaining = 30.0
            self.raise_lost = False

        def verify_active_ownership(
            self,
            *,
            run_id: str,
            worker_id: str,
            expected_generation: int,
        ) -> float:
            if self.raise_lost:
                raise OwnershipLostError("lost")
            return self.remaining

    lock = _LockStub()
    job_store = _JobStoreStub()
    wd = WorkerLeaseWatchdog(
        run_id="run-wd-1",
        worker_id="w-1",
        execution_generation=1,
        per_run_lock=lock,  # type: ignore[arg-type]
        job_store=job_store,  # type: ignore[arg-type]
        lease_seconds=30,
        max_execution_seconds=120.0,
    )
    assert wd.is_healthy() is True

    # Conservative lease window expiry must fail closed even before calling DB.
    wd.last_confirmed_monotonic = time.monotonic() - 31.0
    assert wd.is_healthy() is False

    # Max execution deadline must bound hung operations even if lease is refreshed.
    wd2 = WorkerLeaseWatchdog(
        run_id="run-wd-2",
        worker_id="w-1",
        execution_generation=1,
        per_run_lock=lock,  # type: ignore[arg-type]
        job_store=job_store,  # type: ignore[arg-type]
        lease_seconds=30,
        max_execution_seconds=5.0,
    )
    wd2.started_monotonic = time.monotonic() - 6.0
    assert wd2.is_healthy() is False

    # Advisory lock drop must fail closed immediately.
    wd3 = WorkerLeaseWatchdog(
        run_id="run-wd-3",
        worker_id="w-1",
        execution_generation=1,
        per_run_lock=lock,  # type: ignore[arg-type]
        job_store=job_store,  # type: ignore[arg-type]
        lease_seconds=30,
        max_execution_seconds=120.0,
    )
    lock.healthy = False
    assert wd3.is_healthy() is False

    # DB ownership loss must fail closed immediately.
    lock.healthy = True
    wd4 = WorkerLeaseWatchdog(
        run_id="run-wd-4",
        worker_id="w-1",
        execution_generation=1,
        per_run_lock=lock,  # type: ignore[arg-type]
        job_store=job_store,  # type: ignore[arg-type]
        lease_seconds=30,
        max_execution_seconds=120.0,
    )
    job_store.raise_lost = True
    assert wd4.is_healthy() is False


def test_generation_scoped_workspace_artifact_and_docker_labels(tmp_path: Path) -> None:
    cfg = EngineConfig(
        artifacts_dir=tmp_path / "artifacts",
        workspaces_dir=tmp_path / "workspaces",
        profiles_dir=tmp_path / "profiles",
    )
    deps_gen = WorkflowDependencies(
        config=cfg,
        artifacts=None,  # type: ignore[arg-type]
        runner=DockerSandboxRunner(),
        workspace_root=cfg.workspaces_dir,
        execution_generation=3,
    )
    assert deps_gen.run_workspace_dir("run-1") == (
        cfg.workspaces_dir.resolve() / "run-1" / "attempt-3"
    )
    assert deps_gen.artifact_relpath("result.json") == "attempts/3/result.json"

    deps_legacy = WorkflowDependencies(
        config=cfg,
        artifacts=None,  # type: ignore[arg-type]
        runner=DockerSandboxRunner(),
        workspace_root=cfg.workspaces_dir,
        execution_generation=None,
    )
    assert deps_legacy.run_workspace_dir("run-1") == (cfg.workspaces_dir.resolve() / "run-1")
    assert deps_legacy.artifact_relpath("result.json") == "result.json"

    profile = RepositoryProfile(
        repository_id="sample-service",
        remote="https://gitlab.example.com/team/sample-service.git",
        base_branch="main",
        runtime_image="node@sha256:" + ("a" * 64),
        checks=[{"name": "unit", "argv": ["node", "-v"], "required": True}],
    )
    argv_gen = DockerSandboxRunner().build_docker_run_argv(
        run_id="run-1",
        role="candidate",
        container_name="orrry-run-1-g3-unit",
        image=profile.runtime_image,
        workspace_dir=tmp_path,
        command_argv=["node", "-v"],
        profile=profile,
        read_only_workspace=True,
        generation=3,
        network_name="orrry-net-run-1-g3",
    )
    assert "orrry.generation=3" in argv_gen
    name_idx = argv_gen.index("--name") + 1
    assert "-g3-" in argv_gen[name_idx]

    argv_legacy = DockerSandboxRunner().build_docker_run_argv(
        run_id="run-1",
        role="candidate",
        container_name="orrry-run-1-unit",
        image=profile.runtime_image,
        workspace_dir=tmp_path,
        command_argv=["node", "-v"],
        profile=profile,
        read_only_workspace=True,
        generation=None,
        network_name="orrry-net-run-1",
    )
    assert all(not arg.startswith("orrry.generation=") for arg in argv_legacy)


def test_legacy_start_run_rejects_active_scheduled_jobs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    profiles_dir = tmp_path / "profiles"
    profiles_dir.mkdir()
    (profiles_dir / "sample-service.yaml").write_text(
        yaml.safe_dump(
            {
                "schema_version": 1,
                "repository_id": "sample-service",
                "remote": "https://gitlab.example.com/team/sample-service.git",
                "base_branch": "main",
                "runtime_image": "node@sha256:" + ("1" * 64),
                "checks": [{"name": "unit", "argv": ["node", "--test"], "required": True}],
            }
        ),
        encoding="utf-8",
    )
    cfg = EngineConfig(
        artifacts_dir=tmp_path / "artifacts",
        workspaces_dir=tmp_path / "workspaces",
        profiles_dir=profiles_dir,
    )
    monkeypatch.setenv("ORRRY_DATABASE_DSN", "postgresql://unused:unused@localhost:5433/orrry")

    class _DummyLock:
        def __init__(self, dsn: str) -> None:
            self.dsn = dsn

        def is_healthy(self) -> bool:
            return True

        def __enter__(self) -> _DummyLock:
            return self

        def __exit__(self, *args: object) -> None:
            return None

    class _DummyConn:
        def __enter__(self) -> _DummyConn:
            return self

        def __exit__(self, *args: object) -> None:
            return None

    class _ActiveJobRepoStub:
        def __init__(self, conn: object) -> None:
            self.conn = conn

        def has_active_scheduled_jobs(self) -> bool:
            return True

        def has_scheduled_job(self, run_id: str) -> bool:
            return False

    monkeypatch.setattr("orrry.app.run_orchestrator.AdvisoryRunLock", _DummyLock)
    monkeypatch.setattr(
        "orrry.app.run_orchestrator.connect_postgres_dict_rows", lambda dsn: _DummyConn()
    )
    monkeypatch.setattr("orrry.app.run_orchestrator.PostgresRunRepository", _ActiveJobRepoStub)

    req = RunRequest(
        run_id="legacy-run-1",
        repository_id="sample-service",
        issue=IssueInput(id="BUG-1", title="Bug", description="Details"),
    )
    orch = RunOrchestrator(cfg)
    with pytest.raises(RunConflictError, match="RUNNING or RECOVERING"):
        orch.start_run(req)
    assert UsageSummary().model_calls == 0
