"""Live integration tests for Docker Compose sandbox isolation, lifecycle, and recovery."""

from __future__ import annotations

import copy
import os
import shutil
import subprocess
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import psycopg
import pytest
import yaml
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langgraph.checkpoint.memory import InMemorySaver

from orrry.app import JobService, WorkerSupervisor
from orrry.config import (
    BudgetConfig,
    ComposeProfileConfig,
    ComposeReadinessCheck,
    EngineConfig,
    RepositoryProfile,
    SchedulerConfig,
)
from orrry.domain import JobRecord, JobStatus, Outcome, RunRequest, RunStatus
from orrry.storage import (
    ArtifactStore,
    PostgresJobRepository,
    PostgresRunRepository,
    connect_postgres_dict_rows,
    setup_database,
)
from orrry.workflow import WorkflowDependencies, run_bugfix_workflow
from orrry.workspace import (
    ComposeSandboxRunner,
    DockerSandboxRunner,
    SandboxError,
    SandboxSecurityError,
    clone_and_pin_snapshot,
    copy_snapshot_to_writable_workspace,
    remove_tree_force,
)

FIXTURE_DIR = Path(__file__).resolve().parents[1] / "fixtures" / "synthetic_compose_app"
TEST_WORKSPACE_ROOT = Path(__file__).resolve().parents[2] / "var" / "test_workspaces"
PINNED_NODE = "node@sha256:1314fb30ec37592d5845e5a160d522c0e680972aa534549940b8d73bde88481a"

REPRO_TEST_JS = """import assert from "node:assert/strict";
import test from "node:test";
import { reserveSeats } from "../src/booking.mjs";
import { getPgConfigFromEnv } from "../src/pg_client.mjs";

test("reserveSeats rejects overbooking when requested > available", async () => {
  const cfg = getPgConfigFromEnv();
  await assert.rejects(() => reserveSeats(cfg, 1, 5), /sold out|insufficient/i);
});
"""


def _git(args: list[str], cwd: Path) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=cwd,
        env={
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "GIT_AUTHOR_NAME": "Orrry Compose Test",
            "GIT_AUTHOR_EMAIL": "compose@example.com",
            "GIT_COMMITTER_NAME": "Orrry Compose Test",
            "GIT_COMMITTER_EMAIL": "compose@example.com",
        },
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _create_compose_repo(parent: Path) -> Path:
    repo = parent / "repo"
    shutil.copytree(FIXTURE_DIR, repo)
    _git(["init", "-b", "main"], repo)
    _git(["add", "."], repo)
    _git(["commit", "-m", "initial synthetic compose booking service"], repo)
    return repo


def _compose_profile(
    *,
    readiness_timeout: int = 45,
    readiness_cmd: list[str] | None = None,
) -> RepositoryProfile:
    cmd = readiness_cmd or ["pg_isready", "-h", "127.0.0.1", "-U", "postgres", "-d", "app"]
    return RepositoryProfile(
        repository_id="synthetic-compose-booking",
        remote="https://gitlab.example.com/team/synthetic-compose-booking.git",
        base_branch="main",
        runtime_image=PINNED_NODE,
        checks=[
            {
                "name": "unit",
                "argv": ["node", "--test", "tests/unit.test.mjs"],
                "required": True,
                "timeout_seconds": 60,
            }
        ],
        reproduction_runner=["node", "--test"],
        allowed_write_paths=["src", "tests"],
        sandbox_mode="compose",
        compose=ComposeProfileConfig(
            compose_file="docker-compose.orrry.yml",
            application_service="app",
            env_template=".env.orrry.example",
            env_overrides={"NODE_ENV": "test"},
            readiness_checks=[
                ComposeReadinessCheck(
                    service="db",
                    command=cmd,
                    timeout_seconds=readiness_timeout,
                    interval_seconds=0.5,
                )
            ],
            migration_commands=[["node", "scripts/migrate.mjs"]],
            seed_commands=[["node", "scripts/seed.mjs"]],
        ),
    )


def _require_compose_live() -> ComposeSandboxRunner:
    runner = ComposeSandboxRunner()
    try:
        runner.check_available()
    except SandboxError as exc:
        pytest.skip(f"Docker/Compose daemon unavailable: {exc}")
    return runner


