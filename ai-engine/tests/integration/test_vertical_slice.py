"""Integration tests for the Step 4 vertical slice (Initialize -> Investigate -> Gate -> Report)."""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any

import pytest
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langgraph.checkpoint.memory import InMemorySaver

from orrry.config import EngineConfig, RepositoryProfile
from orrry.domain import Outcome, ReproductionStatus, RunRequest
from orrry.storage import ArtifactStore
from orrry.workflow import WorkflowDependencies, run_bugfix_workflow
from orrry.workspace import DockerSandboxRunner, SandboxError, remove_tree_force

FIXTURE_DIR = Path(__file__).resolve().parents[1] / "fixtures" / "synthetic_booking"
SKILLS_DIR = Path(__file__).resolve().parents[2] / "skills"
TEST_WORKSPACE_ROOT = Path(__file__).resolve().parents[2] / "var" / "test_workspaces"
PINNED_NODE_IMAGE = "node@sha256:1314fb30ec37592d5845e5a160d522c0e680972aa534549940b8d73bde88481a"


class ScriptedToolChatModel(BaseChatModel):
    """Deterministic test chat model emitting scripted tool calls and structured output."""

    scripted_responses: list[AIMessage]
    cursor: int = 0

    @property
    def _llm_type(self) -> str:
        return "scripted-test-model"

    def bind_tools(self, tools: Any, **kwargs: Any) -> ScriptedToolChatModel:
        return self

    def _generate(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: Any = None,
        **kwargs: Any,
    ) -> ChatResult:
        if self.cursor >= len(self.scripted_responses):
            raise RuntimeError("ScriptedToolChatModel ran out of scripted responses")
        msg = self.scripted_responses[self.cursor]
        self.cursor += 1
        return ChatResult(generations=[ChatGeneration(message=msg)])


def _git(args: list[str], cwd: Path) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=cwd,
        env={
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "GIT_AUTHOR_NAME": "Test",
            "GIT_AUTHOR_EMAIL": "t@example.com",
            "GIT_COMMITTER_NAME": "Test",
            "GIT_COMMITTER_EMAIL": "t@example.com",
        },
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _setup_fixture_repo(root: Path) -> tuple[Path, str]:
    repo_dir = root / "upstream_repo"
    shutil.copytree(FIXTURE_DIR, repo_dir)
    _git(["init", "-b", "main"], cwd=repo_dir)
    _git(["add", "."], cwd=repo_dir)
    _git(["commit", "-m", "buggy baseline"], cwd=repo_dir)
    buggy_sha = _git(["rev-parse", "HEAD"], cwd=repo_dir)
    return repo_dir, buggy_sha


def _require_docker() -> DockerSandboxRunner:
    runner = DockerSandboxRunner()
    try:
        runner.check_available()
    except SandboxError as exc:
        pytest.skip(f"Docker unavailable: {exc}")
    runner.cleanup_orphans()
    return runner


def _profile() -> RepositoryProfile:
    return RepositoryProfile.model_validate(
        {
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
            "allowed_write_paths": ["tests"],
        }
    )


def _request(run_id: str, buggy_sha: str) -> RunRequest:
    return RunRequest.model_validate(
        {
            "schema_version": 1,
            "run_id": run_id,
            "repository_id": "synthetic-booking",
            "base_commit_override": buggy_sha,
            "issue": {
                "id": "BUG-BOOK-1",
                "title": "reserveBeds allows overbooking when availableBeds > 0",
                "description": (
                    "Requesting 3 beds when only 2 are available succeeds with -1 availableBeds."
                ),
                "expected_behavior": "reserveBeds throws when requestedBeds > availableBeds.",
                "reproduction_steps": ["Call reserveBeds({id: 'room-1', availableBeds: 2}, 3)"],
                "acceptance_criteria": ["Throws error and does not return negative availableBeds"],
            },
        }
    )


