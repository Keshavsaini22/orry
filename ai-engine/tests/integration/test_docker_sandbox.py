"""Integration tests for Git snapshot pinning and hardened Docker execution."""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
from pathlib import Path

import pytest

from orrry.config import RepositoryProfile
from orrry.workspace import (
    DockerSandboxRunner,
    SandboxError,
    SandboxSecurityError,
    clone_and_pin_snapshot,
    copy_snapshot_to_writable_workspace,
    remove_tree_force,
)

FIXTURE_DIR = Path(__file__).resolve().parents[1] / "fixtures" / "synthetic_booking"
TEST_WORKSPACE_ROOT = Path(__file__).resolve().parents[2] / "var" / "test_workspaces"
PINNED_NODE_IMAGE = "node@sha256:1314fb30ec37592d5845e5a160d522c0e680972aa534549940b8d73bde88481a"


def _git(args: list[str], cwd: Path) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=cwd,
        env={
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "GIT_AUTHOR_NAME": "Orrry Test",
            "GIT_AUTHOR_EMAIL": "test@example.com",
            "GIT_COMMITTER_NAME": "Orrry Test",
            "GIT_COMMITTER_EMAIL": "test@example.com",
        },
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _create_git_fixture_with_future_fix(tmp_path: Path) -> tuple[Path, str, str]:
    repo_dir = tmp_path / "upstream_repo"
    shutil.copytree(FIXTURE_DIR, repo_dir)
    _git(["init", "-b", "main"], cwd=repo_dir)
    _git(["add", "."], cwd=repo_dir)
    _git(["commit", "-m", "buggy baseline"], cwd=repo_dir)
    buggy_sha = _git(["rev-parse", "HEAD"], cwd=repo_dir)

    # Second commit represents a future fix that MUST be hidden from pinned snapshot.
    booking_ts = repo_dir / "src" / "booking.ts"
    fixed_src = booking_ts.read_text(encoding="utf-8").replace(
        "if (room.availableBeds <= 0)",
        "if (room.availableBeds < requestedBeds)",
    )
    booking_ts.write_text(fixed_src, encoding="utf-8")
    _git(["add", "src/booking.ts"], cwd=repo_dir)
    _git(["commit", "-m", "future fix"], cwd=repo_dir)
    fix_sha = _git(["rev-parse", "HEAD"], cwd=repo_dir)

    return repo_dir, buggy_sha, fix_sha


def _require_docker() -> DockerSandboxRunner:
    runner = DockerSandboxRunner()
    try:
        runner.check_available()
    except SandboxError as exc:
        pytest.skip(f"Docker runner unavailable in current environment: {exc}")
    runner.cleanup_orphans()
    return runner


def _fixture_profile() -> RepositoryProfile:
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
            "secret_refs": ["TEST_FIXTURE_VAR"],
        }
    )


def test_pinned_snapshot_strips_remotes_and_hides_future_commits(tmp_path: Path) -> None:
    repo_dir, buggy_sha, fix_sha = _create_git_fixture_with_future_fix(tmp_path)
    snap_root = tmp_path / "run-snap"

    snapshot = clone_and_pin_snapshot(
        repository_id="synthetic-booking",
        remote=f"file://{repo_dir}",
        base_branch="main",
        dest_dir=snap_root,
        base_commit_override=buggy_sha,
        allow_local_remote=True,
        hide_future_commits=True,
    )
    try:
        assert snapshot.base_commit == buggy_sha
        # Origin remote was removed so container tools cannot fetch/push upstream.
        remotes = _git(["remote"], cwd=snapshot.baseline_dir)
        assert remotes == ""

        # Future fix commit must not exist in pruned snapshot object database.
        cat = subprocess.run(
            ["git", "cat-file", "-e", fix_sha],
            cwd=snapshot.baseline_dir,
            capture_output=True,
            check=False,
        )
        assert cat.returncode != 0

        # Writable copy preserves source at buggy commit.
        repro_ws = copy_snapshot_to_writable_workspace(snapshot, tmp_path / "repro")
        assert "room.availableBeds <= 0" in (repro_ws / "src" / "booking.ts").read_text(
            encoding="utf-8"
        )
    finally:
        remove_tree_force(snap_root)