class _ComposeScriptedModel(BaseChatModel):
    handler: Any

    @property
    def _llm_type(self) -> str:
        return "compose-scripted"

    def bind_tools(self, tools: Any, **kwargs: Any) -> _ComposeScriptedModel:
        return self

    def _generate(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: Any = None,
        **kwargs: Any,
    ) -> ChatResult:
        return ChatResult(generations=[ChatGeneration(message=self.handler(messages))])


def test_compose_concurrent_same_repo_isolation_and_egress() -> None:
    _require_compose_live()
    TEST_WORKSPACE_ROOT.mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix="compose_conc_", dir=TEST_WORKSPACE_ROOT))
    repo = _create_compose_repo(work)
    profile = _compose_profile()
    artifacts_dir = work / "artifacts"
    runner = ComposeSandboxRunner(artifacts_root=artifacts_dir)

    try:
        snap_a = clone_and_pin_snapshot(
            repository_id=profile.repository_id,
            remote=f"file://{repo}",
            base_branch="main",
            dest_dir=work / "run-conc-a",
            allow_local_remote=True,
            hide_future_commits=True,
        )
        ws_a = copy_snapshot_to_writable_workspace(snap_a, work / "run-conc-a" / "candidate")
        snap_b = clone_and_pin_snapshot(
            repository_id=profile.repository_id,
            remote=f"file://{repo}",
            base_branch="main",
            dest_dir=work / "run-conc-b",
            allow_local_remote=True,
            hide_future_commits=True,
        )
        ws_b = copy_snapshot_to_writable_workspace(snap_b, work / "run-conc-b" / "candidate")

        stack_a = runner.prepare_stack(
            run_id="run-conc-a",
            generation=1,
            role="candidate",
            workspace_dir=ws_a,
            runtime_dir=work / "rt-a",
            profile=profile,
            trusted_compose_roots=[snap_a.baseline_dir],
        )
        stack_b = runner.prepare_stack(
            run_id="run-conc-b",
            generation=1,
            role="candidate",
            workspace_dir=ws_b,
            runtime_dir=work / "rt-b",
            profile=profile,
            trusted_compose_roots=[snap_b.baseline_dir],
        )
        assert stack_a.project_name != stack_b.project_name

        # Boot both stacks against the SAME git repository concurrently!
        barrier = threading.Barrier(2)

        def _boot(st: Any) -> None:
            barrier.wait(timeout=10)
            runner.up_and_bootstrap(st, profile=profile)

        with ThreadPoolExecutor(max_workers=2) as pool:
            f_a = pool.submit(_boot, stack_a)
            f_b = pool.submit(_boot, stack_b)
            f_a.result(timeout=120)
            f_b.result(timeout=120)

        # Capture host memory and container memory snapshot while both stacks run concurrently.
        mem_info = subprocess.run(
            ["free", "-m"], capture_output=True, text=True, check=False
        ).stdout
        docker_stats = subprocess.run(
            [
                "docker",
                "stats",
                "--no-stream",
                "--format",
                "{{.Name}} {{.MemUsage}} {{.CPUPerc}}",
            ],
            capture_output=True,
            text=True,
            check=False,
        ).stdout
        print(f"\n[HOST FREE -m]\n{mem_info}\n[DOCKER STATS]\n{docker_stats}")

        # Mutate DB A heavily and prove DB B keeps clean independent seed state (available=3).
        runner.exec_in_application(
            stack_a,
            command_argv=[
                "node",
                "-e",
                (
                    "import('./src/pg_client.mjs').then(({getPgConfigFromEnv, pgQuery}) => "
                    "pgQuery({...getPgConfigFromEnv(), "
                    "sql: 'UPDATE inventory SET available = 99 WHERE id = 1;'}))"
                ),
            ],
            profile=profile,
        )
        out_b = runner.exec_in_application(
            stack_b,
            command_argv=[
                "node",
                "-e",
                (
                    "import('./src/pg_client.mjs').then(async ({getPgConfigFromEnv, pgQuery}) => {"
                    " const r = await pgQuery({...getPgConfigFromEnv(), "
                    "sql: 'SELECT available FROM inventory WHERE id = 1;'}); "
                    "console.log('AVAIL=' + r.rows[0].available); })"
                ),
            ],
            profile=profile,
        )
        assert out_b.exit_code == 0
        assert "AVAIL=3" in out_b.stdout

        # Prove internal network blocks external egress at runtime.
        egress = runner.exec_in_application(
            stack_a,
            command_argv=[
                "node",
                "-e",
                (
                    "const net=require('net');"
                    "const s=net.createConnection({host:'1.1.1.1',port:80});"
                    "s.setTimeout(1500,()=>process.exit(2));"
                    "s.on('error',()=>process.exit(3));"
                    "s.on('connect',()=>process.exit(0));"
                ),
            ],
            profile=profile,
            timeout_seconds=10,
        )
        assert egress.exit_code != 0
    finally:
        runner.cleanup_orphans("run-conc-a", generation=1)
        runner.cleanup_orphans("run-conc-b", generation=1)
        runner.verify_no_orphans("run-conc-a", generation=1)
        runner.verify_no_orphans("run-conc-b", generation=1)
        remove_tree_force(work)


