"""End-to-end Phase 1 integration test: real PostgreSQL + real Docker + crash/resume."""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any

import psycopg
import pytest
import yaml
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage
from langchain_core.outputs import ChatGeneration, ChatResult

from benchmarks.cases import BenchmarkCase
from benchmarks.runner import evaluate_patch_with_hidden_tests
from orrry.app import RunOrchestrator
from orrry.config import CheckConfig, EngineConfig, RepositoryProfile
from orrry.domain import (
    IssueInput,
    Outcome,
    ReproductionStatus,
    ReviewVerdict,
    RunRequest,
    RunStatus,
)
from orrry.storage import (
    ArtifactStore,
    PostgresRunRepository,
    connect_postgres_dict_rows,
    setup_database,
)
from orrry.workspace import DockerSandboxRunner, SandboxError, remove_tree_force

FIXTURE_DIR = Path(__file__).resolve().parents[1] / "fixtures" / "synthetic_booking"
SKILLS_DIR = Path(__file__).resolve().parents[2] / "skills"
MIGRATIONS_DIR = Path(__file__).resolve().parents[2] / "migrations"
TEST_WORKSPACE_ROOT = Path(__file__).resolve().parents[2] / "var" / "test_workspaces"
DEFAULT_TEST_DSN = "postgresql://orrry:orrry_local_dev@localhost:5433/orrry"
PINNED_NODE_IMAGE = "node@sha256:1314fb30ec37592d5845e5a160d522c0e680972aa534549940b8d73bde88481a"


class _E2EScriptedModel(BaseChatModel):
    handler: Any

    @property
    def _llm_type(self) -> str:
        return "e2e-scripted"

    def bind_tools(self, tools: Any, **kwargs: Any) -> _E2EScriptedModel:
        return self

    def _generate(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: Any = None,
        **kwargs: Any,
    ) -> ChatResult:
        return ChatResult(generations=[ChatGeneration(message=self.handler(messages))])


def _git(args: list[str], cwd: Path) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=cwd,
        env={
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "GIT_AUTHOR_NAME": "E2E",
            "GIT_AUTHOR_EMAIL": "e2e@example.com",
            "GIT_COMMITTER_NAME": "E2E",
            "GIT_COMMITTER_EMAIL": "e2e@example.com",
        },
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _require_docker_and_pg() -> tuple[DockerSandboxRunner, str]:
    runner = DockerSandboxRunner()
    try:
        runner.check_available()
    except SandboxError as exc:
        pytest.skip(f"Docker unavailable: {exc}")
    runner.cleanup_orphans()

    dsn = os.environ.get("ORRRY_TEST_DATABASE_DSN", DEFAULT_TEST_DSN)
    try:
        with psycopg.connect(dsn, connect_timeout=2) as conn:
            conn.execute("SELECT 1")
    except psycopg.Error as exc:
        pytest.skip(f"PostgreSQL unavailable ({dsn}): {exc}")

    with connect_postgres_dict_rows(dsn) as conn, conn.transaction():
        conn.execute(
            "DROP TABLE IF EXISTS jobs, runs, schema_migrations, "
            "checkpoints, checkpoint_blobs, checkpoint_writes, checkpoint_migrations CASCADE"
        )
    setup_database(dsn, MIGRATIONS_DIR)
    return runner, dsn


def _setup_repo_with_future_fix(root: Path) -> tuple[Path, str]:
    repo_dir = root / "upstream_repo"
    shutil.copytree(FIXTURE_DIR, repo_dir)
    _git(["init", "-b", "main"], cwd=repo_dir)
    _git(["add", "."], cwd=repo_dir)
    _git(["commit", "-m", "buggy baseline"], cwd=repo_dir)
    buggy_sha = _git(["rev-parse", "HEAD"], cwd=repo_dir)

    booking = repo_dir / "src" / "booking.ts"
    booking.write_text(
        booking.read_text(encoding="utf-8").replace(
            "if (room.availableBeds <= 0)",
            "if (room.availableBeds < requestedBeds)",
        ),
        encoding="utf-8",
    )
    _git(["add", "src/booking.ts"], cwd=repo_dir)
    _git(["commit", "-m", "future fix"], cwd=repo_dir)
    return repo_dir, buggy_sha