def test_vertical_slice_investigates_and_confirms_reproduction_in_docker() -> None:
    runner = _require_docker()
    TEST_WORKSPACE_ROOT.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=TEST_WORKSPACE_ROOT) as tmp_str:
        root = Path(tmp_str)
        try:
            repo_dir, buggy_sha = _setup_fixture_repo(root)
            profile = _profile()
            req = _request("run-vslice-1", buggy_sha)

            failing_repro_code = (
                'import assert from "node:assert/strict";\n'
                'import test from "node:test";\n'
                'import { reserveBeds } from "../src/booking.ts";\n'
                'test("rejects requesting more beds than available", () => {\n'
                '  assert.throws(() => reserveBeds({ id: "room-1", availableBeds: 2 }, 3));\n'
                "});\n"
            )
            scripted_model = ScriptedToolChatModel(
                scripted_responses=[
                    AIMessage(
                        content="",
                        tool_calls=[
                            {"name": "list_files", "args": {}, "id": "c1"},
                            {
                                "name": "read_file",
                                "args": {"path": "src/booking.ts", "start_line": 1, "end_line": 50},
                                "id": "c2",
                            },
                        ],
                    ),
                    AIMessage(
                        content="",
                        tool_calls=[
                            {
                                "name": "write_reproduction",
                                "args": {
                                    "relative_path": "tests/repro.test.ts",
                                    "content": failing_repro_code,
                                },
                                "id": "c3",
                            }
                        ],
                    ),
                    AIMessage(
                        content="",
                        tool_calls=[
                            {
                                "name": "run_reproduction",
                                "args": {"test_path": "tests/repro.test.ts"},
                                "id": "c4",
                            }
                        ],
                    ),
                    AIMessage(
                        content="",
                        tool_calls=[
                            {
                                "name": "InvestigationOutput",
                                "args": {
                                    "summary": (
                                        "Reproduced overbooking in src/booking.ts:10: "
                                        "checks availableBeds <= 0 instead of < requestedBeds."
                                    ),
                                    "confirmed_facts": [
                                        "src/booking.ts line 10 checks room.availableBeds <= 0",
                                        "tests/repro.test.ts fails on pinned baseline",
                                    ],
                                    "hypotheses": [
                                        {
                                            "description": "Missing requestedBeds bound check",
                                            "supporting_evidence": ["src/booking.ts:10"],
                                            "missing_or_contradicting": [],
                                            "confidence": "HIGH",
                                            "validation_experiment": "Run tests/repro.test.ts",
                                            "status": "SUPPORTED",
                                        }
                                    ],
                                    "root_cause": (
                                        "reserveBeds validates availableBeds <= 0 rather than "
                                        "availableBeds < requestedBeds."
                                    ),
                                    "reproduction_test_path": "tests/repro.test.ts",
                                    "missing_information": [],
                                    "recommended_next_steps": [
                                        "Change guard to room.availableBeds < requestedBeds"
                                    ],
                                },
                                "id": "c5",
                            }
                        ],
                    ),
                ]
            )

            artifacts = ArtifactStore(root / "artifacts")
            config = EngineConfig(
                artifacts_dir=root / "artifacts",
                skills_dir=SKILLS_DIR,
            )
            deps = WorkflowDependencies(
                config=config,
                artifacts=artifacts,
                runner=runner,
                workspace_root=root / "workspaces",
                model=scripted_model,
                allow_local_remote=True,
                remote_override=f"file://{repo_dir}",
                max_investigation_attempts=2,
                stop_after_reproduction=True,
            )

            result = run_bugfix_workflow(
                req,
                profile,
                deps,
                checkpointer=InMemorySaver(),
            )

            assert result.outcome == Outcome.RESEARCH_COMPLETED
            assert result.reproduction_status == ReproductionStatus.REPRODUCED
            assert result.base_commit == buggy_sha
            assert result.usage.tool_calls == 4
            assert result.usage.model_calls == 4
            assert any(a.kind == "frozen_reproduction" for a in result.artifacts)
            assert any(a.kind == "report" for a in result.artifacts)

            report_text = artifacts.read_bytes("run-vslice-1", "report.md").decode("utf-8")
            assert "REPRODUCED" in report_text
            assert "Confirmed Facts" in report_text
            assert runner.list_managed_containers("run-vslice-1") == []
            assert not (root / "workspaces" / "run-vslice-1").exists()
        finally:
            remove_tree_force(root)