def test_compose_workflow_baseline_vs_candidate_verification_and_ro_mount() -> None:
    compose_runner = _require_compose_live()
    TEST_WORKSPACE_ROOT.mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix="compose_wf_", dir=TEST_WORKSPACE_ROOT))
    repo = _create_compose_repo(work)
    profile = _compose_profile()
    skills_dir = Path(__file__).resolve().parents[2] / "skills"
    config = EngineConfig(
        artifacts_dir=work / "artifacts",
        workspaces_dir=work / "workspaces",
        skills_dir=skills_dir,
        budgets=BudgetConfig(max_active_minutes=5, max_tool_calls=40, max_fix_attempts=2),
    )
    docker_runner = DockerSandboxRunner(artifacts_root=config.artifacts_dir)

    state = {"phase": 0}

    def handler(messages: list[BaseMessage]) -> AIMessage:
        first_user = str(messages[1].content) if len(messages) > 1 else ""
        if "Independently review" in first_user:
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
                            "summary": "Verified fix against isolated Compose PostgreSQL.",
                            "findings": [],
                        },
                        "id": "rev-1",
                    }
                ],
            )
        if "Implement the smallest" in first_user:
            if len(messages) == 2:
                return AIMessage(
                    content="",
                    tool_calls=[
                        {
                            "name": "apply_patch",
                            "args": {
                                "relative_path": "src/booking.mjs",
                                "old_text": "if (available <= 0) {",
                                "new_text": "if (available < Number(requested)) {",
                            },
                            "id": "patch-1",
                        }
                    ],
                )
            return AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "ImplementationOutput",
                        "args": {
                            "plan_summary": "Enforce available < requested",
                            "change_summary": "Fixed overbooking check in src/booking.mjs",
                            "modified_files": ["src/booking.mjs"],
                        },
                        "id": "impl-done",
                    }
                ],
            )
        if state["phase"] == 0:
            state["phase"] = 1
            return AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "write_reproduction",
                        "args": {
                            "relative_path": "tests/repro.test.mjs",
                            "content": REPRO_TEST_JS,
                        },
                        "id": "wr-1",
                    }
                ],
            )
        return AIMessage(
            content="",
            tool_calls=[
                {
                    "name": "InvestigationOutput",
                    "args": {
                        "summary": "Booking service checks <= 0 instead of < requested.",
                        "root_cause": "Missing requested-quantity comparison",
                        "reproduction_test_path": "tests/repro.test.mjs",
                    },
                    "id": "inv-1",
                }
            ],
        )

    try:
        req = RunRequest.model_validate(
            {
                "run_id": "run-compose-e2e",
                "repository_id": profile.repository_id,
                "issue": {
                    "id": "ISSUE-42",
                    "title": "Overbooking allowed on partial inventory",
                    "description": "Booking 5 seats when 3 exist succeeds.",
                },
            }
        )
        deps = WorkflowDependencies(
            config=config,
            artifacts=ArtifactStore(config.artifacts_dir),
            runner=docker_runner,
            workspace_root=config.workspaces_dir,
            model=_ComposeScriptedModel(handler=handler),
            allow_local_remote=True,
            remote_override=f"file://{repo}",
        )
        res = run_bugfix_workflow(req, profile, deps, checkpointer=InMemorySaver())
        assert res.outcome == Outcome.VERIFIED_CANDIDATE
        assert res.reproduction_status.value == "REPRODUCED"
        assert res.patch_ref is not None
        docker_runner.verify_no_orphans("run-compose-e2e")

        # Also directly confirm read_only_workspace=True mounts /workspace as read-only!
        ro_ws = work / "ro-check"
        shutil.copytree(FIXTURE_DIR, ro_ws)
        ro_out = docker_runner.execute_in_container(
            run_id="run-compose-ro",
            role="baseline",
            workspace_dir=ro_ws,
            command_argv=[
                "node",
                "-e",
                (
                    "const fs=require('fs'); "
                    "try{fs.writeFileSync('/workspace/x','1'); process.exit(0);}"
                    "catch(e){console.error(e.code); process.exit(9);}"
                ),
            ],
            profile=profile,
            read_only_workspace=True,
            generation=1,
        )
        assert ro_out.exit_code == 9
        assert "EROFS" in ro_out.stderr
        compose_runner.verify_no_orphans("run-compose-ro", generation=1)
    finally:
        docker_runner.cleanup_orphans("run-compose-e2e")
        docker_runner.cleanup_orphans("run-compose-ro", generation=1)
        remove_tree_force(work)


