"""Unit tests for sandbox security validation, argv construction, and redaction."""

from __future__ import annotations

from pathlib import Path

import pytest

from orrry.config import RepositoryProfile
from orrry.workspace import (
    DockerSandboxRunner,
    SandboxError,
    SandboxSecurityError,
    clone_and_pin_snapshot,
    truncate_and_redact_output,
)

PINNED_NODE_IMAGE = "node@sha256:1314fb30ec37592d5845e5a160d522c0e680972aa534549940b8d73bde88481a"


def _sample_profile() -> RepositoryProfile:
    return RepositoryProfile.model_validate(
        {
            "schema_version": 1,
            "repository_id": "synthetic-booking",
            "remote": "https://gitlab.example.com/team/synthetic-booking.git",
            "base_branch": "main",
            "runtime_image": PINNED_NODE_IMAGE,
            "checks": [
                {"name": "unit", "argv": ["node", "--test", "tests/unit.test.ts"], "required": True}
            ],
            "secret_refs": ["TEST_ONLY_TOKEN"],
        }
    )


def test_runner_rejects_root_uid_gid() -> None:
    with pytest.raises(SandboxSecurityError, match="root"):
        DockerSandboxRunner(container_uid_gid="0:1000")
    with pytest.raises(SandboxSecurityError, match="root"):
        DockerSandboxRunner(container_uid_gid="1000:0")
    with pytest.raises(SandboxSecurityError, match="Invalid"):
        DockerSandboxRunner(container_uid_gid="not-numeric")


def test_build_docker_run_argv_includes_hardening_flags(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    runner = DockerSandboxRunner(container_uid_gid="1000:1000")
    profile = _sample_profile()

    argv = runner.build_docker_run_argv(
        run_id="run-1",
        role="baseline",
        container_name="orrry-run-1-baseline",
        image=profile.runtime_image,
        workspace_dir=ws,
        command_argv=["node", "--test"],
        profile=profile,
        read_only_workspace=True,
        extra_env={"TEST_ONLY_TOKEN": "safe-test-val"},
    )

    assert "--cap-drop=ALL" in argv
    assert "--security-opt=no-new-privileges:true" in argv
    assert "--read-only" in argv
    assert "--user" in argv and "1000:1000" in argv
    assert "--network" in argv and "none" in argv
    assert f"{ws.resolve()}:/workspace:ro" in argv
    assert "TEST_ONLY_TOKEN=safe-test-val" in argv
    assert argv[-2:] == ["node", "--test"]


def test_build_docker_run_argv_blocks_unpinned_images_bad_paths_and_secrets(
    tmp_path: Path,
) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    runner = DockerSandboxRunner(container_uid_gid="1000:1000")
    profile = _sample_profile()

    with pytest.raises(SandboxSecurityError, match="pinned @sha256"):
        runner.build_docker_run_argv(
            run_id="run-1",
            role="baseline",
            container_name="c1",
            image="node:22-alpine",
            workspace_dir=ws,
            command_argv=["node", "-v"],
            profile=profile,
            read_only_workspace=True,
        )

    with pytest.raises(SandboxSecurityError, match="Unsafe workspace"):
        runner.build_docker_run_argv(
            run_id="run-1",
            role="baseline",
            container_name="c1",
            image=profile.runtime_image,
            workspace_dir=Path("/"),
            command_argv=["node", "-v"],
            profile=profile,
            read_only_workspace=True,
        )

    for forbidden in ("ORRRY_DATABASE_DSN", "OPENAI_API_KEY", "UNLISTED_ENV"):
        with pytest.raises(SandboxSecurityError, match="not allowlisted"):
            runner.build_docker_run_argv(
                run_id="run-1",
                role="baseline",
                container_name="c1",
                image=profile.runtime_image,
                workspace_dir=ws,
                command_argv=["node", "-v"],
                profile=profile,
                read_only_workspace=True,
                extra_env={forbidden: "value"},
            )


def test_clone_and_pin_snapshot_blocks_local_remotes_by_default(tmp_path: Path) -> None:
    with pytest.raises(SandboxSecurityError, match="Local file://"):
        clone_and_pin_snapshot(
            repository_id="synthetic-booking",
            remote="file:///tmp/repo",
            base_branch="main",
            dest_dir=tmp_path / "snap",
        )


def test_run_profile_check_rejects_unknown_check_name(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    runner = DockerSandboxRunner(container_uid_gid="1000:1000")
    profile = _sample_profile()

    with pytest.raises(SandboxSecurityError, match="not configured"):
        runner.run_profile_check(
            run_id="run-1",
            role="baseline",
            workspace_dir=ws,
            profile=profile,
            check_name="rm-everything",
        )


def test_truncate_and_redact_bounds_output_and_scrubs_secrets() -> None:
    raw = b"token=mysecretvalue123 " + (b"x" * 200)
    text, truncated = truncate_and_redact_output(raw, max_bytes=64, secrets=["mysecretvalue123"])
    assert truncated is True
    assert "mysecretvalue123" not in text
    assert "[REDACTED]" in text

    with pytest.raises(SandboxError):
        runner = DockerSandboxRunner(docker_bin="nonexistent-docker-binary-xyz")
        runner.check_available()
