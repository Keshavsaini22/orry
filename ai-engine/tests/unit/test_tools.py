"""Unit tests for static tools and centralized ToolGateway security policies."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

from orrry.ai.tools import GuardedToolExecutor, WorkspaceToolKit
from orrry.config import BudgetConfig, RepositoryProfile
from orrry.security import RunBudgetEnforcer
from orrry.storage import ArtifactStore
from orrry.workspace import DockerSandboxRunner

PINNED_NODE_IMAGE = "node@sha256:1314fb30ec37592d5845e5a160d522c0e680972aa534549940b8d73bde88481a"


def _profile() -> RepositoryProfile:
    return RepositoryProfile.model_validate(
        {
            "schema_version": 1,
            "repository_id": "sample-service",
            "remote": "https://gitlab.example.com/team/sample-service.git",
            "base_branch": "main",
            "runtime_image": PINNED_NODE_IMAGE,
            "checks": [{"name": "unit", "argv": ["node", "--test"], "required": True}],
            "allowed_write_paths": ["tests"],
        }
    )


def _init_sample_workspace(tmp_path: Path) -> tuple[Path, Path]:
    baseline = tmp_path / "baseline"
    (baseline / "src").mkdir(parents=True)
    (baseline / "tests").mkdir(parents=True)
    (baseline / "src" / "app.ts").write_text("export const x = 1;\nexport const y = 2;\n")
    (baseline / "src" / "bin.dat").write_bytes(b"\x00\x01\x02")
    subprocess.run(
        ["git", "init", "-b", "main"],
        cwd=baseline,
        capture_output=True,
        check=True,
    )
    subprocess.run(
        ["git", "add", "."],
        cwd=baseline,
        capture_output=True,
        check=True,
    )
    subprocess.run(
        ["git", "commit", "-m", "initial commit"],
        cwd=baseline,
        env={
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "GIT_AUTHOR_NAME": "Test",
            "GIT_AUTHOR_EMAIL": "t@example.com",
            "GIT_COMMITTER_NAME": "Test",
            "GIT_COMMITTER_EMAIL": "t@example.com",
        },
        capture_output=True,
        check=True,
    )
    repro = tmp_path / "repro"
    repro.mkdir()
    return baseline, repro


def _make_toolkit(
    tmp_path: Path,
    baseline: Path,
    repro: Path,
    *,
    role: str = "investigate",
    lock_ok: bool = True,
) -> tuple[GuardedToolExecutor, WorkspaceToolKit]:
    executor = GuardedToolExecutor(
        run_id="run-tools-1",
        role=role,  # type: ignore[arg-type]
        stage=role,
        baseline_dir=baseline,
        reproduction_dir=repro,
        profile=_profile(),
        budget=RunBudgetEnforcer(BudgetConfig(max_output_bytes=1024)),
        artifacts=ArtifactStore(tmp_path / "artifacts"),
        runner=DockerSandboxRunner(container_uid_gid="1000:1000"),
        secrets_to_redact=["top-secret-token"],
        lock_health_check=lambda: lock_ok,
    )
    return executor, WorkspaceToolKit(executor)


def test_read_search_list_and_history_tools_work_and_block_escapes(tmp_path: Path) -> None:
    baseline, repro = _init_sample_workspace(tmp_path)
    _, gw = _make_toolkit(tmp_path, baseline, repro)

    listed = gw.list_files()
    assert "src/app.ts" in listed
    assert ".git/" not in listed

    content = gw.read_file("src/app.ts", start_line=1, end_line=2)
    assert "1: export const x = 1;" in content
    assert "2: export const y = 2;" in content

    matches = gw.search_code("export const y")
    assert "src/app.ts:2:export const y = 2;" in matches

    hist = gw.read_history(max_commits=5)
    assert "initial commit" in hist

    # Security denials
    assert "POLICY_DENIED" in gw.read_file("../outside.txt")
    assert "POLICY_DENIED" in gw.read_file(".git/HEAD")
    assert "POLICY_DENIED" in gw.read_file("src/bin.dat")

    # Symlink blocked
    outside = tmp_path / "secret.txt"
    outside.write_text("nope")
    (baseline / "src" / "leak.txt").symlink_to(outside)
    assert "POLICY_DENIED" in gw.read_file("src/leak.txt")


def test_write_reproduction_enforces_allowed_paths_and_role_permissions(tmp_path: Path) -> None:
    baseline, repro = _init_sample_workspace(tmp_path)
    executor, gw = _make_toolkit(tmp_path, baseline, repro, role="investigate")

    res = gw.write_reproduction("tests/repro.test.ts", "console.log('repro');\n")
    assert "Wrote reproduction file tests/repro.test.ts" in res
    assert (repro / "tests" / "repro.test.ts").is_file()
    assert not (baseline / "tests" / "repro.test.ts").exists()
    assert len(executor.evidence_refs) == 1

    # Outside allowed_write_paths ("tests") is denied
    assert "POLICY_DENIED" in gw.write_reproduction("src/app.ts", "hacked")
    # Protected config file denied even if inside tests
    assert "POLICY_DENIED" in gw.write_reproduction("tests/.env", "SECRET=1")

    # Read-only review role cannot write or run checks
    _, review_gw = _make_toolkit(tmp_path, baseline, repro, role="review")
    assert "POLICY_DENIED" in review_gw.write_reproduction("tests/x.ts", "x")
    assert "POLICY_DENIED" in review_gw.run_check("unit")


def test_gateway_blocks_calls_if_lock_connection_is_lost(tmp_path: Path) -> None:
    baseline, repro = _init_sample_workspace(tmp_path)
    executor, gw = _make_toolkit(tmp_path, baseline, repro, lock_ok=False)

    out = gw.list_files()
    assert "POLICY_DENIED" in out
    assert "Advisory run lock connection lost" in out
    assert executor.audit_log[-1].status == "denied"
    assert executor.budget.snapshot().tool_calls == 0


def test_run_reproduction_requires_reproduction_runner_config(tmp_path: Path) -> None:
    baseline, repro = _init_sample_workspace(tmp_path)
    _, gw = _make_toolkit(tmp_path, baseline, repro)
    (repro / "tests").mkdir(parents=True, exist_ok=True)
    (repro / "tests" / "repro.test.ts").write_text("assert(false);\n")

    out = gw.run_reproduction("tests/repro.test.ts")
    assert "POLICY_DENIED" in out
    assert "reproduction_runner" in out


def test_apply_patch_inspect_diff_and_role_isolation(tmp_path: Path) -> None:
    baseline, repro = _init_sample_workspace(tmp_path)
    candidate = tmp_path / "candidate"
    import shutil

    shutil.copytree(baseline, candidate)
    profile = _profile().model_copy(update={"allowed_write_paths": ["src", "tests"]})

    impl_exec = GuardedToolExecutor(
        run_id="run-tools-2",
        role="implement",
        stage="implement",
        baseline_dir=baseline,
        candidate_dir=candidate,
        frozen_repro_path="tests/repro.test.ts",
        profile=profile,
        budget=RunBudgetEnforcer(BudgetConfig(max_output_bytes=4096)),
        artifacts=ArtifactStore(tmp_path / "artifacts"),
        runner=DockerSandboxRunner(container_uid_gid="1000:1000"),
    )
    impl_gw = WorkspaceToolKit(impl_exec)

    # Cannot modify frozen reproduction test
    assert "POLICY_DENIED" in impl_gw.apply_patch("tests/repro.test.ts", "", "tampered")
    # Valid exact edit succeeds and shows up in inspect_diff and read_file
    assert "Updated src/app.ts" in impl_gw.apply_patch(
        "src/app.ts", "export const x = 1;", "export const x = 42;"
    )
    assert "export const x = 42;" in impl_gw.read_file("src/app.ts")
    diff_out = impl_gw.inspect_diff()
    assert "+export const x = 42;" in diff_out

    # Review role can inspect_diff but cannot apply_patch or run_check
    rev_exec = GuardedToolExecutor(
        run_id="run-tools-2",
        role="review",
        stage="review",
        baseline_dir=baseline,
        candidate_dir=candidate,
        profile=profile,
        budget=RunBudgetEnforcer(BudgetConfig(max_output_bytes=4096)),
        artifacts=ArtifactStore(tmp_path / "artifacts"),
        runner=DockerSandboxRunner(container_uid_gid="1000:1000"),
    )
    rev_gw = WorkspaceToolKit(rev_exec)
    assert "+export const x = 42;" in rev_gw.inspect_diff()
    assert "POLICY_DENIED" in rev_gw.apply_patch("src/app.ts", "42", "99")
    assert "POLICY_DENIED" in rev_gw.run_check("unit")