def test_compose_readiness_failure_and_crash_missing_workspace_recovery() -> None:
    _require_compose_live()
    TEST_WORKSPACE_ROOT.mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix="compose_rec_", dir=TEST_WORKSPACE_ROOT))
    artifacts_dir = work / "artifacts"
    workspaces_dir = work / "workspaces"
    skills_dir = Path(__file__).resolve().parents[2] / "skills"
    config = EngineConfig(
        artifacts_dir=artifacts_dir,
        workspaces_dir=workspaces_dir,
        skills_dir=skills_dir,
    )
    docker_runner = DockerSandboxRunner(artifacts_root=artifacts_dir)
    compose_runner = ComposeSandboxRunner(artifacts_root=artifacts_dir)

    try:
        # 1. Unsafe resolved / source Compose rejected before build or up.
        ws_bad = work / "ws-bad"
        shutil.copytree(FIXTURE_DIR, ws_bad)
        bad_yml = yaml.safe_load((ws_bad / "docker-compose.orrry.yml").read_text(encoding="utf-8"))
        bad_yml_ports = copy.deepcopy(bad_yml)
        bad_yml_ports["services"]["db"]["ports"] = ["5432:5432"]
        (ws_bad / "docker-compose.orrry.yml").write_text(
            yaml.safe_dump(bad_yml_ports), encoding="utf-8"
        )
        with pytest.raises(SandboxSecurityError, match="ports"):
            compose_runner.prepare_stack(
                run_id="run-unsafe",
                generation=1,
                role="candidate",
                workspace_dir=ws_bad,
                runtime_dir=work / "rt-unsafe",
                profile=_compose_profile(),
                trusted_compose_roots=[ws_bad],
            )

        # 2. Readiness timeout fails closed and tears down containers, networks, and volumes.
        ws_ready_fail = work / "ws-ready-fail"
        shutil.copytree(FIXTURE_DIR, ws_ready_fail)
        bad_ready_profile = _compose_profile(
            readiness_timeout=3,
            readiness_cmd=["sh", "-c", "exit 1"],
        )
        st_fail = compose_runner.prepare_stack(
            run_id="run-ready-fail",
            generation=1,
            role="baseline",
            workspace_dir=ws_ready_fail,
            runtime_dir=work / "rt-ready-fail",
            profile=bad_ready_profile,
            trusted_compose_roots=[ws_ready_fail],
        )
        with pytest.raises(SandboxError, match="failed readiness check"):
            compose_runner.up_and_bootstrap(st_fail, profile=bad_ready_profile)
        compose_runner.verify_no_orphans("run-ready-fail", generation=1)

        # 3. Simulate worker crash after Compose up + workspace deletion; keep sibling intact.
        profile_ok = _compose_profile()
        crash_ws = workspaces_dir / "run-crash" / "attempt-1" / "candidate"
        sib_ws = workspaces_dir / "run-sib" / "attempt-1" / "candidate"
        shutil.copytree(FIXTURE_DIR, crash_ws)
        shutil.copytree(FIXTURE_DIR, sib_ws)

        st_crash = compose_runner.prepare_stack(
            run_id="run-crash",
            generation=1,
            role="candidate",
            workspace_dir=crash_ws,
            runtime_dir=work / "rt-crash",
            profile=profile_ok,
            trusted_compose_roots=[crash_ws],
        )
        st_sib = compose_runner.prepare_stack(
            run_id="run-sib",
            generation=1,
            role="candidate",
            workspace_dir=sib_ws,
            runtime_dir=work / "rt-sib",
            profile=profile_ok,
            trusted_compose_roots=[sib_ws],
        )
        compose_runner.up_and_bootstrap(st_crash, profile=profile_ok)
        compose_runner.up_and_bootstrap(st_sib, profile=profile_ok)

        # Delete run-crash's entire attempt workspace AND runtime temp dir before recovery!
        remove_tree_force(workspaces_dir / "run-crash")
        remove_tree_force(work / "rt-crash")

        sup = WorkerSupervisor(config, runner=docker_runner, prefer_systemd_scope=False)
        clean_ok, err = sup._cleanup_attempt_runtime("run-crash", 1)
        assert clean_ok is True, f"Cleanup failed: {err}"
        compose_runner.verify_no_orphans("run-crash", generation=1)

        # Sibling run MUST still be healthy and able to query its isolated Postgres instance!
        sib_out = compose_runner.exec_in_application(
            st_sib,
            command_argv=[
                "node",
                "-e",
                (
                    "import('./src/pg_client.mjs').then(async ({getPgConfigFromEnv, pgQuery}) => {"
                    " const r = await pgQuery({...getPgConfigFromEnv(), "
                    "sql: 'SELECT COUNT(*)::int AS c FROM inventory;'}); "
                    "console.log('COUNT=' + r.rows[0].c); })"
                ),
            ],
            profile=profile_ok,
        )
        assert sib_out.exit_code == 0
        assert "COUNT=1" in sib_out.stdout

        # 4. Cleanup failure keeps BLOCKED / unresolved resource capacity accounting!
        class _FailingCleanupRunner(DockerSandboxRunner):
            def cleanup_orphans(
                self, run_id: str | None = None, *, generation: int | None = None
            ) -> list[str]:
                raise SandboxError("simulated docker daemon failure")

            def verify_no_orphans(
                self, run_id: str | None = None, *, generation: int | None = None
            ) -> None:
                raise SandboxSecurityError("simulated orphan still present")

        sup_fail = WorkerSupervisor(
            config, runner=_FailingCleanupRunner(), prefer_systemd_scope=False
        )
        ok_fail, err_fail = sup_fail._cleanup_attempt_runtime("run-sib", 1)
        assert ok_fail is False
        assert err_fail is not None and "failed" in err_fail.lower()
        now = datetime.now(UTC)
        dummy_job = JobRecord(
            run_id="run-sib",
            status=JobStatus.BLOCKED,
            execution_generation=1,
            max_attempts=3,
            available_at=now,
            created_at=now,
            updated_at=now,
            last_error=err_fail,
        )
        assert sup_fail._has_unresolved_runtime_resources(dummy_job) is True
    finally:
        compose_runner.cleanup_orphans("run-ready-fail", generation=1)
        compose_runner.cleanup_orphans("run-crash", generation=1)
        compose_runner.cleanup_orphans("run-sib", generation=1)
        remove_tree_force(work)


