"""Unit tests for independent candidate verification and diff integrity checks."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path
from typing import Any

from orrry.config import RepositoryProfile
from orrry.domain import CheckStatus
from orrry.storage import ArtifactStore
from orrry.workspace import (
    CommandOutput,
    DockerSandboxRunner,
    validate_candidate_diff,
    verify_candidate_patch_and_checks,
)

PINNED_NODE_IMAGE = "node@sha256:1314fb30ec37592d5845e5a160d522c0e680972aa534549940b8d73bde88481a"


class _VerifyStubRunner(DockerSandboxRunner):
    def __init__(self, *, outputs: list[CommandOutput]) -> None:
        super().__init__(container_uid_gid="1000:1000")
        self._outputs = list(outputs)
        self.invocations: list[list[str]] = []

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
        self.invocations.append(list(command_argv))
        return self._outputs.pop(0)


def _init_candidate_repo(tmp_path: Path) -> Path:
    cand = tmp_path / "candidate"
    (cand / "src").mkdir(parents=True)
    (cand / "tests").mkdir(parents=True)
    (cand / "src" / "app.ts").write_text("export const v = 1;\n", encoding="utf-8")
    (cand / "tests" / "unit.test.ts").write_text("assert(true);\n", encoding="utf-8")
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "GIT_AUTHOR_NAME": "Test",
        "GIT_AUTHOR_EMAIL": "t@example.com",
        "GIT_COMMITTER_NAME": "Test",
        "GIT_COMMITTER_EMAIL": "t@example.com",
    }
    subprocess.run(["git", "init", "-b", "main"], cwd=cand, capture_output=True, check=True)
    subprocess.run(["git", "add", "."], cwd=cand, capture_output=True, check=True)
    subprocess.run(
        ["git", "commit", "-m", "base"],
        cwd=cand,
        env=env,
        capture_output=True,
        check=True,
    )
    return cand


def _profile() -> RepositoryProfile:
    return RepositoryProfile.model_validate(
        {
            "schema_version": 1,
            "repository_id": "sample-service",
            "remote": "https://gitlab.example.com/team/sample-service.git",
            "base_branch": "main",
            "runtime_image": PINNED_NODE_IMAGE,
            "checks": [
                {"name": "unit", "argv": ["node", "--test", "tests/unit.test.ts"], "required": True}
            ],
            "reproduction_runner": ["node", "--test"],
            "allowed_write_paths": ["src", "tests"],
        }
    )


def test_validate_candidate_diff_blocks_frozen_test_and_protected_files(tmp_path: Path) -> None:
    cand = _init_candidate_repo(tmp_path)
    profile = _profile()

    violations = validate_candidate_diff(
        candidate_dir=cand,
        changed_files=["tests/repro.test.ts", "pyproject.toml"],
        diff_text="diff --git a/tests/repro.test.ts b/tests/repro.test.ts",
        profile=profile,
        frozen_repro_path="tests/repro.test.ts",
    )
    assert any("frozen reproduction" in v for v in violations)
    assert any("protected" in v for v in violations)


def test_verify_candidate_passes_when_red_to_green_and_required_checks_pass(
    tmp_path: Path,
) -> None:
    cand = _init_candidate_repo(tmp_path)
    (cand / "src" / "app.ts").write_text("export const v = 2;\n", encoding="utf-8")

    artifacts = ArtifactStore(tmp_path / "artifacts")
    frozen_ref = artifacts.write_text(
        "run-v1",
        artifact_id="frozen-1",
        kind="frozen_reproduction",
        relative_path="frozen/repro.test.ts",
        text="assert.equal(v, 2);\n",
    )
    runner = _VerifyStubRunner(
        outputs=[
            CommandOutput(
                argv=["node", "--test", "tests/repro.test.ts"],
                exit_code=0,
                stdout="# tests 1\n# pass 1\n",
                stderr="",
                duration_seconds=0.1,
            ),
            CommandOutput(
                argv=["node", "--test", "tests/unit.test.ts"],
                exit_code=0,
                stdout="# tests 2\n# pass 2\n",
                stderr="",
                duration_seconds=0.1,
            ),
        ]
    )

    outcome = verify_candidate_patch_and_checks(
        run_id="run-v1",
        attempt=1,
        candidate_dir=cand,
        workspace_parent=tmp_path / "ws",
        profile=_profile(),
        artifacts=artifacts,
        runner=runner,
        frozen_repro_path="tests/repro.test.ts",
        frozen_repro_artifact=frozen_ref,
    )

    assert outcome.passed is True
    assert len(outcome.candidate_hash) == 64
    assert [c.status for c in outcome.checks] == [CheckStatus.PASS, CheckStatus.PASS]
    assert runner.invocations[0] == ["node", "--test", "tests/repro.test.ts"]


def test_verify_candidate_detects_zero_tests_and_tampered_frozen_artifact(
    tmp_path: Path,
) -> None:
    cand = _init_candidate_repo(tmp_path)
    (cand / "src" / "app.ts").write_text("export const v = 2;\n", encoding="utf-8")

    artifacts = ArtifactStore(tmp_path / "artifacts")
    frozen_ref = artifacts.write_text(
        "run-v2",
        artifact_id="frozen-1",
        kind="frozen_reproduction",
        relative_path="frozen/repro.test.ts",
        text="assert.equal(v, 2);\n",
    )
    runner = _VerifyStubRunner(
        outputs=[
            CommandOutput(
                argv=["node", "--test", "tests/repro.test.ts"],
                exit_code=0,
                stdout="# tests 0\n# pass 0\n",
                stderr="",
                duration_seconds=0.1,
            ),
            CommandOutput(
                argv=["node", "--test", "tests/unit.test.ts"],
                exit_code=0,
                stdout="# tests 1\n# pass 1\n",
                stderr="",
                duration_seconds=0.1,
            ),
        ]
    )

    zero_outcome = verify_candidate_patch_and_checks(
        run_id="run-v2",
        attempt=1,
        candidate_dir=cand,
        workspace_parent=tmp_path / "ws",
        profile=_profile(),
        artifacts=artifacts,
        runner=runner,
        frozen_repro_path="tests/repro.test.ts",
        frozen_repro_artifact=frozen_ref,
    )
    assert zero_outcome.passed is False
    assert any("zero tests" in reason.lower() for reason in zero_outcome.failure_reasons)

    # Tampered frozen artifact on disk is rejected before execution
    tampered_path = artifacts.resolve_artifact_path("run-v2", frozen_ref.relative_path)
    shutil.copyfile(cand / "src" / "app.ts", tampered_path)
    tampered_outcome = verify_candidate_patch_and_checks(
        run_id="run-v2",
        attempt=2,
        candidate_dir=cand,
        workspace_parent=tmp_path / "ws",
        profile=_profile(),
        artifacts=artifacts,
        runner=runner,
        frozen_repro_path="tests/repro.test.ts",
        frozen_repro_artifact=frozen_ref,
    )
    assert tampered_outcome.passed is False
    assert any("integrity verification" in reason for reason in tampered_outcome.failure_reasons)
