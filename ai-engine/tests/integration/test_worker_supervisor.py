"""Integration tests for Milestone 2 WorkerSupervisor, spawn workers, leases, and isolation."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any

import psycopg
import pytest
import yaml
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage
from langchain_core.outputs import ChatGeneration, ChatResult

from orrry.app import JobService, RunOrchestrator, WorkerAttemptContext, WorkerSupervisor
from orrry.app.process_control import is_pid_alive, process_group_exists
from orrry.config import EngineConfig, SchedulerConfig, load_repository_profile
from orrry.domain import (
    JobStatus,
    Outcome,
    ReproductionStatus,
    RunRequest,
    RunResult,
    RunStatus,
)
from orrry.storage import (
    AdvisoryRunLock,
    PostgresJobRepository,
    PostgresRunRepository,
    RunConflictError,
    RunLockError,
    connect_postgres_dict_rows,
    setup_database,
)
from orrry.workspace import DockerSandboxRunner, SandboxError

FIXTURE_DIR = Path(__file__).resolve().parents[1] / "fixtures" / "synthetic_booking"
SKILLS_DIR = Path(__file__).resolve().parents[2] / "skills"
MIGRATIONS_DIR = Path(__file__).resolve().parents[2] / "migrations"
TEST_WORKSPACE_ROOT = Path(__file__).resolve().parents[2] / "var" / "test_workspaces"
DEFAULT_TEST_DSN = "postgresql://orrry:orrry_local_dev@localhost:5433/orrry"
PINNED_NODE_IMAGE = "node@sha256:1314fb30ec37592d5845e5a160d522c0e680972aa534549940b8d73bde88481a"


class _SpawnScriptedModel(BaseChatModel):
    handler: Any

    @property
    def _llm_type(self) -> str:
        return "spawn-scripted"

    def bind_tools(self, tools: Any, **kwargs: Any) -> _SpawnScriptedModel:
        return self

    def _generate(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: Any = None,
        **kwargs: Any,
    ) -> ChatResult:
        return ChatResult(generations=[ChatGeneration(message=self.handler(messages))])


def _booking_handler(messages: list[BaseMessage]) -> AIMessage:
    first_user = str(messages[1].content) if len(messages) > 1 else ""
    if "Independently review this candidate patch" in first_user:
        cand_hash = ""
        for msg in messages:
            for line in str(msg.content).splitlines():
                if line.startswith("Exact candidate_hash to include in ReviewReport: "):
                    cand_hash = line.split(": ", 1)[1].strip()
        return AIMessage(
            content="",
            tool_calls=[
                {
                    "name": "ReviewReport",
                    "args": {
                        "verdict": "APPROVED",
                        "candidate_hash": cand_hash,
                        "summary": "Approved synthetic booking guard fix.",
                        "findings": [],
                    },
                    "id": "rev-ok",
                }
            ],
        )

    if "Implement the smallest safe fix" in first_user:
        if len(messages) == 2:
            return AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "apply_patch",
                        "args": {
                            "relative_path": "src/booking.ts",
                            "old_text": "if (room.availableBeds <= 0)",
                            "new_text": "if (room.availableBeds < requestedBeds)",
                        },
                        "id": "fix-patch",
                    }
                ],
            )
        return AIMessage(
            content="",
            tool_calls=[
                {
                    "name": "ImplementationOutput",
                    "args": {
                        "plan_summary": "Enforce availableBeds >= requestedBeds",
                        "change_summary": "Updated guard in src/booking.ts",
                        "modified_files": ["src/booking.ts"],
                    },
                    "id": "fix-done",
                }
            ],
        )

    if len(messages) == 2:
        repro_code = (
            'import assert from "node:assert/strict";\n'
            'import test from "node:test";\n'
            'import { reserveBeds } from "../src/booking.ts";\n'
            'test("repro overbooking", () => {\n'
            '  assert.throws(() => reserveBeds({ id: "r1", availableBeds: 2 }, 3));\n'
            "});\n"
        )
        return AIMessage(
            content="",
            tool_calls=[
                {
                    "name": "write_reproduction",
                    "args": {
                        "relative_path": "tests/repro.test.ts",
                        "content": repro_code,
                    },
                    "id": "inv-write",
                }
            ],
        )

    return AIMessage(
        content="",
        tool_calls=[
            {
                "name": "InvestigationOutput",
                "args": {
                    "summary": "Reproduced overbooking on pinned baseline.",
                    "confirmed_facts": ["src/booking.ts checks <= 0"],
                    "root_cause": "Missing < requestedBeds check",
                    "reproduction_test_path": "tests/repro.test.ts",
                },
                "id": "inv-out",
            }
        ],
    )


def build_booking_scripted_model(config: EngineConfig) -> BaseChatModel:
    """Top-level picklable scripted model factory for spawn workers."""
    return _SpawnScriptedModel(handler=_booking_handler)


def _complete_synthetic_attempt(
    ctx: WorkerAttemptContext,
    *,
    summary: str,
) -> RunResult:
    rel_result = f"attempts/{ctx.execution_generation}/result.json"
    result = RunResult(
        run_id=ctx.run_id,
        issue_id=f"ISSUE-{ctx.run_id}",
        repository_id="sample-service",
        outcome=Outcome.RESEARCH_COMPLETED,
        summary=summary,
        reproduction_status=ReproductionStatus.NOT_REPRODUCED,
    )
    ctx.artifacts.write_json(
        ctx.run_id,
        artifact_id="run-result",
        kind="result",
        relative_path=rel_result,
        payload=result.to_json_dict(),
    )
    ctx.job_store.complete_job_from_owner(
        result=result,
        result_ref=rel_result,
        worker_id=ctx.worker_id,
        expected_generation=ctx.execution_generation,
    )
    return result


def executor_capacity_and_isolation(ctx: WorkerAttemptContext) -> RunResult:
    """Verify PID/PGID, distinct DB backends, and post-commit slot hold."""
    markers_dir = ctx.config.artifacts_dir / "_markers"
    markers_dir.mkdir(parents=True, exist_ok=True)
    active_file = markers_dir / f"active_{ctx.run_id}.json"

    own_backend = ctx.watchdog.job_store._conn.execute("SELECT pg_backend_pid() AS p").fetchone()[
        "p"
    ]
    work_backend = ctx.job_store._conn.execute("SELECT pg_backend_pid() AS p").fetchone()["p"]
    assert own_backend != work_backend
    assert os.getpgid(0) == os.getpid()
    assert ctx.pgid == os.getpid()
    assert ctx.watchdog.is_healthy() is True

    active_file.write_text(
        json.dumps(
            {
                "run_id": ctx.run_id,
                "pid": os.getpid(),
                "pgid": ctx.pgid,
                "own_backend": own_backend,
                "work_backend": work_backend,
            }
        ),
        encoding="utf-8",
    )

    try:
        # Hold briefly to ensure overlapping concurrent slots stay observable.
        time.sleep(0.25)
        result = _complete_synthetic_attempt(ctx, summary=f"Completed {ctx.run_id}")
        if ctx.run_id == "run-cap-1":
            # Signal supervisor test that DB is COMPLETED while process intentionally stays alive.
            (markers_dir / "cap1_post_commit_alive").write_text("1", encoding="utf-8")
            time.sleep(0.6)
        return result
    finally:
        active_file.unlink(missing_ok=True)


def executor_lease_renewal(ctx: WorkerAttemptContext) -> RunResult:
    """Top-level spawn executor staying alive across >=1 heartbeat interval."""
    time.sleep(2.4)
    assert ctx.watchdog.is_healthy() is True
    return _complete_synthetic_attempt(ctx, summary="Completed after lease renewals")


def executor_hung_sleep_with_child(ctx: WorkerAttemptContext) -> None:
    """Top-level spawn executor simulating a hung worker that spawned a descendant process."""
    child = subprocess.Popen(["sleep", "30"])
    markers_dir = ctx.config.artifacts_dir / "_markers"
    markers_dir.mkdir(parents=True, exist_ok=True)
    (markers_dir / f"{ctx.run_id}_pids.json").write_text(
        json.dumps({"worker_pid": os.getpid(), "pgid": ctx.pgid, "child_pid": child.pid}),
        encoding="utf-8",
    )
    time.sleep(30)


def _get_test_dsn() -> str:
    dsn = os.environ.get("ORRRY_TEST_DATABASE_DSN", DEFAULT_TEST_DSN)
    try:
        with psycopg.connect(dsn, connect_timeout=2) as conn:
            conn.execute("SELECT 1")
    except psycopg.Error as exc:
        pytest.skip(f"PostgreSQL integration database unavailable ({dsn}): {exc}")
    return dsn


@pytest.fixture
def pg_dsn() -> str:
    dsn = _get_test_dsn()
    with connect_postgres_dict_rows(dsn) as conn, conn.transaction():
        conn.execute(
            "DROP TABLE IF EXISTS jobs, runs, schema_migrations, "
            "checkpoints, checkpoint_blobs, checkpoint_writes, checkpoint_migrations CASCADE"
        )
    setup_database(dsn, MIGRATIONS_DIR)
    return dsn


def _require_docker() -> DockerSandboxRunner:
    runner = DockerSandboxRunner()
    try:
        runner.check_available()
    except SandboxError as exc:
        pytest.skip(f"Docker unavailable: {exc}")
    runner.cleanup_orphans()
    return runner


def _write_sample_profile(
    root: Path,
    *,
    repo_id: str = "sample-service",
    remote: str = "https://gitlab.example.com/team/sample-service.git",
) -> Path:
    profiles_dir = root / "profiles"
    profiles_dir.mkdir(parents=True, exist_ok=True)
    profile_data = {
        "schema_version": 1,
        "repository_id": repo_id,
        "remote": remote,
        "base_branch": "main",
        "runtime_image": PINNED_NODE_IMAGE,
        "checks": [
            {
                "name": "unit",
                "argv": ["node", "--test", "tests/unit.test.ts"],
                "required": True,
                "timeout_seconds": 30,
            }
        ],
        "reproduction_runner": ["node", "--test"],
        "skills": ["common/testing"],
        "allowed_write_paths": ["src", "tests"],
    }
    (profiles_dir / f"{repo_id}.yaml").write_text(yaml.safe_dump(profile_data), encoding="utf-8")
    return profiles_dir


def _build_config(
    root: Path,
    profiles_dir: Path,
    *,
    scheduler: SchedulerConfig | None = None,
) -> EngineConfig:
    return EngineConfig(
        artifacts_dir=root / "artifacts",
        workspaces_dir=root / "workspaces",
        profiles_dir=profiles_dir,
        skills_dir=SKILLS_DIR,
        migrations_dir=MIGRATIONS_DIR,
        scheduler=scheduler or SchedulerConfig(),
    )


def _submit_job(
    dsn: str,
    cfg: EngineConfig,
    run_id: str,
    *,
    repo_id: str = "sample-service",
    base_commit_override: str | None = None,
) -> None:
    svc = JobService(cfg)
    req = RunRequest(
        run_id=run_id,
        repository_id=repo_id,
        base_commit_override=base_commit_override,
        issue={
            "id": f"ISSUE-{run_id}",
            "title": f"Overbooking {run_id}",
            "description": "reserveBeds(room, 3) succeeds when 2 beds left",
            "expected_behavior": "Throw when requestedBeds > availableBeds",
        },
    )
    svc.submit(req)


def _git(args: list[str], cwd: Path) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=cwd,
        env={
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "GIT_AUTHOR_NAME": "Test",
            "GIT_AUTHOR_EMAIL": "test@example.com",
            "GIT_COMMITTER_NAME": "Test",
            "GIT_COMMITTER_EMAIL": "test@example.com",
        },
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def test_singleton_supervisor_exclusion_and_legacy_guard(
    pg_dsn: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ORRRY_DATABASE_DSN", pg_dsn)
    profiles_dir = _write_sample_profile(tmp_path)
    cfg = _build_config(tmp_path, profiles_dir)

    sup_a = WorkerSupervisor(cfg)
    sup_b = WorkerSupervisor(cfg)

    with sup_a:
        with pytest.raises(RunLockError, match="supervisor"):
            sup_b.start()

        # Legacy start_run and resume_run must fail closed while supervisor is active.
        orch = RunOrchestrator(cfg)
        req = RunRequest(
            run_id="legacy-blocked-1",
            repository_id="sample-service",
            issue={"id": "BUG-1", "title": "Bug", "description": "Details"},
        )
        with pytest.raises(RunConflictError, match="WorkerSupervisor"):
            orch.start_run(req)
        with pytest.raises(RunConflictError, match="WorkerSupervisor"):
            orch.resume_run("legacy-blocked-1")

    # After sup_a exits cleanly, sup_b can acquire singleton supervisor lock.
    with sup_b:
        summary = sup_b.step()
        assert summary.active_slots == 0
        assert summary.lock_lost is False


def test_per_run_advisory_locks_isolate_runs(pg_dsn: str) -> None:
    lock_a1 = AdvisoryRunLock.for_run(pg_dsn, "run-lock-a")
    lock_b = AdvisoryRunLock.for_run(pg_dsn, "run-lock-b")
    lock_a2 = AdvisoryRunLock.for_run(pg_dsn, "run-lock-a")

    with lock_a1, lock_b:
        assert lock_a1.is_healthy() is True
        assert lock_b.is_healthy() is True
        with pytest.raises(RunLockError, match="run-lock-a"):
            lock_a2.acquire()


def test_capacity_limit_independent_db_connections_and_post_terminal_slot_hold(
    pg_dsn: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ORRRY_DATABASE_DSN", pg_dsn)
    profiles_dir = _write_sample_profile(tmp_path)
    sched = SchedulerConfig(
        concurrency=2,
        poll_interval_seconds=0.1,
        lease_seconds=15,
        heartbeat_interval_seconds=2,
        termination_grace_seconds=2,
    )
    cfg = _build_config(tmp_path, profiles_dir, scheduler=sched)

    for idx in range(1, 6):
        _submit_job(pg_dsn, cfg, f"run-cap-{idx}")

    markers_dir = cfg.artifacts_dir / "_markers"
    saw_post_commit_slot_hold = False
    max_observed_slots = 0
    seen_backend_pids: set[int] = set()

    with WorkerSupervisor(
        cfg,
        attempt_executor=executor_capacity_and_isolation,
    ) as sup:
        sup_dispatch_pid = sup._dispatch_conn.execute("SELECT pg_backend_pid() AS p").fetchone()[
            "p"
        ]  # type: ignore[union-attr]
        sup_hb_pid = sup._heartbeat_conn.execute("SELECT pg_backend_pid() AS p").fetchone()["p"]  # type: ignore[union-attr]
        assert sup_dispatch_pid != sup_hb_pid

        deadline = time.monotonic() + 30.0
        while time.monotonic() < deadline:
            summary = sup.step()
            max_observed_slots = max(max_observed_slots, summary.active_slots)
            assert summary.active_slots <= 2

            if markers_dir.is_dir():
                active_files = list(markers_dir.glob("active_*.json"))
                assert len(active_files) <= 2
                for f in active_files:
                    try:
                        data = json.loads(f.read_text(encoding="utf-8"))
                        seen_backend_pids.add(data["own_backend"])
                        seen_backend_pids.add(data["work_backend"])
                        assert sup_dispatch_pid not in (data["own_backend"], data["work_backend"])
                        assert sup_hb_pid not in (data["own_backend"], data["work_backend"])
                    except (FileNotFoundError, json.JSONDecodeError):
                        pass

            if (
                markers_dir / "cap1_post_commit_alive"
            ).is_file() and "run-cap-1" in sup.active_slots:
                handle = sup.active_slots["run-cap-1"]
                if handle.process.is_alive():
                    with connect_postgres_dict_rows(pg_dsn) as conn:
                        job = PostgresJobRepository(conn).get_job("run-cap-1")
                    if job is not None and job.status == JobStatus.COMPLETED:
                        # DB became COMPLETED while process stayed alive -> slot stays held!
                        saw_post_commit_slot_hold = True
                        assert len(sup.active_slots) <= 2

            if summary.active_slots == 0 and summary.claimed_count == 0:
                break
            time.sleep(0.05)

    assert max_observed_slots == 2
    assert saw_post_commit_slot_hold is True
    assert len(seen_backend_pids) >= 4

    with connect_postgres_dict_rows(pg_dsn) as conn:
        repo = PostgresJobRepository(conn)
        run_repo = PostgresRunRepository(conn)
        for idx in range(1, 6):
            rid = f"run-cap-{idx}"
            job = repo.get_job(rid)
            run = run_repo.get_run(rid)
            assert job is not None and job.status == JobStatus.COMPLETED
            assert job.execution_generation == 1
            assert run is not None and run.status == RunStatus.COMPLETED
            assert run.result_ref == "attempts/1/result.json"


def test_lease_renewal_and_hung_operation_deadline(
    pg_dsn: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ORRRY_DATABASE_DSN", pg_dsn)
    profiles_dir = _write_sample_profile(tmp_path)
    sched = SchedulerConfig(
        concurrency=1,
        poll_interval_seconds=0.1,
        lease_seconds=10,
        heartbeat_interval_seconds=1,
        termination_grace_seconds=1,
    )
    cfg = _build_config(tmp_path, profiles_dir, scheduler=sched)

    # Part A: lease renewal keeps long worker alive and advances heartbeat_at.
    _submit_job(pg_dsn, cfg, "run-renew-1")
    with WorkerSupervisor(cfg, attempt_executor=executor_lease_renewal) as sup:
        summaries = sup.run_until_idle(poll_interval_seconds=0.15, timeout_seconds=20.0)
    assert sum(s.renewed_count for s in summaries) >= 1
    with connect_postgres_dict_rows(pg_dsn) as conn:
        job = PostgresJobRepository(conn).get_job("run-renew-1")
        assert job is not None and job.status == JobStatus.COMPLETED
        assert job.heartbeat_at is not None

    # Part B: hung operation triggers supervisor execution deadline -> FAILED (max_attempts=1).
    hung_sched = SchedulerConfig(
        concurrency=1,
        poll_interval_seconds=0.1,
        lease_seconds=10,
        heartbeat_interval_seconds=1,
        termination_grace_seconds=1,
        max_attempts=1,
    )
    hung_cfg = _build_config(tmp_path, profiles_dir, scheduler=hung_sched)
    _submit_job(pg_dsn, hung_cfg, "run-hung-1")
    with WorkerSupervisor(
        hung_cfg,
        max_execution_seconds=1.1,
        attempt_executor=executor_hung_sleep_with_child,
    ) as sup:
        t0 = time.monotonic()
        sup.run_until_idle(poll_interval_seconds=0.1, timeout_seconds=15.0)
        elapsed = time.monotonic() - t0
    assert elapsed < 6.0

    pids = json.loads(
        (hung_cfg.artifacts_dir / "_markers" / "run-hung-1_pids.json").read_text(encoding="utf-8")
    )
    assert process_group_exists(pids["pgid"]) is False
    assert is_pid_alive(pids["child_pid"]) is False

    with connect_postgres_dict_rows(pg_dsn) as conn:
        job = PostgresJobRepository(conn).get_job("run-hung-1")
        run = PostgresRunRepository(conn).get_run("run-hung-1")
        assert job is not None and job.status == JobStatus.FAILED
        assert run is not None and run.status == RunStatus.FAILED


def test_cancellation_and_stale_ownership_terminate_worker_and_descendants(
    pg_dsn: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ORRRY_DATABASE_DSN", pg_dsn)
    profiles_dir = _write_sample_profile(tmp_path)
    sched = SchedulerConfig(
        concurrency=1,
        poll_interval_seconds=0.1,
        lease_seconds=12,
        heartbeat_interval_seconds=2,
        termination_grace_seconds=1,
    )
    cfg = _build_config(tmp_path, profiles_dir, scheduler=sched)

    # Case 1: cancellation requested while running.
    _submit_job(pg_dsn, cfg, "run-cancel-live")
    marker = cfg.artifacts_dir / "_markers" / "run-cancel-live_pids.json"
    with WorkerSupervisor(cfg, attempt_executor=executor_hung_sleep_with_child) as sup:
        sup.step()
        deadline = time.monotonic() + 8.0
        while not marker.is_file() and time.monotonic() < deadline:
            time.sleep(0.05)
        assert marker.is_file()

        JobService(cfg).request_cancel("run-cancel-live")
        summary = sup.step()
        assert summary.terminated_count == 1
        assert summary.active_slots == 0
        sup.run_until_idle(poll_interval_seconds=0.05, timeout_seconds=10.0)

    pids = json.loads(marker.read_text(encoding="utf-8"))
    assert process_group_exists(pids["pgid"]) is False
    assert is_pid_alive(pids["child_pid"]) is False
    with connect_postgres_dict_rows(pg_dsn) as conn:
        job = PostgresJobRepository(conn).get_job("run-cancel-live")
        assert job is not None and job.status == JobStatus.CANCELLED

    # Case 2: stale ownership (generation bumped in DB externally).
    _submit_job(pg_dsn, cfg, "run-stale-live")
    marker2 = cfg.artifacts_dir / "_markers" / "run-stale-live_pids.json"
    with WorkerSupervisor(cfg, attempt_executor=executor_hung_sleep_with_child) as sup:
        sup.step()
        deadline = time.monotonic() + 8.0
        while not marker2.is_file() and time.monotonic() < deadline:
            time.sleep(0.05)
        assert marker2.is_file()

        with connect_postgres_dict_rows(pg_dsn) as conn, conn.transaction():
            conn.execute(
                "UPDATE jobs SET execution_generation = 99, worker_id = 'other-owner' "
                "WHERE run_id = %s",
                ("run-stale-live",),
            )
        summary = sup.step()
        assert summary.terminated_count == 1
        assert summary.active_slots == 0

    pids2 = json.loads(marker2.read_text(encoding="utf-8"))
    assert process_group_exists(pids2["pgid"]) is False
    assert is_pid_alive(pids2["child_pid"]) is False


def test_db_connectivity_loss_stops_dispatch_and_respects_remaining_safe_lease(
    pg_dsn: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ORRRY_DATABASE_DSN", pg_dsn)
    profiles_dir = _write_sample_profile(tmp_path)
    sched = SchedulerConfig(
        concurrency=1,
        poll_interval_seconds=0.1,
        lease_seconds=10,
        heartbeat_interval_seconds=2,
        termination_grace_seconds=8,
    )
    cfg = _build_config(tmp_path, profiles_dir, scheduler=sched)
    _submit_job(pg_dsn, cfg, "run-dbloss-1")
    _submit_job(pg_dsn, cfg, "run-dbloss-2")
    marker = cfg.artifacts_dir / "_markers" / "run-dbloss-1_pids.json"

    with WorkerSupervisor(cfg, attempt_executor=executor_hung_sleep_with_child) as sup:
        sup.step()
        deadline = time.monotonic() + 8.0
        while not marker.is_file() and time.monotonic() < deadline:
            time.sleep(0.05)
        assert marker.is_file()

        # Simulate ~0.9s remaining safe lease so bounded grace must be ~0.9s instead of full 8s.
        handle = sup._slots["run-dbloss-1"]
        handle.last_confirmed_lease_monotonic = time.monotonic() - 9.1

        # Drop DB connectivity on the supervisor connection.
        sup._heartbeat_conn.close()  # type: ignore[union-attr]
        t0 = time.monotonic()
        summary = sup.step()
        elapsed = time.monotonic() - t0

        assert summary.connectivity_lost is True
        assert summary.claimed_count == 0
        assert summary.active_slots == 0
        assert elapsed < 3.5

    pids = json.loads(marker.read_text(encoding="utf-8"))
    assert process_group_exists(pids["pgid"]) is False
    assert is_pid_alive(pids["child_pid"]) is False

    # Pending second job must never have been dispatched after DB outage.
    with connect_postgres_dict_rows(pg_dsn) as conn:
        job2 = PostgresJobRepository(conn).get_job("run-dbloss-2")
        assert job2 is not None and job2.status == JobStatus.PENDING


def test_concurrent_same_repo_workers_with_real_docker_and_generation_isolation(
    pg_dsn: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runner = _require_docker()
    monkeypatch.setenv("ORRRY_DATABASE_DSN", pg_dsn)

    # First verify generation-scoped Docker orphan checks never cross-interfere between siblings.
    net_a = runner.create_internal_network("run-iso-a", generation=1)
    cid_proc = subprocess.run(
        [
            "docker",
            "run",
            "-d",
            "--rm",
            "--network",
            net_a,
            "--label",
            "orrry.managed=true",
            "--label",
            "orrry.run_id=run-iso-a",
            "--label",
            "orrry.generation=1",
            PINNED_NODE_IMAGE,
            "sleep",
            "30",
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    container_id = cid_proc.stdout.strip()
    try:
        runner.verify_no_orphans("run-iso-b", generation=1)
        runner.verify_no_orphans("run-iso-a", generation=2)
        runner.cleanup_orphans("run-iso-b", generation=1)
        assert runner.list_managed_containers("run-iso-a", generation=1) != []
    finally:
        subprocess.run(["docker", "rm", "-f", container_id], capture_output=True, check=False)
        runner.cleanup_orphans("run-iso-a", generation=1)

    # Now execute two real concurrent RunOrchestrator workflows against the SAME repository.
    TEST_WORKSPACE_ROOT.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=TEST_WORKSPACE_ROOT) as tmp_str:
        root = Path(tmp_str)
        repo_dir = root / "upstream_repo"
        shutil.copytree(FIXTURE_DIR, repo_dir)
        _git(["init", "-b", "main"], cwd=repo_dir)
        _git(["add", "."], cwd=repo_dir)
        _git(["commit", "-m", "buggy baseline"], cwd=repo_dir)
        buggy_sha = _git(["rev-parse", "HEAD"], cwd=repo_dir)

        profiles_dir = _write_sample_profile(
            root,
            repo_id="synthetic-booking",
            remote="https://gitlab.example.com/team/synthetic-booking.git",
        )
        load_repository_profile(profiles_dir, "synthetic-booking")

        sched = SchedulerConfig(
            concurrency=2,
            poll_interval_seconds=0.2,
            lease_seconds=30,
            heartbeat_interval_seconds=5,
            termination_grace_seconds=5,
        )
        cfg = _build_config(root, profiles_dir, scheduler=sched)
        _submit_job(
            pg_dsn,
            cfg,
            "run-docker-sib-1",
            repo_id="synthetic-booking",
            base_commit_override=buggy_sha,
        )
        _submit_job(
            pg_dsn,
            cfg,
            "run-docker-sib-2",
            repo_id="synthetic-booking",
            base_commit_override=buggy_sha,
        )

        with WorkerSupervisor(
            cfg,
            runner=runner,
            allow_local_remote=True,
            remote_override=f"file://{repo_dir}",
            model_factory=build_booking_scripted_model,
        ) as sup:
            sup.run_until_idle(poll_interval_seconds=0.2, timeout_seconds=120.0)

        with connect_postgres_dict_rows(pg_dsn) as conn:
            job_repo = PostgresJobRepository(conn)
            run_repo = PostgresRunRepository(conn)
            for rid in ("run-docker-sib-1", "run-docker-sib-2"):
                job = job_repo.get_job(rid)
                run = run_repo.get_run(rid)
                assert job is not None and job.status == JobStatus.COMPLETED
                assert job.execution_generation == 1
                assert run is not None and run.status == RunStatus.COMPLETED
                assert run.outcome == Outcome.VERIFIED_CANDIDATE
                assert run.result_ref == "attempts/1/result.json"
                assert (cfg.artifacts_dir / rid / "attempts" / "1" / "result.json").is_file()
                assert (cfg.artifacts_dir / rid / "attempts" / "1" / "report.md").is_file()
                assert not (cfg.workspaces_dir / rid / "attempt-1").exists()
                assert runner.list_managed_containers(rid) == []