def test_phase1_full_run_crash_resume_and_hidden_eval_e2e(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runner, dsn = _require_docker_and_pg()
    monkeypatch.setenv("ORRRY_DATABASE_DSN", dsn)

    TEST_WORKSPACE_ROOT.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=TEST_WORKSPACE_ROOT) as tmp_str:
        root = Path(tmp_str)
        try:
            repo_dir, buggy_sha = _setup_repo_with_future_fix(root)
            profiles_dir = root / "profiles"
            profiles_dir.mkdir()
            profile_dict = {
                "schema_version": 1,
                "repository_id": "synthetic-booking",
                "remote": "https://gitlab.example.com/team/synthetic-booking.git",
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
            (profiles_dir / "synthetic-booking.yaml").write_text(
                yaml.safe_dump(profile_dict), encoding="utf-8"
            )

            config = EngineConfig(
                artifacts_dir=root / "artifacts",
                workspaces_dir=root / "workspaces",
                profiles_dir=profiles_dir,
                skills_dir=SKILLS_DIR,
                migrations_dir=MIGRATIONS_DIR,
            )
            request = RunRequest.model_validate(
                {
                    "schema_version": 1,
                    "run_id": "run-e2e-1",
                    "repository_id": "synthetic-booking",
                    "base_commit_override": buggy_sha,
                    "issue": {
                        "id": "BUG-E2E-1",
                        "title": "Overbooking beds allowed",
                        "description": "reserveBeds(room, 3) succeeds with 2 beds",
                        "expected_behavior": "Throw when requestedBeds > availableBeds",
                    },
                }
            )

            crash_once = {"triggered": False}
            inv_calls = {"count": 0}

            def handler(messages: list[BaseMessage]) -> AIMessage:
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
                                    "summary": "Minimal fix verified against frozen & unit tests.",
                                    "findings": [],
                                },
                                "id": "rev-ok",
                            }
                        ],
                    )

                if "Implement the smallest safe fix" in first_user:
                    if not crash_once["triggered"]:
                        crash_once["triggered"] = True
                        raise RuntimeError("simulated worker crash before fix")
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

                # Investigation stage (must only execute ONCE across crash + resume)
                inv_calls["count"] += 1
                if inv_calls["count"] == 1:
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

            service1 = RunOrchestrator(
                config,
                model=_E2EScriptedModel(handler=handler),
                runner=runner,
                allow_local_remote=True,
                remote_override=f"file://{repo_dir}",
            )
            with pytest.raises(RuntimeError, match="simulated worker crash"):
                service1.start_run(request)

            # Confirm crash marked row INTERRUPTED and left zero workspaces/containers.
            with connect_postgres_dict_rows(dsn) as conn:
                interrupted = PostgresRunRepository(conn).get_run("run-e2e-1")
                assert interrupted is not None
                assert interrupted.status == RunStatus.INTERRUPTED
                assert interrupted.base_commit == buggy_sha
            assert runner.list_managed_containers("run-e2e-1") == []
            assert not (config.workspaces_dir / "run-e2e-1").exists()

            # Fresh RunOrchestrator resumes from PostgresSaver checkpoint & restores workspaces!
            inv_calls_before_resume = inv_calls["count"]
            service2 = RunOrchestrator(
                config,
                model=_E2EScriptedModel(handler=handler),
                runner=runner,
                allow_local_remote=True,
                remote_override=f"file://{repo_dir}",
            )
            result = service2.resume_run("run-e2e-1")

            assert inv_calls["count"] == inv_calls_before_resume
            assert result.outcome == Outcome.VERIFIED_CANDIDATE
            assert result.reproduction_status == ReproductionStatus.REPRODUCED
            assert result.base_commit == buggy_sha
            assert result.review is not None
            assert result.review.verdict == ReviewVerdict.APPROVED
            assert result.patch_ref is not None

            with connect_postgres_dict_rows(dsn) as conn:
                completed = PostgresRunRepository(conn).get_run("run-e2e-1")
                assert completed is not None
                assert completed.status == RunStatus.COMPLETED
                assert completed.outcome == Outcome.VERIFIED_CANDIDATE

            # Verify exported patch passes hidden evaluator inside real Docker!
            hidden_case = BenchmarkCase(
                case_id="synthetic-booking",
                description="E2E overbooking check",
                issue=IssueInput(
                    id="BUG-E2E-1",
                    title="Overbooking beds allowed",
                    description="reserveBeds(room, 3) succeeds with 2 beds",
                ),
                files={},
                hidden_test_path="tests/hidden_eval.test.ts",
                hidden_test_content=(
                    'import assert from "node:assert/strict";\n'
                    'import test from "node:test";\n'
                    'import { reserveBeds } from "../src/booking.ts";\n'
                    'test("hidden: rejects overbooking and allows exact fit", () => {\n'
                    '  assert.throws(() => reserveBeds({ id: "r1", availableBeds: 2 }, 3));\n'
                    '  const r = reserveBeds({ id: "r1", availableBeds: 2 }, 2);\n'
                    "  assert.equal(r.availableBeds, 0);\n"
                    "});\n"
                ),
                expected_outcome=Outcome.VERIFIED_CANDIDATE,
                checks=[CheckConfig(name="unit", argv=["node", "--test", "tests/unit.test.ts"])],
                reproduction_runner=["node", "--test"],
            )
            hidden_eval = evaluate_patch_with_hidden_tests(
                case=hidden_case,
                repo_dir=repo_dir,
                buggy_sha=buggy_sha,
                profile=RepositoryProfile.model_validate(profile_dict),
                runner=runner,
                artifacts=ArtifactStore(config.artifacts_dir),
                run_id="run-e2e-1",
                patch_ref=result.patch_ref,
                eval_root=root / "hidden_eval",
            )
            assert hidden_eval.passed is True
            assert hidden_eval.regression_detected is False
        finally:
            runner.cleanup_orphans("run-e2e-1")
            remove_tree_force(root)
