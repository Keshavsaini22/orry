"""Unit tests for full 3-agent Phase 1 workflow (Investigate -> Fix -> Verify -> Review)."""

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
from orrry.domain import Outcome, ReproductionStatus, ReviewVerdict, RunRequest
from orrry.storage import ArtifactStore
from orrry.workflow import WorkflowDependencies, run_bugfix_workflow
from orrry.workspace import CommandOutput, DockerSandboxRunner

FIXTURE_DIR = Path(__file__).resolve().parents[1] / "fixtures" / "synthetic_booking"
SKILLS_DIR = Path(__file__).resolve().parents[2] / "skills"
PINNED_NODE_IMAGE = "node@sha256:1314fb30ec37592d5845e5a160d522c0e680972aa534549940b8d73bde88481a"


class _DynamicScriptedModel(BaseChatModel):
    """Scripted model that can inspect prompt inputs (e.g. extract candidate_hash for review)."""

    handler: Any

    @property
    def _llm_type(self) -> str:
        return "dynamic-scripted"

    def bind_tools(self, tools: Any, **kwargs: Any) -> _DynamicScriptedModel:
        return self

    def _generate(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: Any = None,
        **kwargs: Any,
    ) -> ChatResult:
        msg = self.handler(messages)
        return ChatResult(generations=[ChatGeneration(message=msg)])


class _FullPipelineStubRunner(DockerSandboxRunner):
    """Executes real node if available? No: deterministic check simulation on workspace files."""

    def __init__(self) -> None:
        super().__init__(container_uid_gid="1000:1000")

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
        booking_src = (workspace_dir / "src" / "booking.ts").read_text(encoding="utf-8")
        fixed = "room.availableBeds < requestedBeds" in booking_src
        if "tests/repro.test.ts" in command_argv:
            return CommandOutput(
                argv=list(command_argv),
                exit_code=0 if fixed else 1,
                stdout="# tests 1\n# pass 1\n" if fixed else "",
                stderr="" if fixed else "AssertionError: missing throw",
                duration_seconds=0.05,
            )
        return CommandOutput(
            argv=list(command_argv),
            exit_code=0,
            stdout="# tests 2\n# pass 2\n",
            stderr="",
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
            "allowed_write_paths": ["src", "tests"],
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


def _extract_candidate_hash(messages: list[BaseMessage]) -> str:
    for msg in messages:
        text = str(msg.content)
        for line in text.splitlines():
            if line.startswith("Exact candidate_hash to include in ReviewReport: "):
                return line.split(": ", 1)[1].strip()
    raise AssertionError("candidate_hash not found in review prompt")


def test_full_pipeline_produces_verified_candidate_after_review_retry(tmp_path: Path) -> None:
    repo_dir, sha = _setup_repo(tmp_path)
    runner = _FullPipelineStubRunner()
    step = {"inv_done": False, "fix_round": 0, "rev_round": 0, "substep": 0}

    def handler(messages: list[BaseMessage]) -> AIMessage:
        first_user = str(messages[1].content) if len(messages) > 1 else ""

        # Review stage
        if "Independently review this candidate patch" in first_user:
            cand_hash = _extract_candidate_hash(messages)
            step["rev_round"] += 1
            if step["rev_round"] == 1:
                return AIMessage(
                    content="",
                    tool_calls=[
                        {
                            "name": "ReviewReport",
                            "args": {
                                "verdict": "CHANGES_REQUIRED",
                                "candidate_hash": cand_hash,
                                "summary": "Add regression test covering multi-bed rejection.",
                                "findings": [
                                    {
                                        "severity": "BLOCKING",
                                        "category": "tests",
                                        "file_path": "tests/unit.test.ts",
                                        "line": 1,
                                        "evidence": "Only single-bed rejection tested",
                                        "explanation": "Missing regression test in unit suite",
                                        "recommendation": "Add test for requestedBeds > available",
                                    }
                                ],
                            },
                            "id": "rev-1",
                        }
                    ],
                )
            return AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "ReviewReport",
                        "args": {
                            "verdict": "APPROVED",
                            "candidate_hash": cand_hash,
                            "summary": "Minimal fix with regression test verified.",
                            "findings": [],
                        },
                        "id": "rev-2",
                    }
                ],
            )

        # Implementation stage
        if "Implement the smallest safe fix" in first_user:
            if len(messages) == 2:
                step["fix_round"] += 1
                if step["fix_round"] == 1:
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
                                "id": "fix-1",
                            }
                        ],
                    )
                old_line = (
                    '  assert.throws(() => reserveBeds({ id: "room-1", availableBeds: 0 }, 1));\n'
                )
                new_line = (
                    '  assert.throws(() => reserveBeds({ id: "room-1", availableBeds: 2 }, 3));\n'
                )
                return AIMessage(
                    content="",
                    tool_calls=[
                        {
                            "name": "apply_patch",
                            "args": {
                                "relative_path": "tests/unit.test.ts",
                                "old_text": (
                                    'test("rejects reservation when room has zero beds", () => {\n'
                                    + old_line
                                    + "});"
                                ),
                                "new_text": (
                                    'test("rejects reservation when room has zero beds", () => {\n'
                                    + old_line
                                    + "});\n\n"
                                    'test("rejects overbooking", () => {\n' + new_line + "});"
                                ),
                            },
                            "id": "fix-2",
                        }
                    ],
                )
            return AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "ImplementationOutput",
                        "args": {
                            "plan_summary": "Enforce upper bound in reserveBeds",
                            "change_summary": "Updated guard and added overbooking unit test.",
                            "modified_files": ["src/booking.ts", "tests/unit.test.ts"],
                            "tests_added_or_updated": ["tests/unit.test.ts"],
                            "risks": [],
                            "assumptions": [],
                        },
                        "id": f"impl-out-{step['fix_round']}",
                    }
                ],
            )

        # Investigation stage
        if not step["inv_done"]:
            step["inv_done"] = True
            return AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "write_reproduction",
                        "args": {
                            "relative_path": "tests/repro.test.ts",
                            "content": "assert.throws(() => reserveBeds({id:'r'},3));\n",
                        },
                        "id": "inv-w1",
                    }
                ],
            )
        return AIMessage(
            content="",
            tool_calls=[
                {
                    "name": "InvestigationOutput",
                    "args": {
                        "summary": "Reproduced overbooking in src/booking.ts",
                        "confirmed_facts": ["availableBeds <= 0 checked"],
                        "hypotheses": [
                            {
                                "description": "Missing < requestedBeds check",
                                "supporting_evidence": ["src/booking.ts:10"],
                                "missing_or_contradicting": [],
                                "confidence": "HIGH",
                                "validation_experiment": "tests/repro.test.ts",
                                "status": "SUPPORTED",
                            }
                        ],
                        "root_cause": "reserveBeds checks <= 0 instead of < requestedBeds",
                        "reproduction_test_path": "tests/repro.test.ts",
                        "missing_information": [],
                        "recommended_next_steps": ["Check < requestedBeds"],
                    },
                    "id": "inv-out",
                }
            ],
        )

    artifacts = ArtifactStore(tmp_path / "artifacts")
    deps = WorkflowDependencies(
        config=EngineConfig(artifacts_dir=tmp_path / "artifacts", skills_dir=SKILLS_DIR),
        artifacts=artifacts,
        runner=runner,
        workspace_root=tmp_path / "workspaces",
        model=_DynamicScriptedModel(handler=handler),
        allow_local_remote=True,
        remote_override=f"file://{repo_dir}",
    )

    result = run_bugfix_workflow(
        _request("run-full-1", sha),
        _profile(),
        deps,
        checkpointer=InMemorySaver(),
    )

    assert result.outcome == Outcome.VERIFIED_CANDIDATE
    assert result.reproduction_status == ReproductionStatus.REPRODUCED
    assert result.base_commit == sha
    assert result.candidate_hash is not None
    assert result.patch_ref is not None
    assert result.review is not None
    assert result.review.verdict == ReviewVerdict.APPROVED
    assert result.review.candidate_hash == result.candidate_hash
    assert result.usage.fix_attempts == 2
    assert any(a.kind == "patch" for a in result.artifacts)
    assert any(a.kind == "review" for a in result.artifacts)
    assert (artifacts.run_dir("run-full-1") / "result.json").is_file()
    assert (artifacts.run_dir("run-full-1") / "report.md").is_file()