def build_compose_scripted_model(_config: EngineConfig) -> BaseChatModel:
    """Picklable module-level scripted model for live scheduled Compose E2E tests."""
    step = {"inv_turn": 0}

    def _handler(messages: list[BaseMessage]) -> AIMessage:
        first_user = str(messages[1].content) if len(messages) > 1 else ""
        if "Independently review" in first_user:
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
                            "summary": "Scheduled Compose fix verified cleanly.",
                            "findings": [],
                        },
                        "id": "rev-sched",
                    }
                ],
            )
        if "Implement the smallest" in first_user:
            if len(messages) == 2:
                return AIMessage(
                    content="",
                    tool_calls=[
                        {
                            "name": "apply_patch",
                            "args": {
                                "relative_path": "src/booking.mjs",
                                "old_text": "if (available <= 0) {",
                                "new_text": "if (available < Number(requested)) {",
                            },
                            "id": "patch-sched",
                        }
                    ],
                )
            return AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "ImplementationOutput",
                        "args": {
                            "plan_summary": "Compare available against requested",
                            "change_summary": "Fixed overbooking guard in src/booking.mjs",
                            "modified_files": ["src/booking.mjs"],
                        },
                        "id": "impl-sched",
                    }
                ],
            )
        if step["inv_turn"] == 0:
            step["inv_turn"] = 1
            return AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "write_reproduction",
                        "args": {
                            "relative_path": "tests/repro.test.mjs",
                            "content": REPRO_TEST_JS,
                        },
                        "id": "wr-sched",
                    }
                ],
            )
        if step["inv_turn"] == 1:
            step["inv_turn"] = 2
            return AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "run_reproduction",
                        "args": {"test_path": "tests/repro.test.mjs"},
                        "id": "rr-sched",
                    }
                ],
            )
        return AIMessage(
            content="",
            tool_calls=[
                {
                    "name": "InvestigationOutput",
                    "args": {
                        "summary": "Overbooking occurs because available <= 0 ignores requested.",
                        "root_cause": "Wrong threshold in reserveSeats",
                        "reproduction_test_path": "tests/repro.test.mjs",
                    },
                    "id": "inv-sched",
                }
            ],
        )

    return _ComposeScriptedModel(handler=_handler)


