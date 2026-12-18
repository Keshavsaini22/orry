"""Live PostgreSQL, systemd, and Docker fault-injection tests for Milestone 3 recovery."""

from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import psycopg
import pytest
import yaml
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage
from langchain_core.outputs import ChatGeneration, ChatResult

from orrry.app import JobService, WorkerAttemptContext, WorkerSupervisor
from orrry.app.process_control import is_pid_alive, list_scope_subtree_pids
from orrry.config import EngineConfig, ModelConfig, SchedulerConfig
from orrry.domain import (
    JobStatus,
    Outcome,
    ReproductionStatus,
    RunRequest,
    RunResult,
    RunStatus,
)
from orrry.storage import (
    ArtifactStore,
    PostgresJobRepository,
    PostgresRunRepository,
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


class _FaultScriptedModel(BaseChatModel):
    handler: Any

    @property
    def _llm_type(self) -> str:
        return "fault-scripted"

    def bind_tools(self, tools: Any, **kwargs: Any) -> _FaultScriptedModel:
        return self

    def _generate(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: Any = None,
        **kwargs: Any,
    ) -> ChatResult:
        return ChatResult(generations=[ChatGeneration(message=self.handler(messages))])


class _SlowCleanupRunner(DockerSandboxRunner):
    def __init__(self, slow_run_id: str, delay_seconds: float = 3.2) -> None:
        super().__init__()
        self.slow_run_id = slow_run_id
        self.delay_seconds = delay_seconds

    def check_available(self) -> str:
        return "stub-28.3.3"

    def list_managed_containers(
        self,
        run_id: str | None = None,
        *,
        generation: int | None = None,
    ) -> list[str]:
        return []

    def list_managed_networks(
        self,
        run_id: str | None = None,
        *,
        generation: int | None = None,
    ) -> list[str]:
        return []

    def list_managed_volumes(
        self,
        run_id: str | None = None,
        *,
        generation: int | None = None,
    ) -> list[str]:
        return []

    def cleanup_orphans(
        self,
        run_id: str | None = None,
        *,
        generation: int | None = None,
    ) -> list[str]:
        if run_id == self.slow_run_id:
            time.sleep(self.delay_seconds)
        return []


class _FailingCleanupRunner(_SlowCleanupRunner):
    def __init__(self, fail_run_id: str) -> None:
        super().__init__(fail_run_id, delay_seconds=0.0)
        self.fail_run_id = fail_run_id

    def list_managed_containers(
        self,
        run_id: str | None = None,
        *,
        generation: int | None = None,
    ) -> list[str]:
        if run_id == self.fail_run_id:
            return [f"orrry-{run_id}-g{generation or 1}-stuck"]
        return []

    def cleanup_orphans(
        self,
        run_id: str | None = None,
        *,
        generation: int | None = None,
    ) -> list[str]:
        if run_id == self.fail_run_id:
            raise SandboxError(f"Simulated Docker cleanup failure for {run_id}")
        return []


def _complete_ok(ctx: WorkerAttemptContext, *, summary: str) -> RunResult:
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


def exec_setsid_escape_on_gen1_then_complete(ctx: WorkerAttemptContext) -> RunResult | None:
    """Gen 1 spawns a grandchild in a brand-new setsid() session; gen 2 completes normally."""
    markers = ctx.config.artifacts_dir / "_markers"
    markers.mkdir(parents=True, exist_ok=True)
    if ctx.execution_generation == 1:
        escaped = subprocess.Popen(["sleep", "60"], start_new_session=True)
        (markers / f"{ctx.run_id}_escaped.json").write_text(
            json.dumps(
                {
                    "worker_pid": os.getpid(),
                    "escaped_pid": escaped.pid,
                    "scope_unit": ctx.scope_unit,
                }
            ),
            encoding="utf-8",
        )
        time.sleep(60)
        return None
    return _complete_ok(ctx, summary=f"Completed after restart at gen {ctx.execution_generation}")


def exec_complete_immediately(ctx: WorkerAttemptContext) -> RunResult:
    """Simple attempt executor completing immediately."""
    return _complete_ok(ctx, summary=f"Completed at gen {ctx.execution_generation}")


def exec_write_result_then_crash_before_commit(ctx: WorkerAttemptContext) -> None:
    """Write valid result + report artifact without committing DB, then crash."""
    report_ref = ctx.artifacts.write_text(
        ctx.run_id,
        artifact_id="investigation-report",
        kind="report",
        relative_path=f"attempts/{ctx.execution_generation}/report.md",
        text="# Adopted Report\nCompleted cleanly before DB commit.\n",
    )
    rel_result = f"attempts/{ctx.execution_generation}/result.json"
    result = RunResult(
        run_id=ctx.run_id,
        issue_id=f"ISSUE-{ctx.run_id}",
        repository_id="sample-service",
        outcome=Outcome.RESEARCH_COMPLETED,
        summary="Completed work before crash prior to DB commit.",
        reproduction_status=ReproductionStatus.NOT_REPRODUCED,
        artifacts=[report_ref],
    )
    ctx.artifacts.write_json(
        ctx.run_id,
        artifact_id="run-result",
        kind="result",
        relative_path=rel_result,
        payload=result.to_json_dict(),
    )
    raise RuntimeError("Simulated crash after artifact write before terminal DB commit")


def exec_fail_after_delay(ctx: WorkerAttemptContext) -> None:
    """Fail quickly when run-slowclean-a, or stay alive cleanly when run-healthy-b."""
    if ctx.run_id == "run-slowclean-a":
        time.sleep(0.15)
        raise RuntimeError("trigger slow cleanup recovery")
    time.sleep(3.5)
    _complete_ok(ctx, summary="Healthy worker finished during slow peer recovery")


def exec_always_crash(ctx: WorkerAttemptContext) -> None:
    """Always fail attempt for retry exhaustion tests."""
    raise RuntimeError(f"Simulated persistent crash at gen {ctx.execution_generation}")


def exec_crash_once_on_gen1(ctx: WorkerAttemptContext) -> RunResult:
    """Fail once on gen 1 (pre-checkpoint), succeed cleanly on gen 2."""
    if ctx.execution_generation == 1:
        raise RuntimeError("Simulated crash before first checkpoint")
    return _complete_ok(ctx, summary="Completed fresh on gen 2")


def exec_live_worker_expired_lease(ctx: WorkerAttemptContext) -> RunResult | None:
    """Gen 1 spawns a sleeping descendant and writes marker; gen 2 completes."""
    markers = ctx.config.artifacts_dir / "_markers"
    markers.mkdir(parents=True, exist_ok=True)
    if ctx.execution_generation == 1:
        child = subprocess.Popen(["sleep", "60"])
        (markers / f"{ctx.run_id}_expired.json").write_text(
            json.dumps({"worker_pid": os.getpid(), "child_pid": child.pid}),
            encoding="utf-8",
        )
        time.sleep(60)
        return None
    return _complete_ok(ctx, summary="Replaced expired-lease worker safely")


def build_sigkill_during_review_model(config: EngineConfig) -> BaseChatModel:
    """Kill worker via SIGKILL during gen-1 review AFTER leaving dirty attempt-1 file."""
    markers = config.artifacts_dir / "_markers"
    markers.mkdir(parents=True, exist_ok=True)
    reverify_marker = markers / "review_attempt_log.txt"

    def handler(messages: list[BaseMessage]) -> AIMessage:
        first_user = str(messages[1].content) if len(messages) > 1 else ""
        if "Independently review this candidate patch" in first_user:
            cand_hash = ""
            workspace_used = ""
            for msg in messages:
                for line in str(msg.content).splitlines():
                    if line.startswith("Exact candidate_hash to include in ReviewReport: "):
                        cand_hash = line.split(": ", 1)[1].strip()
                    elif line.startswith("Repository: "):
                        workspace_used = line.strip()

            kill_flag = markers / "killed_during_review_gen1"
            if not kill_flag.is_file():
                kill_flag.write_text(workspace_used or "killed", encoding="utf-8")
                # Drop an uncheckpointed dirty file inside attempt-1 candidate workspace.
                attempt1_cand = (
                    config.workspaces_dir.resolve()
                    / "run-ckpt-reverify"
                    / "attempt-1"
                    / "candidate"
                )
                if attempt1_cand.is_dir():
                    (attempt1_cand / "DIRTY_UNCHECKPOINTED.txt").write_text(
                        "must be discarded on attempt-2 restoration\n",
                        encoding="utf-8",
                    )
                os.kill(os.getpid(), signal.SIGKILL)

            with reverify_marker.open("a", encoding="utf-8") as fh:
                fh.write(f"approved:{cand_hash}\n")
            return AIMessage(
                content="",
                usage_metadata={"input_tokens": 120, "output_tokens": 40, "total_tokens": 160},
                tool_calls=[
                    {
                        "name": "ReviewReport",
                        "args": {
                            "verdict": "APPROVED",
                            "candidate_hash": cand_hash,
                            "summary": "Verified & reviewed cleanly inside restored attempt-2.",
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
                    usage_metadata={"input_tokens": 150, "output_tokens": 50, "total_tokens": 200},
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
                usage_metadata={"input_tokens": 100, "output_tokens": 30, "total_tokens": 130},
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
                usage_metadata={"input_tokens": 110, "output_tokens": 45, "total_tokens": 155},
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
            usage_metadata={"input_tokens": 90, "output_tokens": 35, "total_tokens": 125},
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

    return _FaultScriptedModel(handler=handler)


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


def _require_systemd_scope() -> None:
    from orrry.app.process_control import detect_containment_capabilities

    caps = detect_containment_capabilities()
    if caps.containment_mode != "systemd_user_scope":
        pytest.skip(f"systemd user scope unavailable: {caps.limitations}")


def _write_profile(root: Path, *, repo_id: str = "sample-service") -> Path:
    profiles_dir = root / "profiles"
    profiles_dir.mkdir(parents=True, exist_ok=True)
    data = {
        "schema_version": 1,
        "repository_id": repo_id,
        "remote": "https://gitlab.example.com/team/sample-service.git",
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
    (profiles_dir / f"{repo_id}.yaml").write_text(yaml.safe_dump(data), encoding="utf-8")
    return profiles_dir


def _build_cfg(
    root: Path,
    profiles_dir: Path,
    *,
    scheduler: SchedulerConfig | None = None,
    model: ModelConfig | None = None,
) -> EngineConfig:
    return EngineConfig(
        artifacts_dir=root / "artifacts",
        workspaces_dir=root / "workspaces",
        profiles_dir=profiles_dir,
        skills_dir=SKILLS_DIR,
        migrations_dir=MIGRATIONS_DIR,
        scheduler=scheduler or SchedulerConfig(),
        model=model or ModelConfig(),
    )


def _submit(
    cfg: EngineConfig,
    run_id: str,
    *,
    repo_id: str = "sample-service",
    base_commit_override: str | None = None,
) -> None:
    JobService(cfg).submit(
        RunRequest(
            run_id=run_id,
            repository_id=repo_id,
            base_commit_override=base_commit_override,
            issue={
                "id": f"ISSUE-{run_id}",
                "title": f"Overbooking {run_id}",
                "description": "reserveBeds(room, 3) fails to throw when 2 beds left",
                "expected_behavior": "Throw when requestedBeds > availableBeds",
            },
        )
    )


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


def test_supervisor_sigkill_restart_systemd_kills_escaped_setsid_descendant(
    pg_dsn: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _require_systemd_scope()
    monkeypatch.setenv("ORRRY_DATABASE_DSN", pg_dsn)
    profiles_dir = _write_profile(tmp_path)
    sched = SchedulerConfig(
        concurrency=1,
        poll_interval_seconds=0.1,
        lease_seconds=12,
        heartbeat_interval_seconds=2,
        termination_grace_seconds=1,
        retry_initial_seconds=1,
        retry_cap_seconds=2,
    )
    cfg = _build_cfg(tmp_path, profiles_dir, scheduler=sched)
    _submit(pg_dsn_unused := cfg, "run-supkill-1")  # noqa: F841

    sup_script = (
        "import os\n"
        "from orrry.app import WorkerSupervisor\n"
        "from orrry.config import EngineConfig\n"
        "from tests.integration.test_recovery_fault_injection import (\n"
        "    exec_setsid_escape_on_gen1_then_complete,\n"
        ")\n"
        f"cfg = EngineConfig.model_validate_json({cfg.model_dump_json()!r})\n"
        "with WorkerSupervisor(\n"
        "    cfg, attempt_executor=exec_setsid_escape_on_gen1_then_complete\n"
        ") as s:\n"
        "    s.run_until_idle(poll_interval_seconds=0.1, timeout_seconds=30)\n"
    )
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join([str(Path.cwd()), *sys.path])
    sup1 = subprocess.Popen([sys.executable, "-c", sup_script], env=env)

    escaped_marker = cfg.artifacts_dir / "_markers" / "run-supkill-1_escaped.json"
    try:
        deadline = time.monotonic() + 12.0
        while not escaped_marker.is_file() and time.monotonic() < deadline:
            time.sleep(0.05)
        assert escaped_marker.is_file()
        info = json.loads(escaped_marker.read_text(encoding="utf-8"))
        assert is_pid_alive(info["escaped_pid"]) is True

        # Abruptly SIGKILL supervisor 1 while worker + setsid-escaped child are alive!
        os.kill(sup1.pid, signal.SIGKILL)
        sup1.wait(timeout=5.0)
        assert is_pid_alive(info["escaped_pid"]) is True

        # Supervisor 2 restarts: startup reconciliation must kill the entire scope subtree first.
        with WorkerSupervisor(
            cfg,
            attempt_executor=exec_setsid_escape_on_gen1_then_complete,
        ) as sup2:
            sup2.run_until_idle(poll_interval_seconds=0.1, timeout_seconds=20.0)

        assert is_pid_alive(info["escaped_pid"]) is False
        assert is_pid_alive(info["worker_pid"]) is False
        assert list_scope_subtree_pids(info["scope_unit"]) == []

        with connect_postgres_dict_rows(pg_dsn) as conn:
            job = PostgresJobRepository(conn).get_job("run-supkill-1")
            run = PostgresRunRepository(conn).get_run("run-supkill-1")
            assert job is not None and job.status == JobStatus.COMPLETED
            assert job.execution_generation == 2
            assert run is not None and run.result_ref == "attempts/2/result.json"
    finally:
        if sup1.poll() is None:
            sup1.kill()
            sup1.wait(timeout=2.0)


def test_process_group_only_unattended_restart_blocks_and_holds_capacity(
    pg_dsn: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ORRRY_DATABASE_DSN", pg_dsn)
    profiles_dir = _write_profile(tmp_path)
    cfg = _build_cfg(
        tmp_path,
        profiles_dir,
        scheduler=SchedulerConfig(concurrency=1, poll_interval_seconds=0.1),
    )
    _submit(cfg, "run-unsafe-block")
    _submit(cfg, "run-queued-next")

    # Claim run-unsafe-block externally to simulate an unattended crash/abandoned claim.
    with connect_postgres_dict_rows(pg_dsn) as conn:
        repo = PostgresJobRepository(conn)
        claimed = repo.claim_next_pending_job(worker_id="dead-sup-w-1", lease_seconds=60)
        assert claimed is not None and claimed.job.run_id == "run-unsafe-block"

    # Restarting in process_group_only mode MUST block unattended recovery & hold capacity.
    with WorkerSupervisor(
        cfg,
        prefer_systemd_scope=False,
        attempt_executor=exec_complete_immediately,
    ) as sup:
        sup.step()
        wait_deadline = time.monotonic() + 5.0
        while time.monotonic() < wait_deadline and "run-unsafe-block" in sup._recovering_runs:
            sup.step()
            time.sleep(0.05)

        assert "run-unsafe-block" in sup.unresolved_blocked_runs
        assert sup.occupied_capacity == 1
        sup.step()

    with connect_postgres_dict_rows(pg_dsn) as conn:
        repo = PostgresJobRepository(conn)
        blocked_job = repo.get_job("run-unsafe-block")
        pending_job = repo.get_job("run-queued-next")
        assert blocked_job is not None and blocked_job.status == JobStatus.BLOCKED
        assert "process_group_only" in (blocked_job.last_error or "")
        assert pending_job is not None and pending_job.status == JobStatus.PENDING


def test_abandoned_claim_and_expired_lease_with_live_worker_exclusion(
    pg_dsn: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _require_systemd_scope()
    monkeypatch.setenv("ORRRY_DATABASE_DSN", pg_dsn)
    profiles_dir = _write_profile(tmp_path)
    sched = SchedulerConfig(
        concurrency=1,
        poll_interval_seconds=0.1,
        lease_seconds=10,
        heartbeat_interval_seconds=2,
        termination_grace_seconds=1,
        retry_initial_seconds=1,
        retry_cap_seconds=2,
    )
    cfg = _build_cfg(tmp_path, profiles_dir, scheduler=sched)

    # Case A: abandoned claim never spawned.
    _submit(cfg, "run-abandoned-1")
    with connect_postgres_dict_rows(pg_dsn) as conn:
        PostgresJobRepository(conn).claim_next_pending_job(
            worker_id="never-spawned", lease_seconds=60
        )

    with WorkerSupervisor(cfg, attempt_executor=exec_complete_immediately) as sup:
        sup.run_until_idle(poll_interval_seconds=0.1, timeout_seconds=15.0)

    with connect_postgres_dict_rows(pg_dsn) as conn:
        job_a = PostgresJobRepository(conn).get_job("run-abandoned-1")
        assert job_a is not None and job_a.status == JobStatus.COMPLETED
        assert job_a.execution_generation == 2

    # Case B: live worker whose DB lease expires externally -> must be killed before gen 2 starts.
    _submit(cfg, "run-expired-live")
    marker = cfg.artifacts_dir / "_markers" / "run-expired-live_expired.json"
    with WorkerSupervisor(cfg, attempt_executor=exec_live_worker_expired_lease) as sup:
        sup.step()
        deadline = time.monotonic() + 8.0
        while not marker.is_file() and time.monotonic() < deadline:
            time.sleep(0.05)
        assert marker.is_file()
        pids = json.loads(marker.read_text(encoding="utf-8"))

        # Backdate DB lease so recovery treats lease as expired even before natural 10s wait.
        with connect_postgres_dict_rows(pg_dsn) as conn, conn.transaction():
            conn.execute(
                "UPDATE jobs SET lease_expires_at = clock_timestamp() - interval '5 seconds' "
                "WHERE run_id = %s",
                ("run-expired-live",),
            )
        # Drop supervisor local slot handle tracking temporarily to simulate external lease recovery
        sup.run_until_idle(poll_interval_seconds=0.1, timeout_seconds=20.0)

    assert is_pid_alive(pids["child_pid"]) is False
    assert is_pid_alive(pids["worker_pid"]) is False
    with connect_postgres_dict_rows(pg_dsn) as conn:
        job_b = PostgresJobRepository(conn).get_job("run-expired-live")
        assert job_b is not None and job_b.status == JobStatus.COMPLETED
        assert job_b.execution_generation >= 1


def test_worker_sigkill_during_review_restores_checkpoint_rebinds_and_reverifies(
    pg_dsn: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runner = _require_docker()
    _require_systemd_scope()
    monkeypatch.setenv("ORRRY_DATABASE_DSN", pg_dsn)

    TEST_WORKSPACE_ROOT.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=TEST_WORKSPACE_ROOT) as tmp_str:
        root = Path(tmp_str)
        repo_dir = root / "upstream_repo"
        shutil.copytree(FIXTURE_DIR, repo_dir)
        _git(["init", "-b", "main"], cwd=repo_dir)
        _git(["add", "."], cwd=repo_dir)
        _git(["commit", "-m", "buggy baseline"], cwd=repo_dir)
        buggy_sha = _git(["rev-parse", "HEAD"], cwd=repo_dir)

        profiles_dir = _write_profile(root, repo_id="synthetic-booking")
        sched = SchedulerConfig(
            concurrency=1,
            poll_interval_seconds=0.15,
            lease_seconds=30,
            heartbeat_interval_seconds=5,
            termination_grace_seconds=2,
            retry_initial_seconds=1,
            retry_cap_seconds=2,
        )
        priced_model = ModelConfig(
            provider="google_genai",
            model_name="gemini-3.5-flash-lite",
            max_tokens=2048,
            input_cost_per_1m_tokens=0.30,
            output_cost_per_1m_tokens=2.50,
        )
        cfg = _build_cfg(root, profiles_dir, scheduler=sched, model=priced_model)

        # Subtest A: pre-checkpoint crash restarts cleanly from resume=False on gen 2.
        _submit(
            cfg,
            "run-preckpt-1",
            repo_id="synthetic-booking",
            base_commit_override=buggy_sha,
        )
        with WorkerSupervisor(
            cfg,
            runner=runner,
            attempt_executor=exec_crash_once_on_gen1,
        ) as sup:
            sup.run_until_idle(poll_interval_seconds=0.1, timeout_seconds=15.0)
        with connect_postgres_dict_rows(pg_dsn) as conn:
            job_a = PostgresJobRepository(conn).get_job("run-preckpt-1")
            assert job_a is not None and job_a.status == JobStatus.COMPLETED
            assert job_a.execution_generation == 2

        # Subtest B: real workflow crashes via SIGKILL during review after attempt-1 verify.
        _submit(
            cfg,
            "run-ckpt-reverify",
            repo_id="synthetic-booking",
            base_commit_override=buggy_sha,
        )
        with WorkerSupervisor(
            cfg,
            runner=runner,
            allow_local_remote=True,
            remote_override=f"file://{repo_dir}",
            model_factory=build_sigkill_during_review_model,
        ) as sup:
            sup.run_until_idle(poll_interval_seconds=0.2, timeout_seconds=120.0)

        with connect_postgres_dict_rows(pg_dsn) as conn:
            job = PostgresJobRepository(conn).get_job("run-ckpt-reverify")
            run = PostgresRunRepository(conn).get_run("run-ckpt-reverify")
            assert job is not None and job.status == JobStatus.COMPLETED
            assert job.execution_generation == 2
            assert run is not None and run.status == RunStatus.COMPLETED
            assert run.outcome == Outcome.VERIFIED_CANDIDATE
            assert run.result_ref == "attempts/2/result.json"
            assert run.base_commit == buggy_sha
            assert run.usage.cost_estimation_status == "estimated"
            assert run.usage.estimated_cost_usd > 0.0
            assert run.usage.model_calls >= 6
            assert run.usage.active_seconds > 0.0

        # Attempt-2 MUST have re-run verify + review in fresh attempt-2 workspace.
        assert (
            cfg.artifacts_dir / "run-ckpt-reverify" / "attempts" / "2" / "result.json"
        ).is_file()
        assert (
            cfg.artifacts_dir
            / "run-ckpt-reverify"
            / "attempts"
            / "2"
            / "evidence"
            / "verify_attempt_1_unit.log"
        ).is_file()
        assert not (cfg.workspaces_dir / "run-ckpt-reverify" / "attempt-1").exists()
        assert not (cfg.workspaces_dir / "run-ckpt-reverify" / "attempt-2").exists()
        assert (cfg.artifacts_dir / "_markers" / "killed_during_review_gen1").is_file()
        assert (cfg.artifacts_dir / "_markers" / "review_attempt_log.txt").is_file()
        assert runner.list_managed_containers("run-ckpt-reverify") == []


def test_crash_between_artifact_and_commit_and_cancellation_wins(
    pg_dsn: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ORRRY_DATABASE_DSN", pg_dsn)
    profiles_dir = _write_profile(tmp_path)
    sched = SchedulerConfig(
        concurrency=1,
        poll_interval_seconds=0.1,
        lease_seconds=12,
        heartbeat_interval_seconds=2,
        termination_grace_seconds=1,
        retry_initial_seconds=1,
        retry_cap_seconds=2,
    )
    cfg = _build_cfg(tmp_path, profiles_dir, scheduler=sched)

    # Case A: crash after valid immutable attempts/1/result.json -> adopts without attempt 2.
    _submit(cfg, "run-adopt-1")
    with WorkerSupervisor(cfg, attempt_executor=exec_write_result_then_crash_before_commit) as sup:
        sup.run_until_idle(poll_interval_seconds=0.1, timeout_seconds=15.0)

    with connect_postgres_dict_rows(pg_dsn) as conn:
        job_a = PostgresJobRepository(conn).get_job("run-adopt-1")
        run_a = PostgresRunRepository(conn).get_run("run-adopt-1")
        assert job_a is not None and job_a.status == JobStatus.COMPLETED
        assert job_a.execution_generation == 1
        assert run_a is not None and run_a.result_ref == "attempts/1/result.json"

    # Case B: cancellation requested during recovery beats an uncommitted result.json.
    _submit(cfg, "run-cancel-beats-adopt")
    store = ArtifactStore(cfg.artifacts_dir)
    rep_ref = store.write_text(
        "run-cancel-beats-adopt",
        artifact_id="investigation-report",
        kind="report",
        relative_path="attempts/1/report.md",
        text="# Uncommitted\n",
    )
    uncommitted = RunResult(
        run_id="run-cancel-beats-adopt",
        issue_id="ISSUE-run-cancel-beats-adopt",
        repository_id="sample-service",
        outcome=Outcome.RESEARCH_COMPLETED,
        summary="Uncommitted",
        reproduction_status=ReproductionStatus.NOT_REPRODUCED,
        artifacts=[rep_ref],
    )
    store.write_json(
        "run-cancel-beats-adopt",
        artifact_id="run-result",
        kind="result",
        relative_path="attempts/1/result.json",
        payload=uncommitted.to_json_dict(),
    )
    with connect_postgres_dict_rows(pg_dsn) as conn:
        repo = PostgresJobRepository(conn)
        repo.claim_next_pending_job(worker_id="dead-w", lease_seconds=60)
        repo.mark_job_recovering(
            run_id="run-cancel-beats-adopt",
            expected_generation=1,
            expected_worker_id="dead-w",
        )
        repo.request_cancellation("run-cancel-beats-adopt")

    with WorkerSupervisor(
        cfg,
        prefer_systemd_scope=False,
        runner=_SlowCleanupRunner("none", delay_seconds=0.0),
    ) as sup:
        sup.config.scheduler.require_verified_containment_for_recovery = False
        sup.run_until_idle(poll_interval_seconds=0.1, timeout_seconds=10.0)

    with connect_postgres_dict_rows(pg_dsn) as conn:
        job_b = PostgresJobRepository(conn).get_job("run-cancel-beats-adopt")
        run_b = PostgresRunRepository(conn).get_run("run-cancel-beats-adopt")
        assert job_b is not None and job_b.status == JobStatus.CANCELLED
        assert run_b is not None and run_b.outcome == Outcome.CANCELLED


def test_slow_docker_cleanup_does_not_starve_healthy_worker_heartbeats(
    pg_dsn: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ORRRY_DATABASE_DSN", pg_dsn)
    profiles_dir = _write_profile(tmp_path)
    sched = SchedulerConfig(
        concurrency=2,
        poll_interval_seconds=0.15,
        lease_seconds=10,
        heartbeat_interval_seconds=1,
        termination_grace_seconds=1,
        retry_initial_seconds=1,
        retry_cap_seconds=2,
        max_attempts=1,
    )
    cfg = _build_cfg(tmp_path, profiles_dir, scheduler=sched)
    _submit(cfg, "run-slowclean-a")
    _submit(cfg, "run-healthy-b")

    slow_runner = _SlowCleanupRunner("run-slowclean-a", delay_seconds=3.2)
    with WorkerSupervisor(
        cfg,
        runner=slow_runner,
        attempt_executor=exec_fail_after_delay,
    ) as sup:
        summaries = sup.run_until_idle(poll_interval_seconds=0.15, timeout_seconds=25.0)

    assert sum(s.renewed_count for s in summaries) >= 2
    with connect_postgres_dict_rows(pg_dsn) as conn:
        repo = PostgresJobRepository(conn)
        job_a = repo.get_job("run-slowclean-a")
        job_b = repo.get_job("run-healthy-b")
        assert job_a is not None and job_a.status == JobStatus.FAILED
        assert job_b is not None and job_b.status == JobStatus.COMPLETED
        assert job_b.execution_generation == 1


def test_retry_exhaustion_profile_mismatch_cleanup_failure_and_artifact_pruning(
    pg_dsn: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ORRRY_DATABASE_DSN", pg_dsn)
    profiles_dir = _write_profile(tmp_path)
    sched = SchedulerConfig(
        concurrency=1,
        poll_interval_seconds=0.1,
        lease_seconds=10,
        heartbeat_interval_seconds=2,
        termination_grace_seconds=1,
        retry_initial_seconds=1,
        retry_cap_seconds=1,
        max_attempts=2,
    )
    cfg = _build_cfg(tmp_path, profiles_dir, scheduler=sched)

    # 1. Retry exhaustion after max_attempts=2 -> FAILED.
    _submit(cfg, "run-exhaust-1")
    with WorkerSupervisor(cfg, attempt_executor=exec_always_crash) as sup:
        sup.run_until_idle(poll_interval_seconds=0.1, timeout_seconds=20.0)
    with connect_postgres_dict_rows(pg_dsn) as conn:
        job_ex = PostgresJobRepository(conn).get_job("run-exhaust-1")
        assert job_ex is not None and job_ex.status == JobStatus.FAILED
        assert job_ex.execution_generation == 2

    # 2. Cleanup failure blocks job and holds slot capacity.
    _submit(cfg, "run-cleanfail-1")
    with WorkerSupervisor(
        cfg,
        runner=_FailingCleanupRunner("run-cleanfail-1"),
        attempt_executor=exec_always_crash,
    ) as sup:
        sup.step()
        wait_deadline = time.monotonic() + 8.0
        while time.monotonic() < wait_deadline and (sup._slots or sup._recovering_runs):
            sup.step()
            time.sleep(0.05)
        assert "run-cleanfail-1" in sup.unresolved_blocked_runs
        assert sup.occupied_capacity == 1
    with connect_postgres_dict_rows(pg_dsn) as conn:
        job_cf = PostgresJobRepository(conn).get_job("run-cleanfail-1")
        assert job_cf is not None and job_cf.status == JobStatus.BLOCKED

    # 3. Profile change before recovery -> BLOCKED.
    _submit(cfg, "run-profchange-1")
    with connect_postgres_dict_rows(pg_dsn) as conn:
        repo = PostgresJobRepository(conn)
        repo.claim_next_pending_job(worker_id="w-old", lease_seconds=60)
        repo.mark_job_recovering(
            run_id="run-profchange-1",
            expected_generation=1,
            expected_worker_id="w-old",
        )
    profile_file = profiles_dir / "sample-service.yaml"
    profile_file.write_text(
        profile_file.read_text(encoding="utf-8") + "\n# changed\nbase_branch: develop\n",
        encoding="utf-8",
    )
    cfg.scheduler.require_verified_containment_for_recovery = False
    with WorkerSupervisor(cfg, prefer_systemd_scope=False) as sup:
        sup.run_until_idle(poll_interval_seconds=0.1, timeout_seconds=10.0)
    with connect_postgres_dict_rows(pg_dsn) as conn:
        job_pc = PostgresJobRepository(conn).get_job("run-profchange-1")
        assert job_pc is not None and job_pc.status == JobStatus.BLOCKED

    # 4. Artifact pruning protection + concurrent submit race safety.
    store = ArtifactStore(cfg.artifacts_dir)
    for rid in ("run-exhaust-1", "run-cleanfail-1", "run-prunable-old"):
        store.write_text(
            rid,
            artifact_id="log-1",
            kind="log",
            relative_path="evidence/old.log",
            text="old\n",
        )
    old_epoch = time.time() - (60 * 86400)
    for rid in ("run-exhaust-1", "run-cleanfail-1", "run-prunable-old"):
        p = store.run_dir(rid)
        for root_dir, _, files in os.walk(p):
            for fname in files:
                os.utime(Path(root_dir) / fname, (old_epoch, old_epoch))
            os.utime(root_dir, (old_epoch, old_epoch))

    # Concurrent submission of run-concurrent-sub while pruning runs repeatedly.
    def _do_submit(_: int) -> None:
        _submit(cfg, "run-concurrent-sub")

    def _do_prune(_: int) -> list[str]:
        return JobService(cfg).prune_artifacts(older_than_days=30, dry_run=False)

    with ThreadPoolExecutor(max_workers=2) as pool:
        f_sub = pool.submit(_do_submit, 0)
        f_prune = pool.submit(_do_prune, 0)
        f_sub.result()
        pruned = f_prune.result()

    # run-prunable-old (no DB lifecycle/checkpoint ref) is pruned; DB-protected runs remain!
    assert "run-prunable-old" in pruned
    assert not (cfg.artifacts_dir / "run-prunable-old").exists()
    assert (cfg.artifacts_dir / "run-cleanfail-1").exists()
    assert (cfg.artifacts_dir / "run-exhaust-1").exists()