def test_mismatched_review_candidate_hash_blocks_verified_candidate(tmp_path: Path) -> None:
    repo_dir, sha = _setup_repo(tmp_path)
    runner = _FullPipelineStubRunner()
    inv_done = {"v": False}

    def handler(messages: list[BaseMessage]) -> AIMessage:
        first_user = str(messages[1].content) if len(messages) > 1 else ""
        if "Independently review this candidate patch" in first_user:
            # Model returns wrong/stale candidate_hash -> workflow must reject APPROVED!
            return AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "ReviewReport",
                        "args": {
                            "verdict": "APPROVED",
                            "candidate_hash": "0" * 64,
                            "summary": "Stale approval",
                            "findings": [],
                        },
                        "id": "rev-bad",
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
                            "id": "fix-1",
                        }
                    ],
                )
            return AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "ImplementationOutput",
                        "args": {
                            "plan_summary": "Fix guard",
                            "change_summary": "Fixed guard",
                            "modified_files": ["src/booking.ts"],
                        },
                        "id": "impl-out",
                    }
                ],
            )
        if not inv_done["v"]:
            inv_done["v"] = True
            return AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "write_reproduction",
                        "args": {
                            "relative_path": "tests/repro.test.ts",
                            "content": "assert.throws(() => {});\n",
                        },
                        "id": "inv-w",
                    }
                ],
            )
        return AIMessage(
            content="",
            tool_calls=[
                {
                    "name": "InvestigationOutput",
                    "args": {
                        "summary": "Reproduced",
                        "root_cause": "Bad guard",
                        "reproduction_test_path": "tests/repro.test.ts",
                    },
                    "id": "inv-out",
                }
            ],
        )

    deps = WorkflowDependencies(
        config=EngineConfig(artifacts_dir=tmp_path / "artifacts", skills_dir=SKILLS_DIR),
        artifacts=ArtifactStore(tmp_path / "artifacts"),
        runner=runner,
        workspace_root=tmp_path / "workspaces",
        model=_DynamicScriptedModel(handler=handler),
        allow_local_remote=True,
        remote_override=f"file://{repo_dir}",
    )

    result = run_bugfix_workflow(
        _request("run-full-2", sha),
        _profile(),
        deps,
        checkpointer=InMemorySaver(),
    )
    assert result.outcome == Outcome.RESEARCH_COMPLETED
    assert result.review is not None
    assert result.review.verdict == ReviewVerdict.INCONCLUSIVE
    assert any("candidate_hash mismatch" in lim for lim in result.limitations)