def test_evidence_gate_rejects_passing_test_and_falls_back_after_retries() -> None:
    runner = _require_docker()
    TEST_WORKSPACE_ROOT.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=TEST_WORKSPACE_ROOT) as tmp_str:
        root = Path(tmp_str)
        try:
            repo_dir, buggy_sha = _setup_fixture_repo(root)
            profile = _profile()
            req = _request("run-vslice-2", buggy_sha)

            passing_test_code = (
                'import assert from "node:assert/strict";\n'
                'import test from "node:test";\n'
                'test("always passes", () => { assert.equal(1, 1); });\n'
            )

            def _attempt_messages() -> list[AIMessage]:
                return [
                    AIMessage(
                        content="",
                        tool_calls=[
                            {
                                "name": "write_reproduction",
                                "args": {
                                    "relative_path": "tests/fake_repro.test.ts",
                                    "content": passing_test_code,
                                },
                                "id": "w1",
                            }
                        ],
                    ),
                    AIMessage(
                        content="",
                        tool_calls=[
                            {
                                "name": "InvestigationOutput",
                                "args": {
                                    "summary": "Could not trigger failure with current test.",
                                    "confirmed_facts": ["Baseline unit tests pass"],
                                    "hypotheses": [
                                        {
                                            "description": "Needs different reproduction inputs",
                                            "supporting_evidence": [],
                                            "missing_or_contradicting": ["Test exited 0"],
                                            "confidence": "LOW",
                                            "validation_experiment": "Test edge inputs",
                                            "status": "INCONCLUSIVE",
                                        }
                                    ],
                                    "reproduction_test_path": "tests/fake_repro.test.ts",
                                    "missing_information": [],
                                    "recommended_next_steps": ["Verify inputs with reporter"],
                                },
                                "id": "w2",
                            }
                        ],
                    ),
                ]

            scripted_model = ScriptedToolChatModel(
                scripted_responses=_attempt_messages() + _attempt_messages()
            )
            artifacts = ArtifactStore(root / "artifacts")
            deps = WorkflowDependencies(
                config=EngineConfig(artifacts_dir=root / "artifacts", skills_dir=SKILLS_DIR),
                artifacts=artifacts,
                runner=runner,
                workspace_root=root / "workspaces",
                model=scripted_model,
                allow_local_remote=True,
                remote_override=f"file://{repo_dir}",
                max_investigation_attempts=2,
                stop_after_reproduction=True,
            )

            result = run_bugfix_workflow(req, profile, deps, checkpointer=InMemorySaver())

            assert result.outcome == Outcome.RESEARCH_COMPLETED
            assert result.reproduction_status == ReproductionStatus.NOT_REPRODUCED
            assert len(result.checks) == 2
            assert result.usage.model_calls == 4
        finally:
            remove_tree_force(root)


def test_missing_information_without_hypotheses_emits_needs_human_input() -> None:
    runner = _require_docker()
    TEST_WORKSPACE_ROOT.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=TEST_WORKSPACE_ROOT) as tmp_str:
        root = Path(tmp_str)
        try:
            repo_dir, buggy_sha = _setup_fixture_repo(root)
            profile = _profile()
            req = _request("run-vslice-3", buggy_sha)

            scripted_model = ScriptedToolChatModel(
                scripted_responses=[
                    AIMessage(
                        content="",
                        tool_calls=[
                            {
                                "name": "InvestigationOutput",
                                "args": {
                                    "summary": "Cannot reproduce without exact payload.",
                                    "confirmed_facts": [],
                                    "hypotheses": [],
                                    "reproduction_test_path": None,
                                    "missing_information": ["Exact room state payload from logs"],
                                    "recommended_next_steps": ["Provide failing input payload"],
                                },
                                "id": "m1",
                            }
                        ],
                    )
                ]
            )
            deps = WorkflowDependencies(
                config=EngineConfig(artifacts_dir=root / "artifacts", skills_dir=SKILLS_DIR),
                artifacts=ArtifactStore(root / "artifacts"),
                runner=runner,
                workspace_root=root / "workspaces",
                model=scripted_model,
                allow_local_remote=True,
                remote_override=f"file://{repo_dir}",
                max_investigation_attempts=1,
                stop_after_reproduction=True,
            )

            result = run_bugfix_workflow(req, profile, deps, checkpointer=InMemorySaver())
            assert result.outcome == Outcome.NEEDS_HUMAN_INPUT
            assert result.questions == ["Exact room state payload from logs"]
        finally:
            remove_tree_force(root)