def test_compose_offline_build_and_stack_reuse_boundaries() -> None:
    _require_compose_live()
    TEST_WORKSPACE_ROOT.mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix="compose_build_", dir=TEST_WORKSPACE_ROOT))
    artifacts_dir = work / "artifacts"
    docker_runner = DockerSandboxRunner(artifacts_root=artifacts_dir)
    compose_runner = ComposeSandboxRunner(artifacts_root=artifacts_dir)

    try:
        # 1a. Unpinned Dockerfile FROM tag rejected statically before build.
        ws_unpinned = work / "ws-unpinned"
        shutil.copytree(FIXTURE_DIR, ws_unpinned)
        (ws_unpinned / "Dockerfile").write_text("FROM node:22-alpine\nRUN echo bad\n")
        (ws_unpinned / "docker-compose.orrry.yml").write_text(
            """
services:
  app:
    build:
      context: .
      dockerfile: Dockerfile
    user: "1000:1000"
    working_dir: /workspace
    command: ["node", "-e", "setInterval(()=>{}, 30000)"]
    volumes:
      - "${ORRRY_WORKSPACE_DIR}:/workspace"
networks:
  default:
    internal: true
""",
            encoding="utf-8",
        )
        build_prof = RepositoryProfile(
            repository_id="compose-build-test",
            remote="https://gitlab.example.com/team/compose-build-test.git",
            base_branch="main",
            runtime_image=PINNED_NODE,
            checks=[{"name": "check-built", "argv": ["cat", "/tmp/built.txt"]}],
            reproduction_runner=["node", "--test"],
            allowed_write_paths=["src", "tests"],
            sandbox_mode="compose",
            compose=ComposeProfileConfig(
                compose_file="docker-compose.orrry.yml",
                application_service="app",
            ),
        )
        with pytest.raises(SandboxSecurityError, match="pinned by @sha256"):
            compose_runner.prepare_stack(
                run_id="run-unpinned-df",
                generation=1,
                role="candidate",
                workspace_dir=ws_unpinned,
                runtime_dir=work / "rt-unpinned",
                profile=build_prof,
                trusted_compose_roots=[ws_unpinned],
            )

        # 1b. Pinned Dockerfile attempting build network egress fails under network: none.
        ws_egress_build = work / "ws-egress-build"
        shutil.copytree(ws_unpinned, ws_egress_build)
        (ws_egress_build / "Dockerfile").write_text(
            f"FROM {PINNED_NODE}\n"
            "RUN node -e \"const n=require('net');"
            "const s=n.createConnection({host:'1.1.1.1',port:80});"
            "s.setTimeout(1500,()=>process.exit(2));"
            "s.on('error',()=>process.exit(3));\"\n",
            encoding="utf-8",
        )
        st_egress = compose_runner.prepare_stack(
            run_id="run-egress-df",
            generation=1,
            role="candidate",
            workspace_dir=ws_egress_build,
            runtime_dir=work / "rt-egress",
            profile=build_prof,
            trusted_compose_roots=[ws_egress_build],
        )
        with pytest.raises(SandboxError, match="build failed"):
            compose_runner.up_and_bootstrap(st_egress, profile=build_prof)
        compose_runner.verify_no_orphans("run-egress-df", generation=1)

        # 1c. Offline pinned Dockerfile builds cleanly, runs, and tears down built image/resources.
        ws_ok_build = work / "ws-ok-build"
        shutil.copytree(ws_unpinned, ws_ok_build)
        (ws_ok_build / "Dockerfile").write_text(
            f"FROM {PINNED_NODE}\nRUN echo offline-built-ok > /tmp/built.txt\n",
            encoding="utf-8",
        )
        out_ok = docker_runner.run_profile_check(
            run_id="run-ok-df",
            role="candidate",
            workspace_dir=ws_ok_build,
            profile=build_prof,
            check_name="check-built",
            read_only_workspace=True,
            generation=1,
        )
        assert out_ok.exit_code == 0
        assert "offline-built-ok" in out_ok.stdout
        docker_runner.verify_no_orphans("run-ok-df", generation=1)

        # 2. Investigation reuse vs verification clean-boundary eviction.
        ws_reuse = work / "ws-reuse"
        shutil.copytree(FIXTURE_DIR, ws_reuse)
        reuse_prof = _compose_profile()
        out1 = docker_runner.execute_in_container(
            run_id="run-reuse",
            role="reproduction",
            workspace_dir=ws_reuse,
            command_argv=[
                "node",
                "-e",
                (
                    "import('./src/pg_client.mjs').then(({getPgConfigFromEnv, pgQuery}) => "
                    "pgQuery({...getPgConfigFromEnv(), "
                    "sql: 'UPDATE inventory SET available = 42 WHERE id = 1;'}))"
                ),
            ],
            profile=reuse_prof,
            read_only_workspace=False,
            generation=1,
            reuse_compose_stack=True,
        )
        assert out1.exit_code == 0
        # Second call reuses the SAME warm stack and sees stateful UPDATE available=42!
        out2 = docker_runner.execute_in_container(
            run_id="run-reuse",
            role="reproduction",
            workspace_dir=ws_reuse,
            command_argv=[
                "node",
                "-e",
                (
                    "import('./src/pg_client.mjs').then(async ({getPgConfigFromEnv, pgQuery}) => {"
                    " const r = await pgQuery({...getPgConfigFromEnv(), "
                    "sql: 'SELECT available FROM inventory WHERE id = 1;'});"
                    " console.log('REUSED=' + r.rows[0].available); })"
                ),
            ],
            profile=reuse_prof,
            read_only_workspace=False,
            generation=1,
            reuse_compose_stack=True,
        )
        assert out2.exit_code == 0
        assert "REUSED=42" in out2.stdout

        # Verification call (reuse_compose_stack=False) evicts reused stack and uses fresh DB.
        out3 = docker_runner.execute_in_container(
            run_id="run-reuse",
            role="baseline",
            workspace_dir=ws_reuse,
            command_argv=[
                "node",
                "-e",
                (
                    "import('./src/pg_client.mjs').then(async ({getPgConfigFromEnv, pgQuery}) => {"
                    " const r = await pgQuery({...getPgConfigFromEnv(), "
                    "sql: 'SELECT available FROM inventory WHERE id = 1;'});"
                    " console.log('FRESH=' + r.rows[0].available); })"
                ),
            ],
            profile=reuse_prof,
            read_only_workspace=True,
            generation=1,
            reuse_compose_stack=False,
        )
        assert out3.exit_code == 0
        assert "FRESH=3" in out3.stdout
        docker_runner.verify_no_orphans("run-reuse", generation=1)
    finally:
        docker_runner.cleanup_orphans("run-egress-df", generation=1)
        docker_runner.cleanup_orphans("run-ok-df", generation=1)
        docker_runner.cleanup_orphans("run-reuse", generation=1)
        remove_tree_force(work)


