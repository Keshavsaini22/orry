"""Unit tests for the Step 4 vertical slice using a mocked DockerSandboxRunner."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path
from typing import Any

from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langgraph.checkpoint.memory import InMemorySaver

from orrry.config import EngineConfig, RepositoryProfile
from orrry.domain import Outcome, ReproductionStatus, RunRequest
from orrry.storage import ArtifactStore
from orrry.workflow import WorkflowDependencies, run_bugfix_workflow
from orrry.workspace import CommandOutput, DockerSandboxRunner

FIXTURE_DIR = Path(__file__).resolve().parents[1] / "fixtures" / "synthetic_booking"
SKILLS_DIR = Path(__file__).resolve().parents[2] / "skills"
PINNED_NODE_IMAGE = "node@sha256:1314fb30ec37592d5845e5a160d522c0e680972aa534549940b8d73bde88481a"


class _ScriptedModel(BaseChatModel):
    responses: list[AIMessage]
    idx: int = 0

    @property
    def _llm_type(self) -> str:
        return "scripted"

    def bind_tools(self, tools: Any, **kwargs: Any) -> _ScriptedModel:
        return self

    def _generate(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: Any = None,
        **kwargs: Any,
    ) -> ChatResult:
        msg = self.responses[self.idx]
        self.idx += 1
        return ChatResult(generations=[ChatGeneration(message=msg)])


class _StubSandboxRunner(DockerSandboxRunner):
    """Stub runner simulating container test execution without Docker daemon."""

    def __init__(self, *, gate_exit_codes: list[int]) -> None:
        super().__init__(container_uid_gid="1000:1000")
        self._gate_exit_codes = list(gate_exit_codes)
        self.calls: list[list[str]] = []

    def check_available(self) -> str:
        return "stub-28.0"

    def list_managed_containers(self, run_id: str | None = None) -> list[str]:
        return []

    def list_managed_networks(self, run_id: str | None = None) -> list[str]:
        return []

    def list_managed_volumes(
        self, run_id: str | None = None, *, generation: int | None = None
    ) -> list[str]:
        return []

    def cleanup_orphans(self, run_id: str | None = None) -> list[str]:
        return []

    def execute_in_container(
        self,
        *,
        run_id: str,
        role: Any,
        workspace_dir: Path,
        command_argv: list[str],
        profile: RepositoryProfile,
        read_only_workspace: bool,
        timeout_seconds: int | None = None,
        allow_network: bool = False,
        network_name: str | None = None,
        extra_env: Any = None,
        secrets_to_redact: Any = (),
        max_output_bytes: int = 65536,
    ) -> CommandOutput:
        self.calls.append(list(command_argv))
        code = self._gate_exit_codes.pop(0) if self._gate_exit_codes else 1
        return CommandOutput(
            argv=list(command_argv),
            exit_code=code,
            stdout="ran test",
            stderr="" if code == 0 else "AssertionError: expected throw",
            duration_seconds=0.05,
        )


def _setup_repo(tmp_path: Path) -> tuple[Path, str]:
    repo_dir = tmp_path / "upstream"
    shutil.copytree(FIXTURE_DIR, repo_dir)
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "GIT_AUTHOR_NAME": "Test",
        "GIT_AUTHOR_EMAIL": "t@example.com",
        "GIT_COMMITTER_NAME": "Test",
        "GIT_COMMITTER_EMAIL": "t@example.com",
    }
    subprocess.run(["git", "init", "-b", "main"], cwd=repo_dir, capture_output=True, check=True)
    subprocess.run(["git", "add", "."], cwd=repo_dir, capture_output=True, check=True)
    subprocess.run(
        ["git", "commit", "-m", "buggy baseline"],
        cwd=repo_dir,
        env=env,
        capture_output=True,
        check=True,
    )
    sha = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=repo_dir,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    return repo_dir, sha


def _profile() -> RepositoryProfile:
    return RepositoryProfile.model_validate(
        {
            "schema_version": 1,
            "repository_id": "synthetic-booking",
            "remote": "https://gitlab.example.com/team/synthetic-booking.git",
            "base_branch": "main",
            "runtime_image": PINNED_NODE_IMAGE,
            "checks": [{"name": "unit", "argv": ["node", "--test", "tests/unit.test.ts"]}],
            "reproduction_runner": ["node", "--test"],
            "skills": ["common/testing"],
            "allowed_write_paths": ["tests"],
        }
    )


def _request(run_id: str, sha: str) -> RunRequest:
    return RunRequest.model_validate(
        {
            "schema_version": 1,
            "run_id": run_id,
            "repository_id": "synthetic-booking",
            "base_commit_override": sha,
            "issue": {
                "id": "BUG-1",
                "title": "Overbooking allowed",
                "description": "reserveBeds allows requesting more beds than available",
            },
        }
    )


def test_vertical_slice_reproduces_and_freezes_evidence(tmp_path: Path) -> None:
    repo_dir, sha = _setup_repo(tmp_path)
    runner = _StubSandboxRunner(gate_exit_codes=[1, 1])  # agent run_reproduction + evidence_gate
    model = _ScriptedModel(
        responses=[
            AIMessage(
                content="",
                tool_calls=[
                    {"name": "read_file", "args": {"path": "src/booking.ts"}, "id": "t1"},
                    {
                        "name": "write_reproduction",
                        "args": {
                            "relative_path": "tests/repro.test.ts",
                            "content": "assert.throws(() => {});\n",
                        },
                        "id": "t2",
                    },
                ],
            ),
            AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "run_reproduction",
                        "args": {"test_path": "tests/repro.test.ts"},
                        "id": "t3",
                    }
                ],
            ),
            AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "InvestigationOutput",
                        "args": {
                            "summary": "Confirmed overbooking in src/booking.ts",
                            "confirmed_facts": ["availableBeds <= 0 checked on line 10"],
                            "hypotheses": [
                                {
                                    "description": "Wrong upper bound check",
                                    "supporting_evidence": ["src/booking.ts:10"],
                                    "missing_or_contradicting": [],
                                    "confidence": "HIGH",
                                    "validation_experiment": "Run tests/repro.test.ts",
                                    "status": "SUPPORTED",
                                }
                            ],
                            "root_cause": "Checks <= 0 instead of < requestedBeds",
                            "reproduction_test_path": "tests/repro.test.ts",
                            "missing_information": [],
                            "recommended_next_steps": ["Fix comparison"],
                        },
                        "id": "t4",
                    }
                ],
            ),
        ]
    )

    artifacts = ArtifactStore(tmp_path / "artifacts")
    deps = WorkflowDependencies(
        config=EngineConfig(artifacts_dir=tmp_path / "artifacts", skills_dir=SKILLS_DIR),
        artifacts=artifacts,
        runner=runner,
        workspace_root=tmp_path / "workspaces",
        model=model,
        allow_local_remote=True,
        remote_override=f"file://{repo_dir}",
        stop_after_reproduction=True,
    )

    result = run_bugfix_workflow(
        _request("run-unit-v1", sha),
        _profile(),
        deps,
        checkpointer=InMemorySaver(),
    )

    assert result.outcome == Outcome.RESEARCH_COMPLETED
    assert result.reproduction_status == ReproductionStatus.REPRODUCED
    assert result.base_commit == sha
    assert len(runner.calls) == 2
    assert any(a.kind == "frozen_reproduction" for a in result.artifacts)
    assert any(a.kind == "report" for a in result.artifacts)
    assert not (tmp_path / "workspaces" / "run-unit-v1").exists()


def test_vertical_slice_retries_when_gate_passes_and_falls_back(tmp_path: Path) -> None:
    repo_dir, sha = _setup_repo(tmp_path)
    runner = _StubSandboxRunner(gate_exit_codes=[0, 0])  # passes on baseline -> gate rejects

    def _attempt_msgs() -> list[AIMessage]:
        return [
            AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "write_reproduction",
                        "args": {
                            "relative_path": "tests/pass.test.ts",
                            "content": "assert.equal(1, 1);\n",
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
                            "summary": "Could not fail on baseline",
                            "confirmed_facts": ["Test exited 0"],
                            "hypotheses": [
                                {
                                    "description": "Missing input trigger",
                                    "supporting_evidence": [],
                                    "missing_or_contradicting": ["Baseline exited 0"],
                                    "confidence": "LOW",
                                    "validation_experiment": "Try larger inputs",
                                    "status": "INCONCLUSIVE",
                                }
                            ],
                            "reproduction_test_path": "tests/pass.test.ts",
                            "missing_information": [],
                            "recommended_next_steps": ["Check logs"],
                        },
                        "id": "w2",
                    }
                ],
            ),
        ]

    model = _ScriptedModel(responses=_attempt_msgs() + _attempt_msgs())
    deps = WorkflowDependencies(
        config=EngineConfig(artifacts_dir=tmp_path / "artifacts", skills_dir=SKILLS_DIR),
        artifacts=ArtifactStore(tmp_path / "artifacts"),
        runner=runner,
        workspace_root=tmp_path / "workspaces",
        model=model,
        allow_local_remote=True,
        remote_override=f"file://{repo_dir}",
        max_investigation_attempts=2,
        stop_after_reproduction=True,
    )

    result = run_bugfix_workflow(
        _request("run-unit-v2", sha),
        _profile(),
        deps,
        checkpointer=InMemorySaver(),
    )

    assert result.outcome == Outcome.RESEARCH_COMPLETED
    assert result.reproduction_status == ReproductionStatus.NOT_REPRODUCED
    assert len(result.checks) == 2
    assert result.usage.model_calls == 4