def test_docker_sandbox_runs_fixture_enforces_security_and_kills_timeouts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runner = _require_docker()
    monkeypatch.setenv("ORRRY_DATABASE_DSN", "postgresql://secret:pass@db:5432/orrry")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-secret-host-key")

    TEST_WORKSPACE_ROOT.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=TEST_WORKSPACE_ROOT) as tmp_dir_str:
        ws_root = Path(tmp_dir_str)
        repo_dir, buggy_sha, _ = _create_git_fixture_with_future_fix(ws_root)
        snap_root = ws_root / "run-docker"
        snapshot = clone_and_pin_snapshot(
            repository_id="synthetic-booking",
            remote=f"file://{repo_dir}",
            base_branch="main",
            dest_dir=snap_root,
            base_commit_override=buggy_sha,
            allow_local_remote=True,
        )
        profile = _fixture_profile()

        try:
            # 1. Existing unit test passes on read-only baseline mount.
            unit_res = runner.run_profile_check(
                run_id="run-sec-1",
                role="baseline",
                workspace_dir=snapshot.baseline_dir,
                profile=profile,
                check_name="unit",
            )
            assert unit_res.exit_code == 0, unit_res.stderr
            assert unit_res.timed_out is False

            # 2. Reproduction test demonstrates the bug deterministically on baseline.
            repro_ws = copy_snapshot_to_writable_workspace(snapshot, ws_root / "repro-ws")
            repro_test = repro_ws / "tests" / "repro.test.ts"
            repro_test.write_text(
                'import assert from "node:assert/strict";\n'
                'import test from "node:test";\n'
                'import { reserveBeds } from "../src/booking.ts";\n'
                'test("rejects overbooking when requested > available", () => {\n'
                '  assert.throws(() => reserveBeds({ id: "room-1", availableBeds: 2 }, 3));\n'
                "});\n",
                encoding="utf-8",
            )
            repro_res = runner.execute_in_container(
                run_id="run-sec-1",
                role="reproduction",
                workspace_dir=repro_ws,
                command_argv=["node", "--test", "tests/repro.test.ts"],
                profile=profile,
                read_only_workspace=False,
            )
            assert repro_res.exit_code != 0

            # 3. Security probes inside live container: non-root, :ro mount, no host secrets.
            sec_probe = runner.execute_in_container(
                run_id="run-sec-1",
                role="baseline",
                workspace_dir=snapshot.baseline_dir,
                command_argv=[
                    "node",
                    "-e",
                    (
                        "const fs=require('fs');"
                        "console.log(JSON.stringify({"
                        "uid:process.getuid(),"
                        "hasDsn:Boolean(process.env.ORRRY_DATABASE_DSN),"
                        "hasOpenAi:Boolean(process.env.OPENAI_API_KEY),"
                        "hasSock:fs.existsSync('/var/run/docker.sock')"
                        "}));"
                        "try{fs.writeFileSync('/workspace/pwn','x');process.exit(99);}catch(e){}"
                    ),
                ],
                profile=profile,
                read_only_workspace=True,
            )
            assert sec_probe.exit_code == 0, sec_probe.stderr
            assert '"hasDsn":false' in sec_probe.stdout
            assert '"hasOpenAi":false' in sec_probe.stdout
            assert '"hasSock":false' in sec_probe.stdout
            assert '"uid":0' not in sec_probe.stdout

            # 4. Timeout kills container process tree and leaves zero orphan containers.
            timeout_res = runner.execute_in_container(
                run_id="run-sec-1",
                role="reproduction",
                workspace_dir=repro_ws,
                command_argv=["node", "-e", "setTimeout(() => {}, 30000);"],
                profile=profile,
                read_only_workspace=False,
                timeout_seconds=1,
            )
            assert timeout_res.timed_out is True
            assert timeout_res.exit_code == 124
            assert runner.list_managed_containers("run-sec-1") == []
        finally:
            runner.cleanup_orphans("run-sec-1")
            remove_tree_force(ws_root)


def test_orphan_detection_fails_closed_and_cleanup_clears_resources() -> None:
    runner = _require_docker()
    net_name = runner.create_internal_network("run-orphan-1")

    # Spawn a detached labeled orphan container to simulate a crashed worker.
    proc = subprocess.run(
        [
            "docker",
            "run",
            "-d",
            "--name",
            "orrry-orphan-sim",
            "--label",
            "orrry.managed=true",
            "--label",
            "orrry.run_id=run-orphan-1",
            "--network",
            net_name,
            PINNED_NODE_IMAGE,
            "node",
            "-e",
            "setTimeout(() => {}, 30000);",
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    assert proc.returncode == 0

    try:
        with pytest.raises(SandboxSecurityError, match="Orphaned sandbox resources"):
            runner.verify_no_orphans("run-orphan-1")
    finally:
        removed = runner.cleanup_orphans("run-orphan-1")
        assert "orrry-orphan-sim" in removed
        assert net_name in removed

    runner.verify_no_orphans("run-orphan-1")