def test_compose_scheduled_e2e_worker_supervisor_with_postgres(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _require_compose_live()
    dsn = os.environ.get(
        "ORRRY_TEST_DATABASE_DSN",
        "postgresql://orrry:orrry_local_dev@localhost:5433/orrry",
    )
    try:
        with connect_postgres_dict_rows(dsn) as conn:
            conn.execute("SELECT 1")
    except Exception as exc:
        pytest.skip(f"PostgreSQL unavailable at {dsn}: {exc}")

    TEST_WORKSPACE_ROOT.mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix="compose_sched_", dir=TEST_WORKSPACE_ROOT))
    repo = _create_compose_repo(work)
    profiles_dir = work / "profiles"
    profiles_dir.mkdir()
    profile = _compose_profile()
    (profiles_dir / f"{profile.repository_id}.yaml").write_text(
        yaml.safe_dump(profile.model_dump(mode="json")), encoding="utf-8"
    )
    skills_dir = Path(__file__).resolve().parents[2] / "skills"
    migrations_dir = Path(__file__).resolve().parents[2] / "migrations"
    cfg = EngineConfig(
        artifacts_dir=work / "artifacts",
        workspaces_dir=work / "workspaces",
        profiles_dir=profiles_dir,
        skills_dir=skills_dir,
        migrations_dir=migrations_dir,
        budgets=BudgetConfig(max_active_minutes=5, max_tool_calls=40, max_fix_attempts=2),
        scheduler=SchedulerConfig(
            concurrency=1,
            poll_interval_seconds=0.3,
            lease_seconds=30,
            heartbeat_interval_seconds=5,
            require_verified_containment_for_recovery=False,
        ),
    )
    monkeypatch.setenv("ORRRY_DATABASE_DSN", dsn)
    run_id = f"run-compose-sched-{os.getpid()}"

    try:
        setup_database(dsn, cfg.migrations_dir)
        req = RunRequest(
            run_id=run_id,
            repository_id=profile.repository_id,
            issue={
                "id": "ISSUE-SCHED-1",
                "title": "Overbooking in scheduled compose worker",
                "description": "Booking 5 seats when 3 available succeeds.",
            },
        )
        submission = JobService(cfg).submit(req)
        assert submission.created is True
        assert submission.job.status == JobStatus.PENDING

        with WorkerSupervisor(
            cfg,
            allow_local_remote=True,
            remote_override=f"file://{repo}",
            prefer_systemd_scope=False,
            model_factory=build_compose_scripted_model,
        ) as sup:
            sup.run_until_idle(poll_interval_seconds=0.3, timeout_seconds=180.0)

        with connect_postgres_dict_rows(dsn) as conn:
            job = PostgresJobRepository(conn).get_job(run_id)
            run_rec = PostgresRunRepository(conn).get_run(run_id)
        assert job.status == JobStatus.COMPLETED
        assert job.execution_generation == 1
        assert run_rec.status == RunStatus.COMPLETED
        assert run_rec.outcome == Outcome.VERIFIED_CANDIDATE
        assert run_rec.result_ref is not None
        result_file = cfg.artifacts_dir / run_id / run_rec.result_ref
        assert result_file.is_file()
        DockerSandboxRunner(artifacts_root=cfg.artifacts_dir).verify_no_orphans(
            run_id, generation=1
        )
    finally:
        DockerSandboxRunner(artifacts_root=cfg.artifacts_dir).cleanup_orphans(run_id, generation=1)
        try:
            with psycopg.connect(dsn) as conn:
                conn.execute("DELETE FROM jobs WHERE run_id = %s", (run_id,))
                conn.execute("DELETE FROM runs WHERE run_id = %s", (run_id,))
                conn.commit()
        except Exception:
            pass
        remove_tree_force(work)
